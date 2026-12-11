"""End-to-end WP44 (#6956) tests covering NC1-NC23 without mocks.

Covers reference source sets, discrepancies (``*.discrepancies.bth.toml``), G21,
D6/D8 judgement & actor rules, §3.17.6 late-deviation clearing, ``bug_compatible``
all-NaN matching masks, ``in_house``, transitive ``chained_record`` + portable
bundling, T0/T1/T2 rendering & validation, CLI/MCP checklist import, and schemas.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.resources
import json
import subprocess
import time
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.mcp import parity_checklist_import_tool
from bathos.parity.amend import amend_parity_record
from bathos.parity.badge import render_t0, render_t1, validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import (
    check_redacted_discrepancy_leaks,
    import_literature_checklist,
    parse_discrepancies_toml,
    redact_discrepancies_for_implementer,
    register_discrepancies,
)
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import ParityVerifyError, grade_parity_record
from bathos.parity.judgement import (
    JudgementInvalidError,
    JudgementNotFoundError,
    append_judgement,
    judgement_root,
    load_judgement,
    validate_recorded_judgement_without_actor_check,
)
from bathos.parity.metrics import compare_bitwise, compare_within_tolerance
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
    validate_report_structure,
    verify_parity_report,
)
from bathos.parity.schema import (
    canonical_json,
    compute_cell_id,
    detect_placeholders,
    validate_declaration,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_default_test_registry

_REF_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_SPEC_SHA = hashlib.sha256(b"wp44-paper-specification-source").hexdigest()
_PAGE_SHA = hashlib.sha256(b"wp44-table1-page-image").hexdigest()
_CORPUS_SHA = hashlib.sha256(b"wp44-corpus-blob").hexdigest()
_JUDGE_ACTOR = {"kind": "person", "name": "reviewer-alice"}
_OTHER_ACTOR = {"kind": "agent", "name": "agent-bob", "dispatch_id": "dsp_1111222233334444"}
_JDG_MISSING = "jdg_dead000000000001"
_JDG_WRONG_STEP = "jdg_dead000000000002"
_JDG_AUTH_OK = "jdg_aabb000000000001"
_JDG_AUTH_LATER = "jdg_aabb000000000002"
_JDG_AUTH_SET = "jdg_aabb000000000003"
_JDG_RESOLVE_POL = "jdg_aabb000000000004"
_JDG_NO_ALTS = "jdg_dead000000000003"
_JDG_AUTH_LATE = "jdg_aabb000000000005"
_JDG_RES_LATE = "jdg_aabb000000000006"
_JDG_ROUTE_P = "jdg_aabb000000000007"
_JDG_AMEND_RP = "jdg_aabb000000000008"
_JDG_AUTH_BBOX = "jdg_aabb000000000009"
_JDG_RES_BBOX = "jdg_aabb00000000000a"
_JDG_AUTH_PI = "jdg_aabb00000000000b"
_JDG_RES_PI = "jdg_aabb00000000000c"


_TEST_RUN_ACTOR_ID = "dsp_9999000011112222"


def _seed_scaffold_judgements(store: Path) -> None:
    for jrec in (
        {
            "id": SCAFFOLD_USE_JUDGEMENT,
            "step": "choose_metric",
            "subject": "use:score-main",
            "choice": "max_abs_diff within tolerance",
            "rationale": "Elementwise bounded score comparison.",
            "alternatives": [{"option": "spearman_rho", "why_set_aside": "rank only"}],
            "wrong_if": "systematic bias exceeds tolerance",
            "actor": _JUDGE_ACTOR,
            "created_at": "2026-11-30T09:00:00+00:00",
        },
        {
            "id": SCAFFOLD_TOLERANCE_JUDGEMENT,
            "step": "set_tolerance",
            "subject": "tolerance:f32-owner",
            "choice": "atol = 1e-4, rtol = 1e-4",
            "rationale": "Float32 baseline tolerance floor.",
            "wrong_if": "noise floor exceeds 1e-4",
            "actor": _JUDGE_ACTOR,
            "created_at": "2026-11-30T09:00:00+00:00",
        },
    ):
        append_judgement(store, jrec)
    seed_default_test_registry(store)


def _init_repo(tmp_path: Path, *, slug: str = "demo") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "src.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\n', encoding="utf-8")
    return repo


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    pc = decl["cell_plan"][idx]
    return compute_cell_id(
        pc["component_id"],
        pc["use_id"],
        pc["knob_setting"],
        pc["axis_value"],
        pc["data_tier"],
        pc["pairing"],
    )


def _make_run(
    decl_path: Path,
    run_id: str,
    *,
    timestamp: datetime | None = None,
    status: str = "completed",
    outcome: str = "pass",
    metadata: dict[str, Any] | None = None,
    agent_session: str | None = None,
    project_slug: str = "demo",
    epistemic_class: str = "confirmatory",
    env_blob_sha256: str | None = None,
) -> Run:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    meta = {
        "code_key": {"status": "complete", "implementation_sha256": "f" * 64},
        **(metadata or {}),
    }
    return Run(
        project_slug=project_slug,
        command="bth run eval.py",
        argv=[],
        timestamp=timestamp or (datetime.now(UTC) - timedelta(seconds=30)),
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        declaration_blob_sha256=decl_sha,
        epistemic_class=epistemic_class,
        stage_name="validation",
        env_completeness="complete",
        env_blob_sha256=env_blob_sha256,
        id=run_id,
        exit_code=0 if status == "completed" else 1,
        status=status,
        outcome=outcome,
        agent_session=agent_session,
        metadata=json.dumps(meta, sort_keys=True),
    )


def _base_upstream_decl(record_id: str = "wp44-rec-v1", *, extra_toml: str = "") -> str:
    raw = without_declared_frameworks(render_test_declaration(record_id))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}" }}',
    )
    return raw + extra_toml


def _setup_two_cell_workspace(tmp_path: Path, *, record_id: str = "wp44-rec-v1", instrumentation: str = "instrumented") -> dict[str, Any]:
    repo = _init_repo(tmp_path)
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    _seed_scaffold_judgements(store)
    pstore = ParityStore(store)
    complete_reference_env_blob(store)

    raw = _base_upstream_decl(record_id).replace(
        'applies_to = ["model"]',
        'applies_to = ["model", "decoder", "scorer"]',
    )
    if instrumentation != "instrumented":
        raw = raw.replace('instrumentation = "instrumented"', f'instrumentation = "{instrumentation}"')
    raw += (
        '\n[[cell_plan]]\n'
        'use_id = "score-main"\n'
        'component_id = "decoder"\n'
        'knob_setting = "default"\n'
        'axis_value = 2\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        'tolerance_id = "f32-owner"\n'
    )
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    return {
        "repo": repo,
        "store": store,
        "pstore": pstore,
        "cat": cat,
        "decl_path": decl_path,
        "decl": tomllib.loads(raw),
    }


def _record_deviation_judgements(
    store: Path,
    auth_id: str,
    resolve_id: str,
    *,
    record_id: str = "wp44-rec-v1",
    actor: dict[str, Any] | None = None,
    alternatives: list[dict[str, Any]] | None = None,
) -> None:
    act = actor or _JUDGE_ACTOR
    append_judgement(
        store,
        {
            "id": auth_id,
            "step": "select_authoritative_source",
            "subject": f"record:{record_id}/reference_set",
            "choice": "upstream-ref",
            "rationale": "Executable upstream reference defines array ground truth.",
            "alternatives": [{"option": "paper-spec", "why_set_aside": "prose only"}],
            "wrong_if": "upstream deviates from published table",
            "actor": act,
            "created_at": "2026-11-30T09:05:00+00:00",
        },
    )
    append_judgement(
        store,
        {
            "id": resolve_id,
            "step": "resolve_discrepancy",
            "subject": "discrepancy:D-POL",
            "choice": "neither",
            "rationale": "Explicit policy divergence justified by downstream spec format.",
            "alternatives": (
                [{"option": "follow_paper", "why_set_aside": "ambiguous spacing"}]
                if alternatives is None
                else alternatives
            ),
            "wrong_if": "downstream consumer requires exact legacy rounding",
            "actor": act,
            "created_at": "2026-11-30T09:06:00+00:00",
        },
    )


def _write_array_evidence(
    *,
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours_arr: np.ndarray,
    ref_arr: np.ndarray,
    input_ours: str,
    input_ref: str,  # noqa: ARG001
    timestamp: datetime,
    metadata: dict[str, Any] | None = None,
    agent_session: str | None = None,
) -> Run:
    env_sha = complete_reference_env_blob(store)
    run = _make_run(
        decl_path,
        run_id,
        timestamp=timestamp,
        metadata=metadata,
        agent_session=agent_session,
        env_blob_sha256=env_sha,
    )
    write_run(run, cat)
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours_arr},
        reference_arrays={"scores": ref_arr},
        input_sha256={"ours": [input_ours], "reference": [input_ours]},
        compared_calls=keyed_both_sides(store, run_id, ours_arrays={"scores": ours_arr}, ref_arrays={"scores": ref_arr}),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    seed_passing_nc(store, cat, record_id, "score-main", nc_run_id=f"nc-{record_id}")
    return run


class TestWP44ReferenceSetAndTranscription:
    """NC1-NC3: [reference_set] authority_judgement, D6 up_to, and published_values transcription."""

    def test_nc1_nc2_reference_set_authority_gate_and_d6_upto(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path)
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]

        # NC1a: multi-reference without [reference_set] fails validate_declaration
        spec_block = (
            '\n[[reference]]\n'
            'id = "paper-spec"\n'
            'role = "specification"\n'
            'kind = "paper"\n'
            f'identity = {{ sha256 = "{_SPEC_SHA}" }}\n'
            'licence = "CC-BY-4.0"\n'
        )
        no_set_text = decl_path.read_text(encoding="utf-8") + spec_block
        issues = validate_declaration(tomllib.loads(no_set_text))
        assert any(i.path == "reference_set" for i in issues)

        # NC1b: [reference_set] naming an unrecorded authority_judgement -> fail(authority_judgement_missing)
        missing_jdg = no_set_text + f'\n[reference_set]\nauthoritative = "upstream-ref"\nauthority_judgement = "{_JDG_MISSING}"\n'
        decl_path.write_text(missing_jdg, encoding="utf-8")
        decl = tomllib.loads(missing_jdg)
        declare_parity_record(decl_path, parity_store=store)
        t0 = datetime.now(UTC) + timedelta(minutes=1)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 0), run_id="r-auth-1",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t0,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 1), run_id="r-auth-2",
            ours_arr=np.array([2.0], dtype=np.float32), ref_arr=np.array([2.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t0 + timedelta(seconds=1),
        )
        g_missing = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert all(c["verdict"] == "fail" and "authority_judgement_missing" in c["flags"] for c in g_missing.result["cells"])

        # NC1c: Wrong judgement step (set_tolerance instead of select_authoritative_source) -> fail(authority_judgement_invalid)
        append_judgement(
            store,
            {
                "id": _JDG_WRONG_STEP,
                "step": "set_tolerance",
                "subject": "record:wp44-rec-v1/reference_set",
                "choice": "upstream-ref",
                "rationale": "Wrong step used.",
                "wrong_if": "wrong",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-11-30T09:05:00+00:00",
            },
        )
        decl_path.write_text(missing_jdg.replace(_JDG_MISSING, _JDG_WRONG_STEP), encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 0), run_id="r-auth-3",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t0 + timedelta(seconds=2),
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 1), run_id="r-auth-4",
            ours_arr=np.array([2.0], dtype=np.float32), ref_arr=np.array([2.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t0 + timedelta(seconds=3),
        )
        g_invalid = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert all(c["verdict"] == "fail" and "authority_judgement_invalid" in c["flags"] for c in g_invalid.result["cells"])

        # NC2: Valid select_authoritative_source passes, and D6 up_to ignores judgements appended past mark
        append_judgement(
            store,
            {
                "id": _JDG_AUTH_OK,
                "step": "select_authoritative_source",
                "subject": "record:wp44-rec-v1/reference_set",
                "choice": "upstream-ref",
                "rationale": "Executable comparator is authoritative.",
                "alternatives": [{"option": "paper-spec", "why_set_aside": "prose only"}],
                "wrong_if": "upstream fails published table",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-11-30T09:06:00+00:00",
            },
        )
        from bathos.parity.judgement import judgement_root as _jr
        from bathos.parity.ledger import high_water_mark as _hwm
        mark_before_later = _hwm(_jr(store))
        assert mark_before_later is not None
        append_judgement(
            store,
            {
                "id": _JDG_AUTH_LATER,
                "step": "select_authoritative_source",
                "subject": "record:wp44-rec-v1/reference_set",
                "choice": "upstream-ref",
                "rationale": "Appended after mark.",
                "alternatives": [],
                "wrong_if": "never",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-11-30T09:07:00+00:00",
            },
        )
        with pytest.raises(JudgementNotFoundError):
            load_judgement(store, _JDG_AUTH_LATER, up_to=mark_before_later)
        loaded = load_judgement(store, _JDG_AUTH_OK, up_to=mark_before_later)
        assert loaded.id == _JDG_AUTH_OK
        assert validate_recorded_judgement_without_actor_check(
            store, _JDG_AUTH_OK, "select_authoritative_source", up_to=mark_before_later
        ).step == "select_authoritative_source"

        # Passing grade with valid select_authoritative_source
        ok_text = missing_jdg.replace(_JDG_MISSING, _JDG_AUTH_OK)
        decl_path.write_text(ok_text, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 0), run_id="r-auth-5",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t0 + timedelta(seconds=4),
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 1), run_id="r-auth-6",
            ours_arr=np.array([2.0], dtype=np.float32), ref_arr=np.array([2.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t0 + timedelta(seconds=5),
        )
        g_ok = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert all(c["verdict"] == "pass" for c in g_ok.result["cells"])
        assert next(g["stage"] for g in g_ok.result["gates"] if g["code"] == "G21") == "advisory"

    def test_nc3_published_values_transcription_gate(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        _seed_scaffold_judgements(store)
        env_sha = complete_reference_env_blob(store)

        raw = without_declared_frameworks(render_test_declaration("wp44-pub-v1"))
        raw = raw.replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "published_values"\n'
            f'identity = {{ doi = "10.1000/wp44-demo", locator = "Table 1", paper_sha256 = "{_SPEC_SHA}", transcription_run_id = "run_transcribe_1" }}',
        )
        decl_path = repo / "wp44-pub-v1.parity.bth.toml"
        decl_path.write_text(raw, encoding="utf-8")
        decl = tomllib.loads(raw)
        cid = _cell_id(decl, 0)
        declare_parity_record(decl_path, parity_store=store)
        t0 = datetime.now(UTC) + timedelta(minutes=1)

        # Missing source_page_sha256 on transcription_run_id -> inconclusive(transcription_unverified)
        write_run(
            _make_run(decl_path, "run_transcribe_1", timestamp=t0 + timedelta(seconds=1), metadata={}, env_blob_sha256=env_sha),
            cat,
        )
        run = _make_run(decl_path, "r-pub-1", timestamp=t0 + timedelta(seconds=2), env_blob_sha256=env_sha)
        write_run(run, cat)
        _pub_o = np.array([1.0], dtype=np.float32)
        _pub_r = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="wp44-pub-v1",
            cell_id=cid,
            run_id="r-pub-1",
            ours_arrays={"scores": _pub_o},
            reference_arrays={"scores": _pub_r},
            input_sha256={"ours": ["1" * 64], "reference": ["1" * 64]},
            compared_calls=keyed_both_sides(store, "r-pub-1", ours_arrays={"scores": _pub_o}, ref_arrays={"scores": _pub_r}),
            ref_env_blob_sha256=env_sha,
        )
        seed_passing_nc(store, cat, "wp44-pub-v1", "score-main", nc_run_id="nc-wp44-pub-v1")
        g_bad = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert g_bad.result["cells"][0]["verdict"] == "inconclusive"
        assert "transcription_unverified" in g_bad.result["cells"][0]["flags"]

        # Fix transcription run with valid 64-hex source_page_sha256 -> passes
        decl_path.write_text(raw.replace("run_transcribe_1", "run_transcribe_2"), encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        write_run(
            _make_run(
                decl_path,
                "run_transcribe_2",
                timestamp=t0,
                metadata={"source_page_sha256": _PAGE_SHA},
                env_blob_sha256=env_sha,
            ),
            cat,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-pub-v1",
            cell_id=cid, run_id="r-pub-2",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t0 + timedelta(seconds=1),
        )
        g_ok = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert g_ok.result["cells"][0]["verdict"] == "pass"


class TestWP44CodeDefectBugCompatibleAndPolicy:
    """NC4-NC15: reference_defect optional fallback_use, bug_compatible NaN masks, corrected, policy_difference, D6/D8, §3.17.6, 1-cause, black-box."""

    def test_nc4_nc5_reference_defect_optional_fallback_and_bug_compatible_nan_masks(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path)
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]

        # Verify unit metrics gate: default rejects all-NaN, bug_compatible allows matching all-NaN masks
        nan_a = np.array([np.nan, np.nan], dtype=np.float32)
        nan_b = np.array([np.nan, np.nan], dtype=np.float32)
        nan_diff = np.array([np.nan, 1.0], dtype=np.float32)
        assert compare_bitwise(nan_a, nan_b).degenerate is True
        assert compare_bitwise(nan_a, nan_b, allow_all_nonfinite_matching_masks=True).equal is True
        assert compare_within_tolerance(nan_a, nan_b, atol=1e-4, rtol=1e-4).degenerate is True
        assert compare_within_tolerance(
            nan_a, nan_b, atol=1e-4, rtol=1e-4, allow_all_nonfinite_matching_masks=True
        ).within_tolerance is True
        assert compare_bitwise(nan_a, nan_diff, allow_all_nonfinite_matching_masks=True).equal is False

        # NC4: reference_defect WITHOUT fallback_use passes schema + placeholder check + JSON schema
        text = decl_path.read_text(encoding="utf-8")
        # Attach incompatibility to cell_plan[1] (no fallback_use!)
        text += 'incompatibility = { class = "reference_defect", discrepancy_id = "D-01", behaviour = "bug_compatible" }\n'
        decl_path.write_text(text, encoding="utf-8")
        decl = tomllib.loads(text)
        assert validate_declaration(decl) == []
        assert detect_placeholders(decl) == []
        decl_schema = json.loads(
            importlib.resources.files("bathos").joinpath("schemas", "parity_declaration.v1.json").read_text(encoding="utf-8")
        )
        jsonschema.validate(instance=decl, schema=decl_schema)

        declare_parity_record(decl_path, parity_store=store)
        disc_path = decl_path.with_name("wp44-rec-v1.discrepancies.bth.toml")
        disc_path.write_text(
            '[[discrepancy]]\n'
            'id = "D-01"\n'
            'topic = "zero-length variance produces NaN in both"\n'
            'kind = "code_defect"\n'
            'we_follow = "upstream-ref"\n'
            'evidence = ["run:r-repro-1", "our_test:r-our-1", "normal_cell:' + _cell_id(decl, 0) + '"]\n'
            '[discrepancy.effect]\n'
            'measured = true\n',
            encoding="utf-8",
        )
        reg = register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        t_after_disc = datetime.now(UTC) + timedelta(minutes=2)

        # Normal cell passes normally; bug_compatible cell passes with all-NaN matching masks
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 0), run_id="r-norm-1",
            ours_arr=np.array([1.0, 2.0], dtype=np.float32), ref_arr=np.array([1.0, 2.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_after_disc,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=_cell_id(decl, 1), run_id="r-bug-1",
            ours_arr=nan_a, ref_arr=nan_b,
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_after_disc + timedelta(seconds=1),
        )
        g = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert [c["verdict"] for c in g.result["cells"]] == ["pass", "pass"]
        assert g.result["grade_inputs"]["discrepancies_sha256"] == reg.discrepancies_sha256
        _, rep = build_parity_report(g.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
        assert any(
            n.get("note") == "reproduces reference defect D-01"
            for n in rep["discrepancies"]["bug_compatible_notes"]
        )
        assert "reproduces reference defect D-01" in json.dumps(rep["discrepancies"])

    def test_nc6_to_nc14_corrected_policy_d6_d8_and_late_predicate(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path)
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]
        _record_deviation_judgements(store, _JDG_AUTH_SET, _JDG_RESOLVE_POL)

        spec_block = (
            '\n[[reference]]\n'
            'id = "paper-spec"\n'
            'role = "specification"\n'
            'kind = "paper"\n'
            f'identity = {{ sha256 = "{_SPEC_SHA}" }}\n'
            'licence = "CC-BY-4.0"\n'
            '\n[reference_set]\n'
            'authoritative = "upstream-ref"\n'
            f'authority_judgement = "{_JDG_AUTH_SET}"\n'
            '\n[[cell_plan]]\n'
            'use_id = "score-main"\n'
            'component_id = "scorer"\n'
            'knob_setting = "default"\n'
            'axis_value = 3\n'
            'data_tier = "toy"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            'discrepancy_id = "D-POL"\n'
        )
        full_text = decl_path.read_text(encoding="utf-8") + spec_block
        full_text += ""  # cell[1] stays second cell_plan before cell[2] -> replace cell[1] to corrected defect
        parts = full_text.split('axis_value = 2\n', 1)
        full_text = (
            parts[0]
            + 'axis_value = 2\n'
            + parts[1].replace(
                'tolerance_id = "f32-owner"\n\n[[reference]]',
                'tolerance_id = "f32-owner"\nincompatibility = { class = "reference_defect", discrepancy_id = "D-DEF", behaviour = "corrected" }\n\n[[reference]]',
                1,
            )
        )
        full_text = full_text.replace('discrepancy_id = "D-POL"\n', 'tolerance_id = "f32-owner"\ndiscrepancy_id = "D-POL"\n')
        decl_path.write_text(full_text, encoding="utf-8")
        decl = tomllib.loads(full_text)
        cid_norm = _cell_id(decl, 0)
        cid_def = _cell_id(decl, 1)
        cid_pol = _cell_id(decl, 2)
        declare_parity_record(decl_path, parity_store=store)

        disc_path = decl_path.with_name("wp44-rec-v1.discrepancies.bth.toml")
        disc_toml_tpl = (
            '[[discrepancy]]\n'
            'id = "D-DEF"\n'
            'topic = "off-by-one window index"\n'
            'kind = "code_defect"\n'
            'we_follow = "paper-spec"\n'
            f'reproduction_run_id = "r-repro-def"\n'
            f'our_test_run_id = "r-our-def"\n'
            f'normal_cell_ids = ["{cid_norm}"]\n'
            '[discrepancy.effect]\n'
            'measured = false\n\n'
            '[[discrepancy]]\n'
            'id = "D-POL"\n'
            'topic = "tie-break ordering"\n'
            'kind = "policy_difference"\n'
            'we_follow = "neither"\n'
            'reason = "Deterministic lexicographical tie-breaking prevents platform drift."\n'
            f'reproduction_run_id = "r-repro-pol"\n'
            f'our_test_run_id = "r-our-pol"\n'
            f'normal_cell_ids = ["{cid_norm}"]\n'
            f'judgement_id = "{_JDG_RESOLVE_POL}"\n'
            '[discrepancy.format_citation]\n'
            'source = "paper-spec"\n'
            'version = "1.0"\n'
            'section = "Section 3.2"\n'
            f'sha256 = "{_SPEC_SHA}"\n'
            '[discrepancy.effect]\n'
            'measured = false\n'
        )
        disc_path.write_text(disc_toml_tpl, encoding="utf-8")
        reg = register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        assert reg.entries_registered == 2
        assert parse_discrepancies_toml(disc_path.read_bytes())["discrepancy"][0]["created"]

        # Auxiliary evidence runs (all timestamped AFTER discrepancy created ledger entries!)
        t_runs = datetime.now(UTC) + timedelta(minutes=5)
        for rid, out_val in (("r-repro-def", "pass"), ("r-repro-pol", "pass")):
            write_run(_make_run(decl_path, rid, timestamp=t_runs, outcome=out_val), cat)
        for rid in ("r-our-def", "r-our-pol"):
            write_run(
                _make_run(decl_path, rid, timestamp=t_runs, metadata={"actor": _TEST_RUN_ACTOR_ID}),
                cat,
            )

        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=cid_norm, run_id="r-cell-norm",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_runs,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=cid_def, run_id="r-cell-def",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([9.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_runs + timedelta(seconds=1),
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=cid_pol, run_id="r-cell-pol",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([5.0], dtype=np.float32),
            input_ours="5" * 64, input_ref="6" * 64, timestamp=t_runs + timedelta(seconds=2),
        )

        # NC6 + NC8: Both defect and policy deviations pass cleanly; T0 & T1 badges show split + inputs
        g_ok = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        by_cid = {c["cell_id"]: c for c in g_ok.result["cells"]}
        assert by_cid[cid_norm]["verdict"] == "pass"
        assert by_cid[cid_def]["verdict"] == "declared_deviation"
        assert by_cid[cid_def]["deviation_category"] == "defect"
        assert by_cid[cid_pol]["verdict"] == "declared_deviation"
        assert by_cid[cid_pol]["deviation_category"] == "policy"
        assert g_ok.result["cell_counts"]["deviations_by_category"] == {"defect": 1, "policy": 1}
        assert g_ok.result["cell_counts"]["deviation_inputs_affected"] == 2
        assert g_ok.result["cell_counts"]["deviation_inputs_total"] == 3
        assert g_ok.result["clauses"][0]["axes"]["result"]["value"] == "PASSES EXCEPT DECLARED DEVIATIONS (2)"

        # NC22 & NC23: Report & verify + "effect not measured" + schema validation
        rep_path, rep = build_parity_report(g_ok.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
        assert "deviations: defect 1, policy 1 (2 of 3 inputs)" in rep["badge"]["t0"]
        assert "deviations: defect 1, policy 1 (2 of 3 inputs)" in rep["badge"]["t1"]
        assert validate_badge(rep["badge"]["t0"], rep["badge"]["t1"], {k: v for k, v in rep.items() if k != "badge"}) == []
        assert any(e.get("not_measured_note") == "effect not measured" for e in rep["discrepancies"]["entries"])
        pol_entry = next(e for e in rep["discrepancies"]["entries"] if e["id"] == "D-POL")
        assert pol_entry["judge_actor"] == _JUDGE_ACTOR
        assert pol_entry["format_citation"]["section"] == "Section 3.2"
        assert verify_parity_report(rep_path, parity_store=store, catalog_dir=cat)["verified"] is True

        res_schema = json.loads(
            importlib.resources.files("bathos").joinpath("schemas", "parity_result.v1.json").read_text(encoding="utf-8")
        )
        rep_schema = json.loads(
            importlib.resources.files("bathos").joinpath("schemas", "parity_report.v1.json").read_text(encoding="utf-8")
        )
        jsonschema.validate(instance=g_ok.result, schema=res_schema)
        jsonschema.validate(instance=rep, schema=rep_schema)
        assert validate_report_structure(rep) == []

        # NC7: Missing reproduction run (status="failed") -> fail(deviation_unevidenced)
        write_run(_make_run(decl_path, "r-repro-def", timestamp=t_runs, status="failed", outcome="fail"), cat)
        g_nc7 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert next(c for c in g_nc7.result["cells"] if c["cell_id"] == cid_def)["flags"] == [
            "kind_shortfall",
            "deviation_unevidenced",
        ]
        # Restore r-repro-def
        write_run(_make_run(decl_path, "r-repro-def", timestamp=t_runs, status="completed", outcome="pass"), cat)

        # NC9: policy_difference without format_citation or we_follow != "neither" -> fail(deviation_unevidenced)
        disc_no_cit = disc_path.read_text(encoding="utf-8").replace(
            '[discrepancy.format_citation]\nsource = "paper-spec"\nversion = "1.0"\nsection = "Section 3.2"\n'
            f'sha256 = "{_SPEC_SHA}"\n',
            "",
        )
        disc_path.write_text(disc_no_cit, encoding="utf-8")
        register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        g_nc9 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        nc9_pol = next(c for c in g_nc9.result["cells"] if c["cell_id"] == cid_pol)
        assert nc9_pol["verdict"] == "fail" and "deviation_unevidenced" in nc9_pol["flags"]

        # Restore citation, test NC10a: D8 self-judging (Run.metadata["actor"] matches judge) -> fail(deviation_unevidenced)
        disc_path.write_text(disc_toml_tpl, encoding="utf-8")
        register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        write_run(
            _make_run(decl_path, "r-our-pol", timestamp=t_runs, metadata={"actor": json.dumps(_JUDGE_ACTOR)}),
            cat,
        )
        g_nc10a = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert "deviation_unevidenced" in next(c for c in g_nc10a.result["cells"] if c["cell_id"] == cid_pol)["flags"]

        # NC10b: Missing BOTH Run.metadata["actor"] and agent_session fails closed
        write_run(_make_run(decl_path, "r-our-pol", timestamp=t_runs, metadata={}, agent_session=None), cat)
        g_nc10b = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert "deviation_unevidenced" in next(c for c in g_nc10b.result["cells"] if c["cell_id"] == cid_pol)["flags"]

        # NC10c: Fallback to agent_session works cleanly when metadata["actor"] absent and differs from judge
        write_run(_make_run(decl_path, "r-our-pol", timestamp=t_runs, metadata={}, agent_session="sess-worker-xyz"), cat)
        g_nc10c = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert next(c for c in g_nc10c.result["cells"] if c["cell_id"] == cid_pol)["verdict"] == "declared_deviation"

        # NC11: D6 resolve_discrepancy with alternatives=[] rejected on write AND read -> fail(deviation_unevidenced)
        with pytest.raises(JudgementInvalidError, match="alternatives"):
            append_judgement(
                store,
                {
                    "id": _JDG_NO_ALTS,
                    "step": "resolve_discrepancy",
                    "subject": "discrepancy:D-POL",
                    "choice": "neither",
                    "rationale": "Missing alternatives.",
                    "alternatives": [],
                    "wrong_if": "never",
                    "actor": _JUDGE_ACTOR,
                    "created_at": "2026-11-30T09:07:00+00:00",
                },
            )
        from bathos.parity.ledger import append_entry as _append_ledger_entry
        _append_ledger_entry(
            judgement_root(store),
            kind="judgement",
            record_id=_JDG_NO_ALTS,
            declaration_sha256="",
            pair_key="",
            payload={
                "id": _JDG_NO_ALTS,
                "step": "resolve_discrepancy",
                "subject": "discrepancy:D-POL",
                "choice": "neither",
                "rationale": "Legacy missing alternatives.",
                "alternatives": [],
                "wrong_if": "never",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-11-30T09:07:00+00:00",
            },
            supersedes="",
        )
        disc_path.write_text(disc_toml_tpl.replace(_JDG_RESOLVE_POL, _JDG_NO_ALTS), encoding="utf-8")
        register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        g_nc11 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert "deviation_unevidenced" in next(c for c in g_nc11.result["cells"] if c["cell_id"] == cid_pol)["flags"]

        # NC14: 1-cause-per-cell: multiple discrepancy_ids on one cell -> fail(deviation_unevidenced)
        disc_path.write_text(disc_toml_tpl, encoding="utf-8")
        register_discrepancies(disc_path, record_id="wp44-rec-v1", parity_store=store, decl_path=decl_path)
        decl_path.write_text(full_text.replace('discrepancy_id = "D-POL"', 'discrepancy_ids = ["D-DEF", "D-POL"]'), encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-rec-v1",
            cell_id=cid_pol, run_id="r-cell-pol-multi",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([5.0], dtype=np.float32),
            input_ours="5" * 64, input_ref="6" * 64, timestamp=t_runs + timedelta(seconds=3),
        )
        g_nc14 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert "deviation_unevidenced" in next(c for c in g_nc14.result["cells"] if c["cell_id"] == cid_pol)["flags"]

    def test_nc12_nc13_late_deviation_and_route_p_clearing(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path, record_id="wp44-late-v1")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]
        _record_deviation_judgements(store, _JDG_AUTH_LATE, _JDG_RES_LATE, record_id="wp44-late-v1")

        spec_block = (
            '\n[[reference]]\n'
            'id = "paper-spec"\n'
            'role = "specification"\n'
            'kind = "paper"\n'
            f'identity = {{ sha256 = "{_SPEC_SHA}" }}\n'
            'licence = "CC-BY-4.0"\n'
            '\n[reference_set]\n'
            'authoritative = "upstream-ref"\n'
            f'authority_judgement = "{_JDG_AUTH_LATE}"\n'
            '\n[holdout]\n'
            f'pool = ["{"a" * 64}", "{"b" * 64}"]\n'
            'permutation = "permuted_order_v1"\n'
            'floor = 2\n'
        )
        decl_text = decl_path.read_text(encoding="utf-8").replace(
            'axis_value = 2\n', 'axis_value = 2\ndiscrepancy_id = "D-LATE"\n', 1
        ) + spec_block
        decl_path.write_text(decl_text, encoding="utf-8")
        decl = tomllib.loads(decl_text)
        cid_norm = _cell_id(decl, 0)
        cid_late = _cell_id(decl, 1)
        declare_parity_record(decl_path, parity_store=store)

        from bathos.parity.ledger import read_entries as _read_ledger_entries
        decl_appended_at = datetime.fromisoformat(_read_ledger_entries(store)[-1].appended_at)
        # First run existed AFTER declaration anchor, BEFORE discrepancy creation -> triggers §3.17.6
        t_early = decl_appended_at + timedelta(milliseconds=5)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-late-v1",
            cell_id=cid_norm, run_id="r-early-norm",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_early,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-late-v1",
            cell_id=cid_late, run_id="r-early-late",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([9.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_early + timedelta(milliseconds=2),
        )

        time.sleep(0.05)
        # Create discrepancy AFTER t_early (entry.appended_at > t_early)
        disc_path = decl_path.with_name("wp44-late-v1.discrepancies.bth.toml")
        disc_text = (
            '[[discrepancy]]\n'
            'id = "D-LATE"\n'
            'topic = "late policy difference"\n'
            'kind = "policy_difference"\n'
            'we_follow = "neither"\n'
            'reason = "Late discrepancy caught in review."\n'
            'reproduction_run_id = "r-late-repro"\n'
            'our_test_run_id = "r-late-our"\n'
            f'normal_cell_ids = ["{cid_norm}"]\n'
            f'judgement_id = "{_JDG_RES_LATE}"\n'
            '[discrepancy.format_citation]\n'
            'source = "paper-spec"\n'
            'version = "1.0"\n'
            'section = "Section 4.1"\n'
            f'sha256 = "{_SPEC_SHA}"\n'
            '[discrepancy.effect]\n'
            'measured = true\n'
        )
        disc_path.write_text(disc_text, encoding="utf-8")
        reg = register_discrepancies(disc_path, record_id="wp44-late-v1", parity_store=store, decl_path=decl_path)
        created_id = reg.created_by_id["D-LATE"]

        write_run(_make_run(decl_path, "r-late-repro", timestamp=t_early + timedelta(milliseconds=3)), cat)
        write_run(
            _make_run(decl_path, "r-late-our", timestamp=t_early + timedelta(milliseconds=3), metadata={"actor": _TEST_RUN_ACTOR_ID}),
            cat,
        )

        # NC12: Without Route-P clearing, late discrepancy -> fail(deviation_declared_after_results)
        g_nc12 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        late_cell = next(c for c in g_nc12.result["cells"] if c["cell_id"] == cid_late)
        assert late_cell["verdict"] == "fail"
        assert "deviation_declared_after_results" in late_cell["flags"]

        # NC13: Complete Route-P clearing: real reference-only observation + amend judgement + heldout confirmation
        from bathos.observations import create_observation
        from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files

        write_run(_make_run(decl_path, "r-ref-late", epistemic_class="exploratory", timestamp=t_early + timedelta(milliseconds=4)), cat)
        ref_rows = [
            {
                "module": "upstream_ref.policy",
                "path": "/opt/upstream_ref/policy.py",
                "origin": "site-packages",
                "sha256": hashlib.sha256(b"upstream-ref-policy").hexdigest(),
            }
        ]
        store_loaded_files(
            run_id="r-ref-late",
            merged={
                "schema": MERGED_SCHEMA,
                "coverage": "exit_hook_only",
                "seed_reads": "not_counted",
                "processes": [{"pid": 3333, "token": "def", "chain": "absent", "module_count": 1}],
                "unreadable_records": 0,
                "modules": ref_rows,
                "code_keys": file_hash_code_keys(ref_rows, ["upstream_ref"]),
            },
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        obs_late = create_observation(
            run_id="r-ref-late",
            text="Upstream policy differs from convention on this input regime.",
            bears_on="D-LATE",
            catalog_dir=cat,
            project_root=ws["repo"],
        )
        append_judgement(
            store,
            {
                "id": _JDG_AMEND_RP,
                "step": "amend",
                "subject": "amendment",
                "choice": "amend",
                "rationale": "Accept Route-P clearing and rerun affected cells.",
                "alternatives": [{"option": "reject", "why_set_aside": "valid late discrepancy"}],
                "wrong_if": "fresh runs still disagree",
                "observed": [obs_late.id],
                "evidence": [{"observation_id": obs_late.id, "bears_on": ["D-LATE", created_id]}],
                "why_original_wrong": "Late policy discrepancy discovered after initial runs.",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-12-07T08:01:00+00:00",
            },
        )
        amend_parity_record(
            decl_path,
            judgement_id=_JDG_AMEND_RP,
            reason="Route-P clearing for late policy discrepancy D-LATE",
            phase="post_results",
            parity_store=store,
            catalog_dir=cat,
        )

        t_fresh = datetime.now(UTC) + timedelta(minutes=10)
        write_run(
            _make_run(
                decl_path,
                "r-ref-late-reexec",
                epistemic_class="exploratory",
                timestamp=t_fresh,
                metadata={
                    "reproduces_observation": obs_late.id,
                    "confirmation_of": "D-LATE",
                    "heldout_inputs": ["a" * 64, "b" * 64],
                    "reproduced": True,
                },
            ),
            cat,
        )
        store_loaded_files(
            run_id="r-ref-late-reexec",
            merged={
                "schema": MERGED_SCHEMA,
                "coverage": "exit_hook_only",
                "seed_reads": "not_counted",
                "processes": [{"pid": 3334, "token": "def", "chain": "absent", "module_count": 1}],
                "unreadable_records": 0,
                "modules": ref_rows,
                "code_keys": file_hash_code_keys(ref_rows, ["upstream_ref"]),
            },
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-late-v1",
            cell_id=cid_norm, run_id="r-fresh-norm",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="1" * 64, timestamp=t_fresh,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-late-v1",
            cell_id=cid_late, run_id="r-fresh-late",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([9.0], dtype=np.float32),
            input_ours="a" * 64, input_ref="a" * 64, timestamp=t_fresh + timedelta(seconds=1),
            metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": ["a" * 64, "b" * 64]},
        )
        g_nc13 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            evidence_run_ids=["r-fresh-norm", "r-fresh-late"],
            track_run=False,
        )
        cleared_cell = next(c for c in g_nc13.result["cells"] if c["cell_id"] == cid_late)
        assert cleared_cell["verdict"] == "declared_deviation"
        assert cleared_cell["deviation_category"] == "policy"

    def test_nc15_black_box_undeclared_paper_code_gap(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path, record_id="wp44-bbox-v1", instrumentation="black_box")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]
        _record_deviation_judgements(store, _JDG_AUTH_BBOX, _JDG_RES_BBOX, record_id="wp44-bbox-v1")

        spec_block = (
            '\n[[reference]]\n'
            'id = "paper-spec"\n'
            'role = "specification"\n'
            'kind = "paper"\n'
            f'identity = {{ sha256 = "{_SPEC_SHA}" }}\n'
            'licence = "CC-BY-4.0"\n'
            '\n[reference_set]\n'
            'authoritative = "upstream-ref"\n'
            f'authority_judgement = "{_JDG_AUTH_BBOX}"\n'
        )
        text = decl_path.read_text(encoding="utf-8").replace(
            'axis_value = 2\n', 'axis_value = 2\ndiscrepancy_id = "D-GAP"\n', 1
        ) + spec_block
        decl_path.write_text(text, encoding="utf-8")
        decl = tomllib.loads(text)
        cid_norm = _cell_id(decl, 0)
        cid_gap = _cell_id(decl, 1)
        declare_parity_record(decl_path, parity_store=store)

        disc_path = decl_path.with_name("wp44-bbox-v1.discrepancies.bth.toml")
        disc_path.write_text(
            '[[discrepancy]]\n'
            'id = "D-GAP"\n'
            'topic = "paper omits clamping present in upstream binary"\n'
            'kind = "omission"\n'
            'we_follow = "paper-spec"\n',
            encoding="utf-8",
        )
        register_discrepancies(disc_path, record_id="wp44-bbox-v1", parity_store=store, decl_path=decl_path)
        t_runs = datetime.now(UTC) + timedelta(minutes=2)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-bbox-v1",
            cell_id=cid_norm, run_id="r-bb-1",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_runs,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-bbox-v1",
            cell_id=cid_gap, run_id="r-bb-2",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([2.5], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_runs + timedelta(seconds=1),
        )
        g_gap = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        gap_cell = next(c for c in g_gap.result["cells"] if c["cell_id"] == cid_gap)
        assert gap_cell["verdict"] == "fail"
        assert "undeclared_paper_code_gap" in gap_cell["flags"]


class TestWP44ChecklistRedactionReplayAndPortable:
    """NC16-NC21: checklist import (CLI+MCP), implementer redaction, CAS replay, per-input n/N, in_house, transitive chained_record."""

    def test_nc16_checklist_import_cli_and_mcp(self, tmp_path: Path) -> None:
        checklist_file = tmp_path / "checklist.json"
        checklist_file.write_text(
            json.dumps(
                {
                    "paper_source": "paper-spec",
                    "clauses": [
                        {"element": "layer_norm_eps", "verdict": "MATCH"},
                        {
                            "element": "rope_base",
                            "verdict": "DEVIATION",
                            "comparator_source": "upstream-ref",
                            "comparator_location": "src/model.py:42",
                            "paper_location": "Sec 2.1",
                            "notes": "Paper 10000 vs upstream 500000",
                            "we_follow": "paper-spec",
                        },
                        {
                            "element": "activation_bug",
                            "verdict": "DEVIATION",
                            "code_location": "ours/act.py:11",
                            "notes": "Ours missing scale factor",
                        },
                        {"element": "dropout_rate", "verdict": "MISSING", "paper_location": "Sec 3"},
                        {"element": "padding_side", "verdict": "AMBIGUOUS", "paper_location": "App A"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        res = import_literature_checklist(checklist_file, out_path=tmp_path / "out.discrepancies.bth.toml")
        assert res.matched_count == 1
        assert [d["kind"] for d in res.discrepancies] == ["contradiction", "omission", "ambiguity"]
        assert len(res.ours_defects) == 1 and res.ours_defects[0]["element"] == "activation_bug"

        # CLI `bth parity checklist import --json`
        cli_out = tmp_path / "cli.discrepancies.bth.toml"
        cli_app(["parity", "checklist", "import", str(checklist_file), "--out", str(cli_out), "--json"], result_action="return_value")
        assert cli_out.is_file()

        # MCP `parity_checklist_import`
        mcp_out = tmp_path / "mcp.discrepancies.bth.toml"
        mcp_res = parity_checklist_import_tool(checklist_path=str(checklist_file), out_path=str(mcp_out))
        assert mcp_res["ok"] is True
        assert mcp_res["matched_count"] == 1
        assert mcp_res["discrepancies_count"] == 3
        assert mcp_out.is_file()

    def test_nc17_nc18_redaction_leak_check_and_incomplete_discrepancies_replay(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path, record_id="wp44-inc-v1")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]

        # NC17: Redaction strips comparator locations and code expressions, checks leak
        raw_doc = {
            "discrepancy": [
                {
                    "id": "D-RED",
                    "topic": "Check `self.weight[0]` ordering in upstream_pkg/file.py:88",
                    "kind": "contradiction",
                    "we_follow": "paper-spec",
                    "reason": "Compute `x + y * z` cleanly.",
                    "locations": [
                        {"source": "paper-spec", "at": "Eq. 4", "says": "sum over j"},
                        {"source": "upstream-ref", "at": "upstream_pkg/model.py:120", "says": "sum(x)"},
                    ],
                }
            ]
        }
        red = redact_discrepancies_for_implementer(raw_doc, comparator_sources=["upstream-ref"])
        dumped = json.dumps(red.document)
        assert "model.py:120" not in dumped
        assert "upstream_pkg" not in dumped
        assert "`self.weight[0]`" not in dumped
        assert len(red.implementer_view_sha256) == 64

        leaks = check_redacted_discrepancy_leaks(
            {"discrepancy": [{"id": "D-LEAK", "locations": [{"source": "upstream-ref", "at": "foo.py:1"}]}]},
            comparator_sources=["upstream-ref"],
        )
        assert leaks

        # NC18: Incomplete semantics in *.discrepancies.bth.toml parses without crash and grades to fail(deviation_unevidenced),
        # and grade --verify replays via CAS discrepancies_sha256
        text = decl_path.read_text(encoding="utf-8").replace(
            'axis_value = 2\n', 'axis_value = 2\ndiscrepancy_id = "D-INCOMPLETE"\n', 1
        )
        decl_path.write_text(text, encoding="utf-8")
        decl = tomllib.loads(text)
        declare_parity_record(decl_path, parity_store=store)
        disc_path = decl_path.with_name("wp44-inc-v1.discrepancies.bth.toml")
        disc_path.write_text(
            '[[discrepancy]]\nid = "D-INCOMPLETE"\nkind = "policy_difference"\nwe_follow = "neither"\n',
            encoding="utf-8",
        )
        t_runs = datetime.now(UTC) + timedelta(minutes=2)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-inc-v1",
            cell_id=_cell_id(decl, 0), run_id="r-inc-1",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_runs,
        )
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-inc-v1",
            cell_id=_cell_id(decl, 1), run_id="r-inc-2",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([9.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_runs + timedelta(seconds=1),
        )
        g = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        inc_cell = next(c for c in g.result["cells"] if c["cell_id"] == _cell_id(decl, 1))
        assert inc_cell["verdict"] == "fail" and "deviation_unevidenced" in inc_cell["flags"]

        # Verify succeeds even if on-disk *.discrepancies.bth.toml is removed (replayed from CAS)
        disc_sha = g.result["grade_inputs"]["discrepancies_sha256"]
        assert disc_sha is not None
        disc_path.unlink()
        assert grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True).verified is True

        # Tampering / missing CAS blob raises ParityVerifyError
        blob_path = ParityStore(store).blob_path(disc_sha)
        blob_path.unlink()
        with pytest.raises(ParityVerifyError, match="Missing discrepancies CAS blob"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_nc19_per_input_n_of_N_and_badge_validation(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path, record_id="wp44-perinp-v1")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]
        pstore: ParityStore = ws["pstore"]
        _record_deviation_judgements(store, _JDG_AUTH_PI, _JDG_RES_PI, record_id="wp44-perinp-v1")

        # Put 3 corpus inputs into store (canonical ascending order)
        inp_shas = sorted(hashlib.sha256(f"inp-{i}".encode()).hexdigest() for i in range(3))
        corpus_sha = pstore.put_bytes(canonical_json(inp_shas).encode("utf-8"))

        # Make cell[1] per_input citing D-PI (with min_n = 1 on [[use]])
        text = decl_path.read_text(encoding="utf-8").replace(
            'parity_kind = "within_tolerance"\n',
            'parity_kind = "within_tolerance"\nmin_n = 1\n',
            1,
        )
        parts = text.split('axis_value = 2\n', 1)
        pi_tail = parts[1].replace(
            'pooling_rule = "all_runs"',
            f'pooling_rule = "per_input"\ncorpus_sha256 = "{corpus_sha}"\ndiscrepancy_id = "D-PI"',
        )
        full_text = (
            parts[0]
            + 'axis_value = 2\n'
            + pi_tail
            + '\n[[reference]]\n'
            + 'id = "paper-spec"\nrole = "specification"\nkind = "paper"\n'
            + f'identity = {{ sha256 = "{_SPEC_SHA}" }}\nlicence = "CC-BY-4.0"\n'
            + f'\n[reference_set]\nauthoritative = "upstream-ref"\nauthority_judgement = "{_JDG_AUTH_PI}"\n'
        )
        decl_path.write_text(full_text, encoding="utf-8")
        decl = tomllib.loads(full_text)
        cid_norm = _cell_id(decl, 0)
        cid_pi = _cell_id(decl, 1)
        declare_parity_record(decl_path, parity_store=store)

        disc_path = decl_path.with_name("wp44-perinp-v1.discrepancies.bth.toml")
        disc_path.write_text(
            '[[discrepancy]]\n'
            'id = "D-PI"\n'
            'topic = "two corpus inputs diverge on boundary rounding"\n'
            'kind = "policy_difference"\n'
            'we_follow = "neither"\n'
            'reason = "Boundary rounding follows IEEE-754 round-to-even."\n'
            'reproduction_run_id = "r-pi-repro"\n'
            'our_test_run_id = "r-pi-our"\n'
            f'normal_cell_ids = ["{cid_norm}"]\n'
            f'judgement_id = "{_JDG_RES_PI}"\n'
            f'[discrepancy.format_citation]\nsource = "paper-spec"\nversion = "1.0"\nsection = "Sec 2"\nsha256 = "{_SPEC_SHA}"\n'
            '[discrepancy.effect]\nmeasured = true\n',
            encoding="utf-8",
        )
        register_discrepancies(disc_path, record_id="wp44-perinp-v1", parity_store=store, decl_path=decl_path)
        t_runs = datetime.now(UTC) + timedelta(minutes=2)
        write_run(_make_run(decl_path, "r-pi-repro", timestamp=t_runs), cat)
        write_run(_make_run(decl_path, "r-pi-our", timestamp=t_runs, metadata={"actor": _TEST_RUN_ACTOR_ID}), cat)

        # Normal cell uses one of the same inputs (inp_shas[0]) -> total distinct N = 3!
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_path, record_id="wp44-perinp-v1",
            cell_id=cid_norm, run_id="r-pi-norm",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours=inp_shas[0], input_ref=inp_shas[0], timestamp=t_runs,
        )

        # Per-input evidence: inp_shas[0] agrees, inp_shas[1] & inp_shas[2] disagree -> 2 of 3 inputs!
        env_sha = complete_reference_env_blob(store)
        write_run(_make_run(decl_path, "r-pi-cell", timestamp=t_runs + timedelta(seconds=1), env_blob_sha256=env_sha), cat)
        per_input_payload = {
            inp_shas[0]: {
                "ours": {"accepted": True, "arrays": {"scores": np.array([1.0], dtype=np.float32)}},
                "reference": {"accepted": True, "arrays": {"scores": np.array([1.0], dtype=np.float32)}},
            },
            inp_shas[1]: {
                "ours": {"accepted": True, "arrays": {"scores": np.array([1.0], dtype=np.float32)}},
                "reference": {"accepted": True, "arrays": {"scores": np.array([5.0], dtype=np.float32)}},
            },
            inp_shas[2]: {
                "ours": {"accepted": True, "arrays": {"scores": np.array([1.0], dtype=np.float32)}},
                "reference": {"accepted": True, "arrays": {"scores": np.array([6.0], dtype=np.float32)}},
            },
        }
        pi_calls: list[dict[str, Any]] = []
        for isha, side_vals in per_input_payload.items():
            for rec in keyed_both_sides(
                store,
                "r-pi-cell",
                ours_arrays=side_vals["ours"]["arrays"],
                ref_arrays=side_vals["reference"]["arrays"],
            ):
                rec["input_sha256"] = isha
                pi_calls.append(rec)
        write_cell_evidence(
            store=store,
            record_id="wp44-perinp-v1",
            cell_id=cid_pi,
            run_id="r-pi-cell",
            per_input=per_input_payload,
            corpus_sha256=corpus_sha,
            input_sha256={"ours": inp_shas, "reference": inp_shas},
            compared_calls=pi_calls,
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        g = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert g.result["cell_counts"]["deviation_inputs_affected"] == 2
        assert g.result["cell_counts"]["deviation_inputs_total"] == 3
        _, rep = build_parity_report(g.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
        assert "deviations: policy 1 (2 of 3 inputs)" in rep["badge"]["t0"]
        assert "deviations: policy 1 (2 of 3 inputs)" in rep["badge"]["t1"]

        # Negative badge check: stripping token from T0 triggers validate_badge error
        bad_t0 = rep["badge"]["t0"].replace(" · deviations: policy 1 (2 of 3 inputs)", "")
        errs = validate_badge(bad_t0, rep["badge"]["t1"], {k: v for k, v in rep.items() if k != "badge"})
        assert any("T0 missing 'deviations: policy 1 (2 of 3 inputs)'" in e for e in errs)

    def test_nc20_nc21_in_house_and_transitive_chained_record_portable(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        _seed_scaffold_judgements(store)
        pstore = ParityStore(store)
        complete_reference_env_blob(store)

        # Record A: in_house = true upstream_live (with discrepancy register)
        t_runs = datetime.now(UTC) + timedelta(minutes=2)
        raw_a = _base_upstream_decl("chain-a-v1").replace(
            'kind = "upstream_live"\n',
            'kind = "upstream_live"\nin_house = true\n',
        )
        decl_a_p = repo / "chain-a-v1.parity.bth.toml"
        decl_a_p.write_text(raw_a, encoding="utf-8")
        decl_a = tomllib.loads(raw_a)
        cid_a = _cell_id(decl_a, 0)
        dec_a = declare_parity_record(decl_a_p, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_a_p, record_id="chain-a-v1",
            cell_id=cid_a, run_id="r-chain-a",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="1" * 64, input_ref="2" * 64, timestamp=t_runs,
        )
        g_a = grade_parity_record(decl_a_p, parity_store=store, catalog_dir=cat, track_run=False)
        res_a_sha = pstore.put_bytes(g_a.result_path.read_bytes())
        _, rep_a = build_parity_report(g_a.result_path, decl_path=decl_a_p, parity_store=store, catalog_dir=cat)
        # NC20: in-house badge & metadata
        assert "in-house reference" in rep_a["badge"]["t0"]
        assert "in-house reference" in rep_a["badge"]["t1"]
        assert rep_a["parity_metadata"]["in_house_only"] is True

        # Record B: chained_record -> A
        raw_b = without_declared_frameworks(render_test_declaration("chain-b-v1")).replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "chained_record"\n'
            f'identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}", base_record = "chain-a-v1@{dec_a.declaration_sha256[:12]}", base_result_sha256 = "{res_a_sha}" }}',
        )
        decl_b_p = repo / "chain-b-v1.parity.bth.toml"
        decl_b_p.write_text(raw_b, encoding="utf-8")
        decl_b = tomllib.loads(raw_b)
        cid_b = _cell_id(decl_b, 0)
        dec_b = declare_parity_record(decl_b_p, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_b_p, record_id="chain-b-v1",
            cell_id=cid_b, run_id="r-chain-b",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="3" * 64, input_ref="4" * 64, timestamp=t_runs + timedelta(seconds=1),
        )
        g_b = grade_parity_record(decl_b_p, parity_store=store, catalog_dir=cat, track_run=False)
        res_b_sha = pstore.put_bytes(g_b.result_path.read_bytes())

        # Record C: chained_record -> B (2-hop transitive lineage!)
        raw_c = without_declared_frameworks(render_test_declaration("chain-c-v1")).replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "chained_record"\n'
            f'identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}", base_record = "chain-b-v1@{dec_b.declaration_sha256[:12]}", base_result_sha256 = "{res_b_sha}" }}',
        )
        decl_c_p = repo / "chain-c-v1.parity.bth.toml"
        decl_c_p.write_text(raw_c, encoding="utf-8")
        decl_c = tomllib.loads(raw_c)
        cid_c = _cell_id(decl_c, 0)
        declare_parity_record(decl_c_p, parity_store=store)
        _write_array_evidence(
            store=store, cat=cat, decl_path=decl_c_p, record_id="chain-c-v1",
            cell_id=cid_c, run_id="r-chain-c",
            ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([1.0], dtype=np.float32),
            input_ours="5" * 64, input_ref="6" * 64, timestamp=t_runs + timedelta(seconds=2),
        )
        g_c = grade_parity_record(decl_c_p, parity_store=store, catalog_dir=cat, track_run=False)
        rep_c_path, rep_c = build_parity_report(g_c.result_path, decl_path=decl_c_p, parity_store=store, catalog_dir=cat)

        assert f"chained record chain-b-v1@{dec_b.declaration_sha256[:12]}" in rep_c["badge"]["t0"]
        assert rep_c["parity_metadata"]["in_house_only"] is False
        assert len(rep_c["chained_lineage"]) == 2
        assert rep_c["chained_lineage"][0]["base_record"] == f"chain-b-v1@{dec_b.declaration_sha256[:12]}"
        assert rep_c["chained_lineage"][0]["repo_commit_agreement"] == "agree"
        assert rep_c["chained_lineage"][1]["base_record"] == f"chain-a-v1@{dec_a.declaration_sha256[:12]}"
        md_txt = render_report_markdown(rep_c)
        html_txt = render_report_html(rep_c)
        assert "Chained Lineage" in md_txt and "chain-a-v1@" in md_txt
        assert "Chained Lineage" in html_txt and "chain-a-v1@" in html_txt

        # Negative validate_badge test for 5-axis floor violation
        weakened = json.loads(json.dumps({k: v for k, v in rep_c.items() if k != "badge"}))
        weakened["chained_base"] = {
            "status": "ok",
            "result": "FAILS",
            "coverage": "partial",
            "assurance": {"value": "PROVISIONAL"},
            "freshness": "stale",
            "registration": "amended",
        }
        floor_errs = validate_badge(render_t0(weakened, "a" * 64), render_t1(weakened, "b" * 64), weakened)
        assert any("chained base" in e for e in floor_errs)

        # NC21: Portable export + clean-shell import (no repo, no live catalog) preserves transitive lineage & bundle_sha256
        tar_path = tmp_path / "chain_c.tar"
        exp = export_portable_record(
            rep_c_path,
            tar_path,
            result_path=g_c.result_path,
            decl_path=decl_c_p,
            parity_store=store,
            catalog_dir=cat,
        )
        assert exp["bundle_sha256"] == rep_c["bundle_sha256"]

        clean_store = tmp_path / "clean_store"
        clean_out = tmp_path / "clean_out"
        imp = import_portable_record(tar_path, parity_store=clean_store, out_dir=clean_out)
        assert imp["result_verified"] is True
        assert imp["bundle_sha256"] == rep_c["bundle_sha256"]
        imported_rep = json.loads(Path(imp["report_path"]).read_text(encoding="utf-8"))
        assert len(imported_rep["chained_lineage"]) == 2

    def test_discrepancies_register_cli_and_mcp_3893(self, tmp_path: Path) -> None:
        from bathos.mcp import app as mcp_server_app
        from bathos.mcp import mcp_parity_discrepancies_register_tool
        from bathos.mcp_auth import get_or_create_token

        ws = _setup_two_cell_workspace(tmp_path, record_id="wp44-reg-cli-v1")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        pstore = ParityStore(store)

        disc_path = decl_path.parent / "wp44-reg-cli-v1.discrepancies.bth.toml"
        disc_path.write_text(
            '[[discrepancy]]\n'
            'id = "D-CLI-1"\n'
            'topic = "Minor epsilon difference"\n'
            'kind = "contradiction"\n'
            'we_follow = "upstream-ref"\n',
            encoding="utf-8",
        )

        # CLI: bth parity discrepancies register <path> --record-id <id> --decl-path <path> --parity-store <path> --json
        cli_app(
            [
                "parity",
                "discrepancies",
                "register",
                str(disc_path),
                "--record-id",
                "wp44-reg-cli-v1",
                "--decl-path",
                str(decl_path),
                "--parity-store",
                str(store),
                "--json",
            ],
            result_action="return_value",
        )
        parsed_toml = tomllib.loads(disc_path.read_text(encoding="utf-8"))
        assert parsed_toml["discrepancy"][0].get("created"), "CLI must stamp 'created' in TOML"
        cli_sha = hashlib.sha256(disc_path.read_bytes()).hexdigest()
        assert pstore.has(cli_sha), "CLI must store discrepancies_sha256 blob in ParityStore"

        # MCP: parity_discrepancies_register exposed and functional
        exposed = {t.name for t in asyncio.run(mcp_server_app.list_tools())}
        assert "parity_discrepancies_register" in exposed
        disc_path2 = decl_path.parent / "wp44-reg-mcp-v1.discrepancies.bth.toml"
        disc_path2.write_text(
            '[[discrepancy]]\n'
            'id = "D-MCP-1"\n'
            'topic = "Omitted clamp"\n'
            'kind = "omission"\n'
            'we_follow = "upstream-ref"\n',
            encoding="utf-8",
        )
        mcp_res = asyncio.run(
            mcp_parity_discrepancies_register_tool(
                discrepancies_path=str(disc_path2),
                record_id="wp44-reg-cli-v1",
                decl_path=str(decl_path),
                parity_store=str(store),
                token=get_or_create_token(),
            )
        )
        assert mcp_res["ok"] is True, mcp_res
        assert mcp_res["entries_registered"] == 1
        assert mcp_res["created_by_id"]["D-MCP-1"]
        assert pstore.has(mcp_res["discrepancies_sha256"])
        parsed_toml2 = tomllib.loads(disc_path2.read_text(encoding="utf-8"))
        assert parsed_toml2["discrepancy"][0]["created"] == mcp_res["created_by_id"]["D-MCP-1"]

        # P2 #2: structured BathosErrorCode JSON envelopes on invalid params / errors
        from bathos.mcp import parity_discrepancies_register_tool

        err_missing_path = parity_discrepancies_register_tool(record_id="wp44-reg-cli-v1")
        assert err_missing_path["ok"] is False
        assert err_missing_path["error_code"] == "invalid_param"
        assert "resolution_hint" in err_missing_path

        err_missing_id = parity_discrepancies_register_tool(discrepancies_path=str(disc_path2))
        assert err_missing_id["ok"] is False
        assert err_missing_id["error_code"] == "invalid_param"
        assert "resolution_hint" in err_missing_id

        bad_toml = decl_path.parent / "bad.discrepancies.bth.toml"
        bad_toml.write_text("[[discrepancy]\nbroken = ", encoding="utf-8")
        err_bad_toml = asyncio.run(
            mcp_parity_discrepancies_register_tool(
                discrepancies_path=str(bad_toml),
                record_id="wp44-reg-cli-v1",
                decl_path=str(decl_path),
                parity_store=str(store),
                token=get_or_create_token(),
            )
        )
        assert err_bad_toml["ok"] is False
        assert err_bad_toml["error_code"] == "document_invalid"
        assert "resolution_hint" in err_bad_toml

