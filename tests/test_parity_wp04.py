"""Tests for WP04: parity records as an anchored kind & declaration amendments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos import mcp_auth
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import (
    EXCEPTION_TO_CODE,
    BathosErrorCode,
    ParityAmendError,
    ParityAnchorShaMismatchError,
    ParityBackendVersionMismatchError,
    ParityRegisterError,
    ParityVerifyError,
)
from bathos.mcp import mcp_parity_amend_tool, mcp_parity_register_tool
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import _count_prior_records_on_pair, grade_parity_record
from bathos.parity.judgement import append_judgement, judgement_root
from bathos.parity.ledger import (
    _SCHEMA as LEDGER_SCHEMA,
)
from bathos.parity.ledger import (
    KIND_DECLARATION,
    KIND_REGISTRATION,
    append_declaration_once,
    check_index_against_scan,
    indexed_prior_count,
    latest_per_record,
    ledger_coverage_gap,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
    verify_chain,
)
from bathos.parity.metrics import get_backend_identity as real_get_backend_identity
from bathos.parity.register import read_registered_parity_record, register_parity_record
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
)
from bathos.parity.schema import (
    ParityValidationError,
    compute_cell_id,
    validate_declaration,
)
from bathos.parity.store import lint_no_default_store_path
from bathos.runlog.writer import reset_writers_for_test
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed, without_declared_frameworks
from tests._parity_judgements import install_declare_seed, render_test_declaration

runner = CyclopticRunner()

_ACTOR_A: dict[str, Any] = {
    "kind": "agent",
    "name": "amend-reviewer",
    "model": "claude-model-x",
    "session_id": "sess-wp04-a",
    "dispatch_id": "dsp_aaaa000000000001",
    "agent_id": "agt-wp04-a",
}
_ACTOR_B: dict[str, Any] = {
    "kind": "agent",
    "name": "amend-author",
    "model": "claude-model-x",
    "session_id": "sess-wp04-b",
    "dispatch_id": "dsp_bbbb000000000002",
    "agent_id": "agt-wp04-b",
}


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed scaffold judgements on declare so G16 passes in WP04 fixtures."""
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed our code keys so G06/G07 do not mask WP04 registration checks."""
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze ledger clock before test evidence run timestamps for G03."""
    freeze_ledger_clock(monkeypatch)


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _cell_id_from_decl(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _setup_graded_fixture(
    tmp_path: Path,
    *,
    record_id: str = "demo-wp04-v1",
    mode: str = "confirmatory",
    with_evidence: bool = True,
    track_run: bool = True,
    parity_store_explicit: Path | None = None,
) -> tuple[Path, Path, Path, Path, Path, str | None]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")

    store = parity_store_explicit or (tmp_path / "parity_store")
    store.mkdir(parents=True, exist_ok=True)
    cat = tmp_path / "catalog"
    init_catalog(cat)

    raw_toml = render_test_declaration(record_id, impl_name="demo-impl")
    if mode != "confirmatory":
        raw_toml = raw_toml.replace('mode = "confirmatory"', f'mode = "{mode}"')
    raw_toml = raw_toml.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/ref", '
        'commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw_toml = without_declared_frameworks(raw_toml)
    # Use toy tier for concise fixture setup
    raw_toml = raw_toml.replace('data_tier = "production_shape"', 'data_tier = "toy"')
    raw_toml = raw_toml.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw_toml, encoding="utf-8")

    decl = tomllib.loads(raw_toml)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    declare_parity_record(decl_path, parity_store=store)

    if with_evidence:
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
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
                id="r-ev-1",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        from tests._parity_compared_calls import matching_both_sides

        ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store,
            record_id=record_id,
            cell_id=cid,
            run_id="r-ev-1",
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(ours_arr, ref_arr),
        )

    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-11-30T12:00:00Z",
        track_run=track_run,
    )
    return repo, store, cat, decl_path, graded.result_path, graded.grade_run_id


def _append_amend_judgement(
    store_root: Path,
    *,
    judgement_id: str,
    rationale: str = "Observed numerical floor in reference",
    step: str = "amend",
    observed: list[str] | None = None,
    supersedes: str = "",
    actor: dict[str, Any] | None = None,
) -> None:
    obs_list = observed if observed is not None else ["obs_001"]
    payload: dict[str, Any] = {
        "id": judgement_id,
        "step": step,
        "subject": "record:demo-wp04-v1",
        "choice": "loosen atol to match reference decomposition floor",
        "rationale": rationale,
        "alternatives": [
            {
                "option": "keep tight tolerance",
                "why_set_aside": "verified float32 floor exceeds original atol",
            }
        ],
        "actor": actor or _ACTOR_A,
        "created_at": "2026-11-30T11:00:00+00:00",
    }
    if supersedes:
        payload["supersedes"] = supersedes
    if step == "amend":
        payload["observed"] = obs_list
        payload["evidence"] = [
            {
                "observation_id": obs_list[0],
                "bears_on": ["tolerance:f32-owner"],
            }
        ]
        payload["why_original_wrong"] = "initial tolerance was tighter than reference floor"
    else:
        payload["wrong_if"] = "later observation refutes this choice"
    append_judgement(store_root, payload, mirror=None)


def _rewrite_judgement_entry_payload(store_root: Path, seq: int, mutator: Any) -> None:
    entry_path = judgement_root(store_root) / "ledger" / f"entry_{seq:012d}.parquet"
    table = pq.read_table(entry_path).to_pydict()
    body = json.loads(table["payload"][0])
    mutator(body)
    table["payload"][0] = json.dumps(body, sort_keys=True)
    pq.write_table(pa.table(table, schema=LEDGER_SCHEMA), entry_path)


class TestWP04Register:
    def test_register_survives_compact_force_rebuild_and_records_grade_run_id(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, result_path, grade_run_id = _setup_graded_fixture(tmp_path)
        assert grade_run_id is not None

        reg = register_parity_record(
            decl_path,
            result_path=result_path,
            parity_store=store,
            catalog_dir=cat,
        )
        expected_decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        expected_res_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()

        assert reg.record_id == "demo-wp04-v1"
        assert reg.declaration_sha256 == expected_decl_sha
        assert reg.result_sha256 == expected_res_sha
        assert reg.grade_run_id == grade_run_id
        assert reg.anchor.kind == "parity_record"
        assert reg.anchor.label == "demo-wp04-v1"
        assert reg.anchor.path == str(decl_path.resolve())
        assert reg.anchor.sha256 == expected_decl_sha
        assert reg.anchor.content_hash == expected_res_sha
        assert reg.ledger_entry is not None
        assert reg.ledger_entry.kind == KIND_REGISTRATION

        assert verify_chain(store).ok is True
        assert ledger_coverage_gap(store) == []

        # Acceptance: survives compact --force-rebuild
        compact(cat, force_rebuild=True)

        read_back = read_registered_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
        )
        assert read_back.record_id == "demo-wp04-v1"
        assert read_back.declaration_sha256 == expected_decl_sha
        assert read_back.result_sha256 == expected_res_sha
        assert read_back.grade_run_id == grade_run_id
        assert read_back.anchor.kind == "parity_record"

    def test_register_uses_stored_result_without_rereading_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)

        from bathos.parity import register as reg_mod

        real_grade = reg_mod.grade_parity_record
        read_calls: list[Path] = []
        orig_read_bytes = Path.read_bytes

        def _spy_grade(*args: Any, **kwargs: Any) -> Any:
            res = real_grade(*args, **kwargs)
            assert res.stored_result is not None

            def _guarded_read_bytes(self: Path) -> bytes:
                if self.resolve() == result_path.resolve():
                    read_calls.append(self)
                return orig_read_bytes(self)

            monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
            return res

        monkeypatch.setattr(reg_mod, "grade_parity_record", _spy_grade)
        reg = register_parity_record(
            decl_path,
            result_path=result_path,
            parity_store=store,
            catalog_dir=cat,
        )
        assert reg.result_sha256 == hashlib.sha256(result_path.read_bytes()).hexdigest()
        # Only our test assertion above read result_path after grade_parity_record returned.
        assert len(read_calls) == 1

    def test_register_and_read_work_in_log_mode_catalog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        (home / ".bth").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("BTH_LOG_MODE", "1")
        reset_writers_for_test()
        try:
            repo = tmp_path / "repo"
            repo.mkdir(parents=True, exist_ok=True)
            _init_git_repo(repo)
            (repo / ".bth.toml").write_text(
                '[project]\nslug = "demo"\nid = "11111111-2222-3333-4444-555555555555"\n',
                encoding="utf-8",
            )
            monkeypatch.chdir(repo)
            store = tmp_path / "parity_store"
            store.mkdir(parents=True, exist_ok=True)
            cat = tmp_path / "log_catalog"
            cat.mkdir(parents=True, exist_ok=True)
            monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

            raw_toml = without_declared_frameworks(render_test_declaration("demo-log-v1", impl_name="demo-impl"))
            raw_toml = raw_toml.replace('data_tier = "production_shape"', 'data_tier = "toy"')
            raw_toml = raw_toml.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
            decl_path = repo / "demo-log-v1.parity.bth.toml"
            decl_path.write_text(raw_toml, encoding="utf-8")

            declare_parity_record(decl_path, parity_store=store)
            graded = grade_parity_record(
                decl_path,
                parity_store=store,
                catalog_dir=cat,
                as_of="2026-11-30T12:00:00Z",
                track_run=False,
            )
            reg = register_parity_record(
                decl_path,
                result_path=graded.result_path,
                parity_store=store,
                catalog_dir=cat,
            )
            assert reg.anchor.kind == "parity_record"

            read_back = read_registered_parity_record(
                decl_path,
                parity_store=store,
                catalog_dir=cat,
            )
            assert read_back.record_id == "demo-log-v1"
            assert read_back.declaration_sha256 == reg.declaration_sha256
        finally:
            reset_writers_for_test()

    def test_nc_invalid_record_refused(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        store.mkdir()
        cat = tmp_path / "cat"
        init_catalog(cat)

        bad_decl = repo / "bad.parity.bth.toml"
        bad_decl.write_text(
            render_test_declaration("demo-bad-v1").replace('mode = "confirmatory"\n', ""),
            encoding="utf-8",
        )
        with pytest.raises(ParityValidationError):
            register_parity_record(bad_decl, parity_store=store, catalog_dir=cat)

    def test_nc_declared_results_seen_refused_everywhere(self, tmp_path: Path) -> None:
        repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)
        raw = decl_path.read_text(encoding="utf-8")

        for label, mutated in [
            ("parity.results_seen", raw.replace('mode = "confirmatory"', 'mode = "confirmatory"\nresults_seen = false')),
            ("top.results_seen", 'results_seen = false\n' + raw),
            (
                "amendment.results_seen",
                raw
                + '\n[amendment]\nreason = "r"\njudgement_id = "jdg_1111111111111111"\nderived_from_observation = "obs_1"\nresults_seen = true\n',
            ),
        ]:
            parsed = tomllib.loads(mutated)
            issues = validate_declaration(parsed)
            assert any("results_seen" in i.path for i in issues), (label, issues)

            bad_file = repo / f"bad_{label.replace('.', '_')}.parity.bth.toml"
            bad_file.write_text(mutated, encoding="utf-8")
            with pytest.raises(ParityValidationError, match="results_seen"):
                register_parity_record(bad_file, parity_store=store, catalog_dir=cat)
            with pytest.raises(ParityValidationError, match="results_seen"):
                amend_parity_record(bad_file, judgement_id="jdg_1111111111111111", parity_store=store, catalog_dir=cat)

    def test_nc_content_mismatch_refused_and_env_diff_allowed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)

        # 1) Content difference (tampered cell verdict) -> refused
        orig_bytes = result_path.read_bytes()
        obj = json.loads(orig_bytes.decode("utf-8"))
        obj["cells"][0]["verdict"] = "fail"
        result_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityVerifyError):
            register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)

        # 2) Content difference in comparison_backend.file_sha256 -> refused (§3.11)
        obj = json.loads(orig_bytes.decode("utf-8"))
        obj["grade_inputs"]["comparison_backend"]["file_sha256"] = "f" * 64
        result_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityVerifyError) as exc_info:
            register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)
        assert not isinstance(exc_info.value, ParityBackendVersionMismatchError)

        # 3) Disagreeing top-level vs grade_inputs.parity_store copies -> refused (§3.11)
        obj = json.loads(orig_bytes.decode("utf-8"))
        obj["parity_store"]["layer"] = "env:BTH_PARITY_STORE"
        result_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityVerifyError, match="disagree"):
            register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)

        # 4) Environment-only difference: numpy_version differs alone -> allowed cleanly!
        obj = json.loads(orig_bytes.decode("utf-8"))
        obj["grade_inputs"]["comparison_backend"]["numpy_version"] = "2.99.0"
        result_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        def _fake_local_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        with monkeypatch.context() as mp:
            mp.setattr("bathos.parity.grader.get_backend_identity", _fake_local_backend)
            reg_np = register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)
            assert any("numpy" in d for d in reg_np.environment_differences)

        # 5) Environment-only difference: parity_store.path + layer differ (both copies agree) -> allowed cleanly!
        obj = json.loads(orig_bytes.decode("utf-8"))
        exported_ps = {"path": "/exporter/machine/parity_store", "layer": "env:BTH_PARITY_STORE"}
        obj["parity_store"] = dict(exported_ps)
        obj["grade_inputs"]["parity_store"] = dict(exported_ps)
        result_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        reg_ps = register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)
        assert any("parity_store.path" in d for d in reg_ps.environment_differences)
        assert any("parity_store.layer" in d for d in reg_ps.environment_differences)

    def test_nc_edited_registered_declaration_detected_on_read(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)
        with pytest.raises(ParityRegisterError, match="No registered parity_record"):
            read_registered_parity_record(decl_path, parity_store=store, catalog_dir=cat)

        register_parity_record(decl_path, result_path=result_path, parity_store=store, catalog_dir=cat)

        # Edit the already-registered declaration file on disk
        decl_path.write_text(decl_path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")

        with pytest.raises(ParityAnchorShaMismatchError, match="modified after registration"):
            read_registered_parity_record(decl_path, parity_store=store, catalog_dir=cat)


class TestWP04LedgerIsolation:
    def test_registration_entries_never_interfere_with_declarations_or_index(self, tmp_path: Path) -> None:
        repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)
        decl_bytes = decl_path.read_bytes()
        decl_sha = hashlib.sha256(decl_bytes).hexdigest()
        decl_data = tomllib.loads(decl_bytes.decode("utf-8"))

        reg = register_parity_record(
            decl_path,
            result_path=result_path,
            parity_store=store,
            catalog_dir=cat,
        )
        assert reg.ledger_entry is not None
        assert reg.ledger_entry.kind == KIND_REGISTRATION

        entries = read_entries(store)
        latest = latest_per_record(entries)
        assert latest["demo-wp04-v1"].kind == KIND_DECLARATION
        assert latest["demo-wp04-v1"].declaration_sha256 == decl_sha

        # Re-declaring the exact same declaration bytes still dedups even after registration.
        dup = append_declaration_once(
            store,
            record_id="demo-wp04-v1",
            declaration_sha256=decl_sha,
            pair_key=pair_key_string(pair_identity_key(decl_data)),
            payload={"record_id": "demo-wp04-v1", "declaration_sha256": decl_sha},
        )
        assert dup is None

        # Index verification and prior-record counts stay exact with KIND_REGISTRATION present.
        refresh_index(store, persist=True)
        verdict = check_index_against_scan(store, _count_prior_records_on_pair)
        assert verdict.ok is True, verdict
        assert indexed_prior_count(store, decl_data, "other-record-v1") == 1

        # Amending after registration chains its KIND_DECLARATION entry onto the prior declaration.
        _append_amend_judgement(store, judgement_id="jdg_aaaa000000000010", rationale="Post-register amend")
        amended = amend_parity_record(
            decl_path,
            judgement_id="jdg_aaaa000000000010",
            parity_store=store,
            catalog_dir=cat,
        )
        assert amended.ledger_entry.kind == KIND_DECLARATION
        decl_entries = [e for e in read_entries(store) if e.kind == KIND_DECLARATION]
        assert len(decl_entries) == 2
        assert amended.ledger_entry.supersedes == decl_entries[0].entry_id
        assert check_index_against_scan(store, _count_prior_records_on_pair).ok is True


class TestWP04Amend:
    def test_nc_amend_after_results_without_judgement_refused(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)
        before_bytes = decl_path.read_bytes()
        before_entries = read_entries(store)

        with pytest.raises(ParityAmendError, match="requires an 'amend' judgement"):
            amend_parity_record(decl_path, parity_store=store, catalog_dir=cat)

        with pytest.raises(ParityAmendError, match="not found"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_0000000000009999",
                parity_store=store,
                catalog_dir=cat,
            )

        assert decl_path.read_bytes() == before_bytes
        assert read_entries(store) == before_entries

    def test_nc_amend_judgement_wrong_step_superseded_or_tampered_refused(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)

        # 1) Wrong step
        _append_amend_judgement(
            store,
            judgement_id="jdg_1111000000000001",
            step="choose_metric",
            rationale="valid rationale for wrong step",
        )
        with pytest.raises(ParityAmendError, match="not an 'amend' judgement"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_1111000000000001",
                parity_store=store,
                catalog_dir=cat,
            )

        # 2) Superseded amend judgement
        _append_amend_judgement(
            store,
            judgement_id="jdg_1111000000000002",
            rationale="first amend judgement",
        )
        _append_amend_judgement(
            store,
            judgement_id="jdg_1111000000000003",
            rationale="superseding amend judgement",
            supersedes="jdg_1111000000000002",
        )
        with pytest.raises(ParityAmendError, match="superseded"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_1111000000000002",
                parity_store=store,
                catalog_dir=cat,
            )

        # 3) Actor independence check when not_actor is provided
        with pytest.raises(ParityAmendError, match="same actor"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_1111000000000003",
                parity_store=store,
                catalog_dir=cat,
                not_actor=_ACTOR_A,
            )

        # 4) Tampered judgement chain entry -> refused
        _rewrite_judgement_entry_payload(
            store,
            1,
            lambda body: body.__setitem__("rationale", "tampered rationale"),
        )
        with pytest.raises(ParityAmendError, match="broken"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_1111000000000003",
                parity_store=store,
                catalog_dir=cat,
            )

    def test_nc_stored_amend_judgement_empty_rationale_refused(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)
        _append_amend_judgement(
            store,
            judgement_id="jdg_1111000000000004",
            rationale="valid initial rationale",
        )
        # Simulate a stored chain entry whose rationale is empty while preserving entry_hash
        # by mutating payload + recomputing entry_hash on the sole chain entry.
        from dataclasses import asdict

        from bathos.parity.ledger import entry_hash_of
        from bathos.parity.ledger import read_entries as _read_ledger_entries

        j_root = judgement_root(store)
        j_entries = _read_ledger_entries(j_root)
        target_seq = len(j_entries)
        entry_path = j_root / "ledger" / f"entry_{target_seq:012d}.parquet"
        row_dict = asdict(j_entries[-1])
        body = json.loads(row_dict["payload"])
        body["rationale"] = "   "
        row_dict["payload"] = json.dumps(body, sort_keys=True, separators=(",", ":"))
        row_dict["entry_hash"] = entry_hash_of(row_dict)
        pq.write_table(
            pa.table({k: [v] for k, v in row_dict.items()}, schema=LEDGER_SCHEMA),
            entry_path,
        )

        with pytest.raises(ParityAmendError, match="empty rationale"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_1111000000000004",
                parity_store=store,
                catalog_dir=cat,
            )

    def test_amend_with_valid_judgement_writes_version_and_superseding_ledger_entry(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)
        prev_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        entries_before = read_entries(store)
        assert len(entries_before) == 1
        assert entries_before[0].kind == KIND_DECLARATION

        _append_amend_judgement(
            store,
            judgement_id="jdg_2222000000000001",
            rationale="Verified reference decomposition floor requires wider atol",
            observed=["obs_floor_001"],
            actor=_ACTOR_A,
        )

        res = amend_parity_record(
            decl_path,
            judgement_id="jdg_2222000000000001",
            parity_store=store,
            catalog_dir=cat,
            not_actor=_ACTOR_B,
        )

        assert res.record_id == "demo-wp04-v1"
        assert res.previous_declaration_sha256 == prev_sha
        assert res.supersedes == f"demo-wp04-v1@{prev_sha[:12]}"
        assert res.declaration_sha256 != prev_sha
        assert res.results_seen is True
        assert res.judgement_id == "jdg_2222000000000001"
        assert res.reason == "Verified reference decomposition floor requires wider atol"
        assert res.derived_from_observation == "obs_floor_001"
        assert res.ledger_entry.kind == KIND_DECLARATION
        assert res.ledger_entry.supersedes == entries_before[0].entry_id

        updated = tomllib.loads(decl_path.read_bytes().decode("utf-8"))
        assert updated["parity"]["supersedes"] == f"demo-wp04-v1@{prev_sha[:12]}"
        assert updated["amendment"]["judgement_id"] == "jdg_2222000000000001"
        assert updated["amendment"]["reason"] == "Verified reference decomposition floor requires wider atol"
        assert updated["amendment"]["derived_from_observation"] == "obs_floor_001"
        assert validate_declaration(updated) == []

        assert verify_chain(store).ok is True
        assert ledger_coverage_gap(store) == []

    def test_amend_exploratory_after_results_succeeds_without_judgement(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(
            tmp_path, record_id="demo-exp-v1", mode="exploratory"
        )
        res = amend_parity_record(
            decl_path,
            reason="Exploratory tolerance sweep",
            parity_store=store,
            catalog_dir=cat,
        )
        assert res.results_seen is True
        assert res.reason == "Exploratory tolerance sweep"
        assert verify_chain(store).ok is True


class TestWP04CliMcpAndHygiene:
    def test_cli_register_and_amend_end_to_end(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)

        reg_out = runner.invoke(
            app,
            [
                "parity",
                "register",
                str(decl_path),
                "--result-path",
                str(result_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert reg_out.exit_code == 0, reg_out.output
        reg_json = json.loads(reg_out.output)
        assert reg_json["ok"] is True
        assert reg_json["anchor_kind"] == "parity_record"

        # Refused amend exits 1 with structured error_code
        bad_amend = runner.invoke(
            app,
            [
                "parity",
                "amend",
                str(decl_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert bad_amend.exit_code == 1
        bad_json = json.loads(bad_amend.output)
        assert bad_json["ok"] is False
        assert bad_json["error_code"] == BathosErrorCode.PARITY_AMEND_ERROR.value

        # Valid amend exits 0
        _append_amend_judgement(
            store,
            judgement_id="jdg_3333000000000001",
            rationale="CLI amend reason",
            observed=["obs_cli_001"],
        )
        good_amend = runner.invoke(
            app,
            [
                "parity",
                "amend",
                str(decl_path),
                "--judgement-id",
                "jdg_3333000000000001",
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert good_amend.exit_code == 0, good_amend.output
        good_json = json.loads(good_amend.output)
        assert good_json["ok"] is True
        assert good_json["judgement_id"] == "jdg_3333000000000001"
        assert good_json["reason"] == "CLI amend reason"
        assert good_json["derived_from_observation"] == "obs_cli_001"

    def test_mcp_parity_register_and_amend(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
        token = mcp_auth.get_or_create_token()
        _repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)

        reg_env = asyncio.run(
            mcp_parity_register_tool(
                declaration_path=str(decl_path),
                result_path=str(result_path),
                parity_store=str(store),
                catalog_dir=str(cat),
                token=token,
            )
        )
        assert reg_env["ok"] is True, reg_env
        assert reg_env["anchor"]["kind"] == "parity_record"

        bad_env = asyncio.run(
            mcp_parity_amend_tool(
                declaration_path=str(decl_path),
                parity_store=str(store),
                catalog_dir=str(cat),
                token=token,
            )
        )
        assert bad_env["ok"] is False
        assert bad_env["error_code"] == BathosErrorCode.PARITY_AMEND_ERROR.value

        _append_amend_judgement(
            store,
            judgement_id="jdg_4444000000000001",
            rationale="MCP amend reason",
            observed=["obs_mcp_001"],
        )
        good_env = asyncio.run(
            mcp_parity_amend_tool(
                declaration_path=str(decl_path),
                judgement_id="jdg_4444000000000001",
                parity_store=str(store),
                catalog_dir=str(cat),
                token=token,
            )
        )
        assert good_env["ok"] is True, good_env
        assert good_env["judgement_id"] == "jdg_4444000000000001"
        assert good_env["reason"] == "MCP amend reason"
        assert good_env["derived_from_observation"] == "obs_mcp_001"

    def test_error_codes_and_lint_store(self) -> None:
        assert EXCEPTION_TO_CODE["ParityRegisterError"] is BathosErrorCode.PARITY_REGISTER_ERROR
        assert EXCEPTION_TO_CODE["ParityAmendError"] is BathosErrorCode.PARITY_AMEND_ERROR
        assert EXCEPTION_TO_CODE["ParityAnchorShaMismatchError"] is BathosErrorCode.PARITY_ANCHOR_SHA_MISMATCH
        parity_dir = Path(__file__).resolve().parent.parent / "src" / "bathos" / "parity"
        assert lint_no_default_store_path(parity_dir) == []


class TestWP04PreResultsAmend:
    _SRC_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    _CONV_SHA = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180"

    def _setup_pending_conversion_decl(self, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)

        raw = without_declared_frameworks(render_test_declaration("demo-pre-v1", impl_name="demo-impl"))
        raw = raw.replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
            'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/ref", '
            'commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        raw = raw + (
            "\n[implementation.weights]\n"
            'source_checkpoint_status = "pending_conversion"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{self._SRC_SHA}"\n'
        )
        decl_path = repo / "demo-pre-v1.parity.bth.toml"
        decl_path.write_text(raw, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        return repo, store, cat, decl_path

    def test_pre_results_pending_conversion_to_rederived_amend_yields_prospective(self, tmp_path: Path) -> None:
        repo, store, cat, decl_path = self._setup_pending_conversion_decl(tmp_path)

        # Convert weights and update declaration to rederived before any runs
        weights_file = repo / "data" / "weights" / "converted.eqx.zst"
        weights_file.parent.mkdir(parents=True)
        wbytes = b"converted-equinox-weights"
        weights_file.write_bytes(wbytes)
        wsha = hashlib.sha256(wbytes).hexdigest()

        updated_text = decl_path.read_text(encoding="utf-8").replace(
            'source_checkpoint_status = "pending_conversion"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{self._SRC_SHA}"\n',
            'source_checkpoint_status = "rederived"\n'
            'artifact_path = "data/weights/converted.eqx.zst"\n'
            f'artifact_sha256 = "{wsha}"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{self._SRC_SHA}"\n',
        )
        decl_path.write_text(updated_text, encoding="utf-8")

        res = amend_parity_record(
            decl_path,
            reason="Completed Equinox weight conversion before first run",
            parity_store=store,
            catalog_dir=cat,
        )
        assert res.results_seen is False
        assert res.phase == "pre_results"
        assert res.judgement_id == ""
        parsed = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        assert parsed["amendment"]["phase"] == "pre_results"
        assert validate_declaration(parsed) == []

        # Write a run citing v2 after v2 was anchored -> grades as prospective!
        decl_sha_v2 = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        cid = _cell_id_from_decl(parsed)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=decl_sha_v2,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-after-v2",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _oa_v2 = np.array([1.0, 2.0], dtype=np.float32)
        _ra_v2 = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-pre-v1",
            cell_id=cid,
            run_id="r-after-v2",
            ours_arrays={"scores": _oa_v2},
            reference_arrays={"scores": _ra_v2},
            input_sha256={"ours": ["3b7d1f9e" * 8], "reference": ["3b7d1f9e" * 8]},
            compared_calls=matching_both_sides({"scores": _oa_v2}, {"scores": _ra_v2}),
        )
        seed_passing_nc(store, cat, "demo-pre-v1", "score-main")
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert graded.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
        assert graded.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"

    def test_pre_results_amend_with_optional_judgement_without_observed(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path = self._setup_pending_conversion_decl(tmp_path)

        # Optional pre-results judgement (e.g. set_tolerance without observed) is verified & accepted
        append_judgement(
            store,
            {
                "id": "jdg_5555000000000001",
                "step": "set_tolerance",
                "subject": "record:demo-pre-v1",
                "choice": "pre-results refinement",
                "rationale": "Pre-results adjustment rationale",
                "wrong_if": "later test disproves",
                "actor": _ACTOR_A,
                "created_at": "2026-11-30T11:00:00+00:00",
            },
            mirror=None,
        )
        res = amend_parity_record(
            decl_path,
            judgement_id="jdg_5555000000000001",
            parity_store=store,
            catalog_dir=cat,
        )
        assert res.results_seen is False
        assert res.phase == "pre_results"
        assert res.judgement_id == "jdg_5555000000000001"
        assert res.reason == "Pre-results adjustment rationale"

        # Superseded optional judgement is refused pre-results too
        append_judgement(
            store,
            {
                "id": "jdg_5555000000000002",
                "step": "set_tolerance",
                "subject": "record:demo-pre-v1",
                "choice": "newer pre-results refinement",
                "rationale": "Superseding rationale",
                "wrong_if": "later test disproves",
                "supersedes": "jdg_5555000000000001",
                "actor": _ACTOR_A,
                "created_at": "2026-11-30T11:05:00+00:00",
            },
            mirror=None,
        )
        with pytest.raises(ParityAmendError, match="superseded"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_5555000000000001",
                parity_store=store,
                catalog_dir=cat,
            )

        # Missing optional judgement is refused pre-results too
        with pytest.raises(ParityAmendError, match="not found"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_5555000000009999",
                parity_store=store,
                catalog_dir=cat,
            )

    def test_pre_results_amend_with_full_amend_judgement_emits_post_results_phase(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path = self._setup_pending_conversion_decl(tmp_path)
        _append_amend_judgement(
            store,
            judgement_id="jdg_6666000000000001",
            rationale="Full amend judgement supplied pre-results",
            observed=["obs_pre_001"],
        )
        res = amend_parity_record(
            decl_path,
            judgement_id="jdg_6666000000000001",
            parity_store=store,
            catalog_dir=cat,
        )
        assert res.results_seen is False
        assert res.phase == "post_results"

    def test_nc_amend_refuses_pre_results_phase_after_results_seen_and_refuses_placeholders(
        self, tmp_path: Path
    ) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)
        _append_amend_judgement(
            store,
            judgement_id="jdg_7777000000000001",
            rationale="Post-results judgement",
            observed=["obs_post_001"],
        )
        # Even with a valid judgement, phase="pre_results" after results_seen=True is refused
        with pytest.raises(ParityAmendError, match="pre_results"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_7777000000000001",
                phase="pre_results",
                parity_store=store,
                catalog_dir=cat,
            )

        # CLI --phase pre_results also refused
        cli_bad = runner.invoke(
            app,
            [
                "parity",
                "amend",
                str(decl_path),
                "--judgement-id",
                "jdg_7777000000000001",
                "--phase",
                "pre_results",
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert cli_bad.exit_code == 1
        assert json.loads(cli_bad.output)["error_code"] == BathosErrorCode.PARITY_AMEND_ERROR.value

        # Placeholders in declaration refused by amend (strict allow_draft=False)
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8").replace(
                "https://github.com/bathos-tests/", "https://github.com/example/"
            ),
            encoding="utf-8",
        )
        with pytest.raises(ParityValidationError, match="G01_PLACEHOLDER"):
            amend_parity_record(
                decl_path,
                judgement_id="jdg_7777000000000001",
                parity_store=store,
                catalog_dir=cat,
            )


class TestParityQuickwins4157And4156:
    def test_4157_register_preserves_result_sha_and_where_registered_finds_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
        token = mcp_auth.get_or_create_token()
        repo, store, cat, decl_path, result_path, _gid = _setup_graded_fixture(tmp_path)

        before_bytes = result_path.read_bytes()
        before_sha = hashlib.sha256(before_bytes).hexdigest()
        assert json.loads(before_bytes.decode("utf-8"))["ledger_entry_id"] is None

        # Unregistered result reports registered=False cleanly
        unreg = runner.invoke(
            app,
            [
                "parity",
                "where-registered",
                str(result_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert unreg.exit_code == 0, unreg.output
        unreg_json = json.loads(unreg.output)
        assert unreg_json["ok"] is True
        assert unreg_json["registered"] is False
        assert unreg_json["result_file_ledger_entry_id"] is None

        # Register via CLI
        reg1 = runner.invoke(
            app,
            [
                "parity",
                "register",
                str(decl_path),
                "--result-path",
                str(result_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert reg1.exit_code == 0, reg1.output
        reg1_json = json.loads(reg1.output)
        entry_id = reg1_json["ledger_entry_id"]
        assert entry_id is not None
        assert reg1_json["result_file_ledger_entry_id"] is None
        assert "where-registered" in reg1_json["registration_note"]

        # Result file on disk is byte-identical so result_sha256 & grade --verify hold
        assert result_path.read_bytes() == before_bytes
        assert hashlib.sha256(result_path.read_bytes()).hexdigest() == before_sha
        verify_res = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            output_path=result_path,
            verify=True,
            track_run=False,
        )
        assert verify_res.verified is True

        # Store registration metadata persists ledger_entry_id
        reg_meta = json.loads((store / "registrations" / "demo-wp04-v1.json").read_text())
        assert reg_meta["ledger_entry_id"] == entry_id

        # Idempotent re-register still surfaces the real ledger_entry_id
        reg2 = runner.invoke(
            app,
            [
                "parity",
                "register",
                str(decl_path),
                "--result-path",
                str(result_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert reg2.exit_code == 0, reg2.output
        reg2_json = json.loads(reg2.output)
        assert reg2_json["ledger_entry_id"] == entry_id

        # CLI `bth parity where-registered <result>` finds the registration
        where_cli = runner.invoke(
            app,
            [
                "parity",
                "where-registered",
                str(result_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert where_cli.exit_code == 0, where_cli.output
        where_json = json.loads(where_cli.output)
        assert where_json["registered"] is True
        assert where_json["ledger_entry_id"] == entry_id
        assert where_json["ledger_registered"] is True
        assert where_json["anchor_registered"] is True
        assert where_json["meta_registered"] is True
        assert where_json["result_sha256"] == before_sha
        assert where_json["result_file_ledger_entry_id"] is None

        # MCP `parity_where_registered` & `parity_register` mirror this cleanly
        from bathos.mcp import mcp_parity_where_registered_tool

        where_mcp = asyncio.run(
            mcp_parity_where_registered_tool(
                target_path=str(result_path),
                parity_store=str(store),
                catalog_dir=str(cat),
                project_root=str(repo),
            )
        )
        assert where_mcp["ok"] is True
        assert where_mcp["registered"] is True
        assert where_mcp["ledger_entry_id"] == entry_id

        reg_mcp = asyncio.run(
            mcp_parity_register_tool(
                declaration_path=str(decl_path),
                result_path=str(result_path),
                parity_store=str(store),
                catalog_dir=str(cat),
                project_root=str(repo),
                token=token,
            )
        )
        assert reg_mcp["ok"] is True
        assert reg_mcp["ledger_entry_id"] == entry_id

    def test_4156_amend_warns_about_prior_sha_evidence_runs_cli_and_mcp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
        token = mcp_auth.get_or_create_token()
        repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(tmp_path)

        _append_amend_judgement(
            store,
            judgement_id="jdg_4156000000000001",
            rationale="Amend with prior evidence runs present",
            observed=["obs_4156_001"],
        )

        # CLI JSON output includes structured fields and explicit warning
        cli_json = runner.invoke(
            app,
            [
                "parity",
                "amend",
                str(decl_path),
                "--judgement-id",
                "jdg_4156000000000001",
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--json",
            ],
        )
        assert cli_json.exit_code == 0, cli_json.output
        payload = json.loads(cli_json.output)
        assert payload["ok"] is True
        assert payload["prior_evidence_run_count"] == 1
        assert payload["prior_evidence_run_ids"] == ["r-ev-1"]
        assert payload["prior_evidence_effect"] == "not_run / ordering_other_version"
        assert "r-ev-1" in payload["warning"]
        assert "ordering_other_version" in payload["warning"]
        assert "not_run" in payload["warning"]

        # Non-JSON CLI text output also prints the warning
        _append_amend_judgement(
            store,
            judgement_id="jdg_4156000000000002",
            rationale="Second amend for text CLI output",
            observed=["obs_4156_002"],
            supersedes="jdg_4156000000000001",
        )
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8") + "\n# second edit\n",
            encoding="utf-8",
        )
        cli_text = runner.invoke(
            app,
            [
                "parity",
                "amend",
                str(decl_path),
                "--judgement-id",
                "jdg_4156000000000002",
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
            ],
        )
        assert cli_text.exit_code == 0, cli_text.output
        assert "WARNING:" in cli_text.output
        assert "r-ev-1" in cli_text.output
        assert "ordering_other_version" in cli_text.output

        # MCP response includes the same structured fields & warning
        _append_amend_judgement(
            store,
            judgement_id="jdg_4156000000000003",
            rationale="Third amend for MCP output",
            observed=["obs_4156_003"],
            supersedes="jdg_4156000000000002",
        )
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8") + "\n# third edit\n",
            encoding="utf-8",
        )
        mcp_res = asyncio.run(
            mcp_parity_amend_tool(
                declaration_path=str(decl_path),
                judgement_id="jdg_4156000000000003",
                parity_store=str(store),
                catalog_dir=str(cat),
                project_root=str(repo),
                token=token,
            )
        )
        assert mcp_res["ok"] is True
        assert mcp_res["prior_evidence_run_count"] == 1
        assert mcp_res["prior_evidence_run_ids"] == ["r-ev-1"]
        assert mcp_res["prior_evidence_effect"] == "not_run / ordering_other_version"
        assert "ordering_other_version" in mcp_res["warning"]

    def test_4156_pre_results_amend_with_no_evidence_emits_no_warning(
        self, tmp_path: Path
    ) -> None:
        _repo, store, cat, decl_path, _res_path, _gid = _setup_graded_fixture(
            tmp_path, record_id="demo-noev-v1", with_evidence=False
        )
        res = amend_parity_record(
            decl_path,
            reason="Pre-results adjustment before any runs",
            parity_store=store,
            catalog_dir=cat,
        )
        assert res.prior_evidence_run_ids == ()
        assert res.evidence_warning is None

    def test_4157_where_registered_rejects_non_object_json_cleanly(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.register import where_registered

        bad_json = tmp_path / "array.JSON"
        bad_json.write_text("[]\n", encoding="utf-8")
        with pytest.raises(ParityRegisterError, match="expected JSON object"):
            where_registered(bad_json, catalog_dir=tmp_path / "cat")

        cli_res = runner.invoke(
            app,
            ["parity", "where-registered", str(bad_json), "--json"],
        )
        assert cli_res.exit_code == 1
        payload = json.loads(cli_res.output)
        assert payload["ok"] is False
        assert "expected JSON object" in payload["error"]

def _hex(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


_SPEC_A = _hex("spec revision a")
_SPEC_B = _hex("spec revision b")



@pytest.mark.parametrize(
    ("declared", "amended"),
    [("a", "b"), ("ab", "a"), ("a", "ba")],
    ids=["replaced", "truncated", "reordered"],
)
def test_amend_refuses_spec_sha_chain_that_is_not_appended(
    tmp_path: Path, declared: str, amended: str
) -> None:
    shas = {"a": _SPEC_A, "b": _SPEC_B}
    store, cat, decl_path = _declare_with_spec_chain(tmp_path, [shas[c] for c in declared])
    _write_spec_chain(decl_path, [shas[c] for c in declared], [shas[c] for c in amended])
    text_before = decl_path.read_text(encoding="utf-8")
    entries_before = read_entries(store)

    with pytest.raises(ParityValidationError, match="append-only"):
        amend_parity_record(
            decl_path, reason="spec change", parity_store=store, catalog_dir=cat
        )

    assert decl_path.read_text(encoding="utf-8") == text_before
    assert read_entries(store) == entries_before


def test_amend_accepts_appended_spec_sha(tmp_path: Path) -> None:
    store, cat, decl_path = _declare_with_spec_chain(tmp_path, [_SPEC_A])
    _write_spec_chain(decl_path, [_SPEC_A], [_SPEC_A, _SPEC_B])
    res = amend_parity_record(
        decl_path, reason="spec change", parity_store=store, catalog_dir=cat
    )
    assert res.declaration_sha256 != res.previous_declaration_sha256


def _chain_line(chain: list[str]) -> str:
    return "spec_sha256 = [" + ", ".join(f'"{s}"' for s in chain) + "]\n"


def _write_spec_chain(decl_path: Path, old: list[str], new: list[str]) -> None:
    text = decl_path.read_text(encoding="utf-8")
    assert _chain_line(old) in text
    decl_path.write_text(text.replace(_chain_line(old), _chain_line(new)), encoding="utf-8")


def _declare_with_spec_chain(tmp_path: Path, chain: list[str]) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "parity_store"
    store.mkdir()
    cat = tmp_path / "catalog"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("demo-chain-v1", impl_name="demo"))
    raw = raw.replace('mode = "confirmatory"', 'mode = "exploratory"')
    assert "[provenance]" not in raw
    decl_path = repo / "demo-chain-v1.parity.bth.toml"
    decl_path.write_text(
        raw
        + "\n[provenance]\n"
        + _chain_line(chain)
        + 'spec_author = "spec-author-session"\n'
        + 'implementer_sessions = ["implementer-session"]\n'
        + f'deny_policy_sha256 = "{_hex("policy")}"\n'
        + 'level_claimed = "L2-hook"\n'
        + f'verifier_only_toml_sha256 = "{_hex("verifier")}"\n',
        encoding="utf-8",
    )
    declare_parity_record(decl_path, parity_store=store)
    return store, cat, decl_path


def test_report_says_where_the_clean_room_level_comes_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, store, cat, decl_path, res_path, _gid = _setup_graded_fixture(tmp_path)
    _, report = build_parity_report(
        res_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    # only the rendering is under test: the provenance section is replaced below
    monkeypatch.setattr(
        "bathos.parity.report.verify_report_tier_chain_in_memory", lambda _report: None
    )
    report = dict(report)
    report["provenance"] = {"clean_room": True, "level_achieved": "not computed", "modules": []}
    for text in (render_report_markdown(report), render_report_html(report)):
        assert "level_achieved=not computed" not in text
        assert "bth cleanroom audit" in text
    report["provenance"] = {"clean_room": False, "level_achieved": "not computed", "modules": []}
    assert "level_achieved=not computed" in render_report_markdown(report)
