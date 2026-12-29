"""Tests for WP05d: minimal grader, five axes, dual display, grade --verify, and legacy alias."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.archived_items import (
    ArchivedItemRecord,
    append_archived_item_record,
    write_archived_item_fragment,
)
from bathos.catalog import init_catalog, read_runs, write_run
from bathos.compact import compact
from bathos.parity import ParityEvidence, compute_grade, legacy_literature_grade
from bathos.parity.axes import RING0_ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.declare import ParityDeclareError, declare_parity_record
from bathos.parity.evidence import CellEvidenceError, write_cell_evidence
from bathos.parity.grader import ParityVerifyError, grade_parity_record, register_overlay_hook
from bathos.parity.npy_stdlib import canonical_array_digest, encode_npz
from bathos.parity.schema import (
    ALL_G_CODES,
    ParityValidationError,
    compute_cell_id,
    render_declaration_scaffold,
)
from bathos.parity.sealed_dump import ingest_sealed_dump
from bathos.parity.store import ParityStore, atomic_write_json
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed, write_pin_copy
from tests._parity_judgements import (
    install_declare_seed,
    materialize_test_declaration,
    render_test_declaration,
)


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every declare in this module records the scaffold's judgements (G16, WP05a). See _parity_judgements."""
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run carries a complete code key, so G06 is not what these tests are about (WP05a part B)."""
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ledger entries carry a fixed stamp, so G03 never depends on wall-clock order (WP05a). See _parity_clock."""
    freeze_ledger_clock(monkeypatch)


def _run_bth_cli(
    *args: str, env_extra: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "bathos.cli_cyclopts", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _sha_file(path: Path) -> str:
    """The sha256 a run row carries when it is launched with this declaration file (G03, §3.17)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _after_declare(fixed: datetime) -> datetime:
    """A run timestamp that keeps *fixed*'s offset within its day but lands after this test's declaration.

    G03 orders each run against the ledger entry the test has just written. This module freezes the
    ledger clock (``_ledger_clock_frozen``, LEDGER_CLOCK in the past), so any later timestamp is after it;
    the helper still keeps the relative order between the fixed timestamps and is not redundant for
    that. Still used by the tests below.
    """
    return datetime.now(UTC) + timedelta(hours=1) + (fixed - datetime(2026, 11, 24, tzinfo=UTC))


def _after_declare_iso() -> str:
    """An ISO-8601 UTC timestamp after this test's declaration, for a test double's ``timestamp``."""
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


def _cell_id_from_decl(decl: dict, idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


class TestAxisEnumeration:
    """Table-driven test enumerating combinations across §9.3 verdicts, overlays, and states."""

    @pytest.mark.parametrize(
        "verdict,stale,u_val,x_empty,has_reg,sha_same,is_exp",
        list(
            itertools.product(
                (
                    "pass",
                    "fail",
                    "not_run",
                    "not_covered",
                    "waived",
                    "inconclusive",
                    "contested",
                    "declared_deviation",
                ),
                (False, True),
                (None, 0, 2),
                (True, False),
                (False, True),
                (True, False),
                (False, True),
            )
        ),
    )
    def test_total_five_axis_enumeration(
        self,
        verdict: str,
        stale: bool,
        u_val: int | None,
        x_empty: bool,
        has_reg: bool,
        sha_same: bool,
        is_exp: bool,
    ) -> None:
        decl = tomllib.loads(render_declaration_scaffold("enum-v1"))
        if is_exp:
            decl["reference"][0] = {
                "id": "exp-1",
                "role": "comparator",
                "kind": "experimental_data",
                "identity": {"accession": "PRJNA000", "assay": "dms"},
                "licence": "CC0",
            }
            decl["use"][0]["parity_kind"] = "association"
        active = set(ALL_G_CODES) if x_empty else set(RING0_ACTIVE_G_CODES)
        kind = "association" if is_exp else "within_tolerance"
        cells = [
            {
                "cell_id": "0" * 16,
                "data_tier": "toy",
                "declared_kind": kind,
                "verdict": verdict,
                "overlays": ["stale(code)"] if stale else [],
                "exploratory": False,
            }
        ]
        clauses, gates, _counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=active,
            baseline_sha="a" * 64,
            graded_sha="a" * 64 if sha_same else "b" * 64,
            has_registered_declaration=has_reg,
            knobs_uncovered=u_val,
        )
        assert len(gates) == 26
        assert len(clauses) == 1
        axes = clauses[0]["axes"]

        # Exactly one value per axis
        expected_pass = "VALID" if is_exp else "PASSES"
        r_val = axes["result"]["value"]
        if verdict in ("not_run", "not_covered", "waived"):
            assert r_val == "NO RESULT"
        elif verdict == "fail":
            assert r_val == "FAILS"
        elif verdict == "contested":
            assert r_val == "CONTESTED"
        elif verdict == "inconclusive":
            assert r_val == "INCONCLUSIVE"
        elif verdict == "declared_deviation":
            # V is empty when only D exists -> NO RESULT per §9.3.2 ("Deviations alone")
            assert r_val == "NO RESULT"
        else:
            assert r_val == expected_pass

        cov_val = axes["coverage"]["value"]
        if verdict not in ("not_run", "not_covered") and u_val == 0:
            assert cov_val == "full"
        else:
            assert cov_val == "partial"

        assur_val = axes["assurance"]["value"]
        assert assur_val == ("gated" if x_empty else "PROVISIONAL")

        fresh_val = axes["freshness"]["value"]
        in_r_or_d = verdict in (
            "pass",
            "fail",
            "not_run",
            "inconclusive",
            "contested",
            "declared_deviation",
        )
        assert fresh_val == ("stale" if (stale and in_r_or_d) else "current")

        reg_val = axes["registration"]["value"]
        if not sha_same:
            assert reg_val == "amended"
        elif has_reg:
            assert reg_val == "prospective"
        else:
            assert reg_val == "retrospective"


class TestMinimalGraderAndNCs:
    def _setup_workspace(self, tmp_path: Path) -> tuple[Path, Path, Path, Path, dict]:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        decl_path = repo / "demo.parity.bth.toml"
        decl = tomllib.loads(render_test_declaration("demo-record-v1"))
        decl["reference"][0] = {
            "id": "upstream-ref",
            "role": "comparator",
            "kind": "upstream_live",
            "identity": {
                "repo": "https://github.com/bathos-tests/upstream",
                "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
            },
            "licence": "MIT",
        }
        # Rewrite TOML using upstream_live for reference_arrays fixture tests
        raw_toml = render_test_declaration("demo-record-v1").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        return repo, store, cat, decl_path, decl

    def test_good_record_passes_and_verify_succeeds(self, tmp_path: Path) -> None:
        # Note: previously passed without registering a Run row in cat; B1 requires a terminal Run in catalog.
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        res_decl = declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="run-good",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        ours = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        ref = np.array([1.0 + 1e-6, 2.0, 3.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="run-good",
            ours_arrays={"scores": ours},
            reference_arrays={"scores": ref},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")

        graded = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-24T12:00:00Z"
        )
        assert graded.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
        # WP05a: the record was declared before its run, with empty prior_runs, so the ledger holds a
        # registered declaration and registration reads prospective (spec §3.17.3). Was retrospective.
        assert graded.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
        # Ring 0 + Ring 1 + Ring 2 + Ring 3 (WP55) -> 24 active applicable, 0 pending.
        assert graded.result["clauses"][0]["axes"]["assurance"]["pending_count"] == 0
        assert (
            graded.result["grade_inputs"]["target_revisions"]["implementation"]
            == res_decl.head_commit
        )

        # Verify passes verbatim
        verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert verified.verified is True

        # NC: edited result byte fails --verify
        raw = graded.result_path.read_text(encoding="utf-8")
        graded.result_path.write_text(raw + " ", encoding="utf-8")
        with pytest.raises(ParityVerifyError, match="bytes differ"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def _rewrite_stored_manifest(self, store: Path, cid: str, mutate) -> None:
        """Re-store one cell's manifest with `mutate(manifest)` applied, keeping the index consistent."""
        index_path = Path(store) / "evidence" / "demo-record-v1" / "run-cc" / f"{cid}.json"
        body = json.loads(index_path.read_text(encoding="utf-8"))
        body.pop("manifest_sha256")
        # Same as the raw-manifest test above: the grader's default as_of excludes later evidence.
        body["created_at"] = "2026-11-24T10:00:00Z"
        mutate(body)
        blob = (json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        m_sha = ParityStore(store).put_bytes(blob)
        atomic_write_json(index_path, {"manifest_sha256": m_sha, **body})

    def _write_cc_cell(self, tmp_path: Path):
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="run-cc",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_cc = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="run-cc",
            ours_arrays={"scores": _o_cc},
            reference_arrays={"scores": _o_cc},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_cc}, {"scores": _o_cc}),
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        return store, cat, decl_path, cid

    def test_cc1_evidence_without_compared_call_records_is_refused_by_name(
        self, tmp_path: Path
    ) -> None:
        store, cat, decl_path, cid = self._write_cc_cell(tmp_path)
        self._rewrite_stored_manifest(store, cid, lambda body: body.pop("compared_calls"))
        with pytest.raises(
            CellEvidenceError, match="this evidence predates compared-call records; regenerate it"
        ):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_cc2_a_side_with_no_invocation_is_inconclusive_side_not_invoked(
        self, tmp_path: Path
    ) -> None:
        store, cat, decl_path, cid = self._write_cc_cell(tmp_path)
        self._rewrite_stored_manifest(
            store,
            cid,
            lambda body: body.__setitem__(
                "compared_calls", [r for r in body["compared_calls"] if r["side"] == "ours"]
            ),
        )
        g = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        cell = g.result["cells"][0]
        assert cell["verdict"] == "inconclusive"
        assert cell["flags"] == ["side_not_invoked"]

    def test_b1_unknown_run_and_missing_catalog_are_inconclusive(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        _o_b1 = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="run-unknown-not-in-catalog",
            ours_arrays={"scores": _o_b1},
            reference_arrays={"scores": _o_b1},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_b1}, {"scores": _o_b1}),
        )

        g_unknown = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        cell = g_unknown.result["cells"][0]
        assert cell["verdict"] == "inconclusive"
        assert "run-unknown-not-in-catalog" in cell["reason"]
        assert g_unknown.result["evidence_runs"][0]["status"] == "unknown"
        assert g_unknown.result["evidence_runs"][0]["validity_state"] == "unknown"

        missing_cat = tmp_path / "does_not_exist_catalog"
        g_missing = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=missing_cat, track_run=False
        )
        assert g_missing.result["cells"][0]["verdict"] == "inconclusive"

    def test_b3_zero_length_and_all_nan_through_grader_never_pass(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        for rid, arr in (
            ("r-empty", np.array([], dtype=np.float32)),
            ("r-all-nan", np.array([np.nan, np.inf], dtype=np.float32)),
        ):
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat,
            )
            write_cell_evidence(
                store=store,
                record_id="demo-record-v1",
                cell_id=cid,
                run_id=rid,
                ours_arrays={"scores": arr},
                reference_arrays={"scores": arr},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=matching_both_sides({"scores": arr}, {"scores": arr}),
            )
            g = grade_parity_record(
                decl_path,
                parity_store=store,
                catalog_dir=cat,
                evidence_run_ids=[rid],
                track_run=False,
            )
            assert g.result["cells"][0]["verdict"] == "inconclusive"
            assert "degenerate_capture" in g.result["cells"][0]["flags"]
            assert g.result["cells"][0]["nondegeneracy"]["status"] == "degenerate"

    def test_b4_sealed_dump_subset_and_manifest_map_mismatch_fail(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store_dir = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        store = ParityStore(store_dir)

        dump_bytes = encode_npz(
            {
                "logits": np.array([1.0, 2.0], dtype=np.float32),
                "hidden": np.array([3.0, 4.0], dtype=np.float32),
            }
        )
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_path = tmp_path / "multi.npz"
        dump_path.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_path, expected_sha256=dump_sha, store=store, stem="multi")

        base_toml = materialize_test_declaration(
            render_declaration_scaffold("sealed-b4-v1").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        decl_path = repo / "b4.parity.bth.toml"
        decl_path.write_text(base_toml, encoding="utf-8")
        decl = tomllib.loads(base_toml)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)

        # 1. Dump has logits + hidden; port supplies only hidden -> fail + fixture_mismatch
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-subset",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_sub = np.array([3.0, 4.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-b4-v1",
            cell_id=cid,
            run_id="r-subset",
            ours_arrays={"hidden": _o_sub},
            reference_dump_sha256=dump_sha,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"hidden": _o_sub}),
        )
        g_sub = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-subset"],
            track_run=False,
        )
        assert g_sub.result["cells"][0]["verdict"] == "fail"
        assert g_sub.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # 2. Legacy dump_keys rejected in declaration (G01_FORBIDDEN_FIELD)
        bad_dump_keys_toml = base_toml.replace(
            'tolerance_id = "f32-owner"',
            'tolerance_id = "f32-owner"\ndump_keys = { out = "logits" }',
        )
        bad_dk_path = repo / "b4_dk.parity.bth.toml"
        bad_dk_path.write_text(bad_dump_keys_toml, encoding="utf-8")
        with pytest.raises(ParityValidationError, match="G01_FORBIDDEN_FIELD"):
            grade_parity_record(
                bad_dk_path, parity_store=store_dir, catalog_dir=cat, track_run=False
            )

        # 3. Declaration with reference_members: manifest reference_dump_keys mismatch -> fail + fixture_mismatch
        rm_toml = base_toml.replace(
            'tolerance_id = "f32-owner"',
            'tolerance_id = "f32-owner"\nreference_members = { out = "logits" }',
        )
        rm_path = repo / "b4_rm.parity.bth.toml"
        rm_path.write_text(rm_toml, encoding="utf-8")
        rm_decl = tomllib.loads(rm_toml)
        declare_parity_record(rm_path, parity_store=store_dir)
        rm_cid = _cell_id_from_decl(rm_decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(rm_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-map-mismatch",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_map = np.array([3.0, 4.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-b4-v1",
            cell_id=rm_cid,
            run_id="r-map-mismatch",
            ours_arrays={"out": _o_map},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"out": "hidden"},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"out": _o_map}),
        )
        g_map = grade_parity_record(
            rm_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-map-mismatch"],
            track_run=False,
        )
        assert g_map.result["cells"][0]["verdict"] == "fail"
        assert g_map.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # 4. Missing dump member referenced by declaration reference_members -> fail + fixture_mismatch
        miss_toml = base_toml.replace(
            'tolerance_id = "f32-owner"',
            'tolerance_id = "f32-owner"\nreference_members = { out = "nonexistent_member" }',
        )
        miss_path = repo / "b4_miss.parity.bth.toml"
        miss_path.write_text(miss_toml, encoding="utf-8")
        miss_decl = tomllib.loads(miss_toml)
        declare_parity_record(miss_path, parity_store=store_dir)
        miss_cid = _cell_id_from_decl(miss_decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(miss_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-miss-member",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_miss = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-b4-v1",
            cell_id=miss_cid,
            run_id="r-miss-member",
            ours_arrays={"out": _o_miss},
            reference_dump_sha256=dump_sha,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"out": _o_miss}),
        )
        g_miss = grade_parity_record(
            miss_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-miss-member"],
            track_run=False,
        )
        assert g_miss.result["cells"][0]["verdict"] == "fail"
        assert g_miss.result["cells"][0]["flags"] == ["fixture_mismatch"]

    def test_nc_g01_and_g02_refusals(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        bad_g01 = decl_path.read_text(encoding="utf-8").replace('mode = "confirmatory"\n', "")
        decl_path.write_text(bad_g01, encoding="utf-8")
        with pytest.raises(ParityValidationError, match="mode"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)

        bad_g02 = render_test_declaration("demo-record-v1").replace(
            'pairing = "fixture"', 'pairing = "live"'
        )
        decl_path.write_text(bad_g02, encoding="utf-8")
        with pytest.raises(ParityValidationError, match="G02_LIVE_PAIRING_FORBIDDEN"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)

    def test_nc_g04_terminal_without_evidence_nonterminal_and_invariant_fail(
        self, tmp_path: Path
    ) -> None:
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)

        # 1. Terminal run with no cell evidence -> inconclusive (run_failed)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-term-empty",
                exit_code=0,
                status="completed",
            ),
            cat,
        )
        g1 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            cell_runs={cid: ["r-term-empty"]},
            track_run=False,
        )
        assert g1.result["cells"][0]["verdict"] == "inconclusive"
        assert "run_failed" in g1.result["cells"][0]["flags"]

        # 2. Non-terminal run -> not_run
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-running",
                status="running",
            ),
            cat,
        )
        g2 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            cell_runs={cid: ["r-running"]},
            track_run=False,
        )
        assert g2.result["cells"][0]["verdict"] == "not_run"

        # 3. outcome='invariant_fail' -> fail (invariant_fail) even if array values would match
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-inv",
                exit_code=0,
                status="completed",
                outcome="invariant_fail",
            ),
            cat,
        )
        _o_inv = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-inv",
            ours_arrays={"scores": _o_inv},
            reference_arrays={"scores": _o_inv},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_inv}, {"scores": _o_inv}),
        )
        g3 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            evidence_run_ids=["r-inv"],
            track_run=False,
        )
        assert g3.result["cells"][0]["verdict"] == "fail"
        assert "invariant_fail" in g3.result["cells"][0]["flags"]

        # 4. Archived run -> excluded via resolve_validity -> not_run
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-arch",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_arch = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-arch",
            ours_arrays={"scores": _o_arch},
            reference_arrays={"scores": _o_arch},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_arch}, {"scores": _o_arch}),
        )
        compact(cat)
        append_archived_item_record(
            ArchivedItemRecord(
                id="arch-item-1",
                project_slug="demo",
                event="archived",
                run_ids=["r-arch"],
                reason="test archive",
            ),
            cat,
        )
        g4 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            evidence_run_ids=["r-arch"],
            track_run=False,
        )
        assert g4.result["cells"][0]["verdict"] == "not_run"

    def test_nc_g10_kind_shortfall_and_dual_display_after_loosening(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        # First declaration has strict atol = 1e-6
        strict_toml = (
            decl_path.read_text(encoding="utf-8")
            .replace("atol = 1e-4", "atol = 1e-6")
            .replace("rtol = 1e-4", "rtol = 0.0")
        )
        decl_path.write_text(strict_toml, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)

        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r1",
                timestamp=LEDGER_CLOCK + timedelta(hours=1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_632 = np.array([1.001], dtype=np.float32)
        _r_633 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r1",
            ours_arrays={"scores": _o_632},
            reference_arrays={"scores": _r_633},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_632}, {"scores": _r_633}),
        )
        first_grade = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        assert first_grade.result["cells"][0]["verdict"] == "fail"
        assert "kind_shortfall" in first_grade.result["cells"][0]["flags"]

        # Loosen tolerance after first declaration -> passes now, amended, dual_display FAILS
        loose_toml = strict_toml.replace("atol = 1e-6", "atol = 1e-2")
        decl_path.write_text(loose_toml, encoding="utf-8")
        # The loosened file is an amendment after the first result (r1 at +1h): declare it at +2h, then
        # re-run against it at +3h (G03, §3.17.2, §3.17.3). The ledger clock is explicit, not wall-clock order.
        set_ledger_clock(LEDGER_CLOCK + timedelta(hours=2))
        declare_parity_record(decl_path, parity_store=store)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-loose-v2",
                timestamp=LEDGER_CLOCK + timedelta(hours=3),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_656 = np.array([1.001], dtype=np.float32)
        _r_657 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-loose-v2",
            ours_arrays={"scores": _o_656},
            reference_arrays={"scores": _r_657},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_656}, {"scores": _r_657}),
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        second_grade = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        assert second_grade.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
        assert second_grade.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
        dual = second_grade.result["dual_display_result"]
        assert dual is not None
        assert dual["basis"] == "registered"
        assert dual["clauses"][0]["axes"]["result"]["value"] == "FAILS"

    def test_legacy_literature_grade_alias(self) -> None:
        ev = ParityEvidence(
            clause_parity_pct=1.0,
            adversarial_survived=True,
            invariant_pass=True,
            reproduction_rung="R0",
            ambiguity_load="none",
        )
        assert legacy_literature_grade(ev) == compute_grade(ev)

    def test_nc_contested_precedes_inconclusive_in_same_clause(self) -> None:
        decl = tomllib.loads(render_declaration_scaffold("step-order-v1"))
        cells = [
            {
                "cell_id": "0" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "inconclusive",
                "overlays": [],
            },
            {
                "cell_id": "1" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "contested",
                "overlays": [],
            },
        ]
        clauses, _gates, _counts = compute_axes_and_clauses(
            declaration=decl, cells=cells, active_g_codes=RING0_ACTIVE_G_CODES
        )
        assert clauses[0]["axes"]["result"]["value"] == "CONTESTED"

    def test_axis_merging_sums_counts_and_step5_and_tier_and_exploratory(self) -> None:
        decl = tomllib.loads(render_declaration_scaffold("merge-v1"))
        # Two kinds with identical 5 axis values but differing not_run, not_covered, stale_count, d_count
        cells = [
            {
                "cell_id": "0" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "bitwise",
                "verdict": "pass",
                "overlays": ["stale(code)"],
            },
            {
                "cell_id": "1" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "bitwise",
                "verdict": "not_run",
                "overlays": [],
            },
            {
                "cell_id": "2" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "bitwise",
                "verdict": "declared_deviation",
                "overlays": [],
            },
            {
                "cell_id": "3" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "pass",
                "overlays": ["stale(code)"],
            },
            {
                "cell_id": "4" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "pass",
                "overlays": ["stale(code)"],
            },
            {
                "cell_id": "5" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "not_covered",
                "overlays": [],
            },
            {
                "cell_id": "6" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "declared_deviation",
                "overlays": [],
            },
            {
                "cell_id": "7" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "declared_deviation",
                "overlays": [],
            },
        ]
        clauses, _gates, _counts = compute_axes_and_clauses(
            declaration=decl, cells=cells, active_g_codes=RING0_ACTIVE_G_CODES, knobs_uncovered=None
        )
        assert len(clauses) == 1
        cl = clauses[0]
        assert cl["kinds"] == ["bitwise", "within_tolerance"]
        assert cl["axes"]["result"]["value"] == "PASSES EXCEPT DECLARED DEVIATIONS (3)"
        assert cl["axes"]["coverage"]["not_run"] == 1
        assert cl["axes"]["coverage"]["not_covered"] == 1
        assert cl["axes"]["freshness"]["stale_count"] == 3
        assert cl["passing"] == 3 and cl["required"] == 4

        # experimental_data -> VALID EXCEPT DECLARED DEVIATIONS (k)
        decl_exp = tomllib.loads(render_declaration_scaffold("merge-exp-v1"))
        decl_exp["reference"][0] = {
            "id": "exp-1",
            "role": "comparator",
            "kind": "experimental_data",
            "identity": {"accession": "PRJNA1", "assay": "dms"},
            "licence": "CC0",
        }
        cl_exp, _, _ = compute_axes_and_clauses(
            declaration=decl_exp,
            cells=[
                {
                    "cell_id": "a" * 16,
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "declared_kind": "association",
                    "verdict": "pass",
                    "overlays": [],
                },
                {
                    "cell_id": "b" * 16,
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "declared_kind": "association",
                    "verdict": "declared_deviation",
                    "overlays": [],
                },
            ],
        )
        assert cl_exp[0]["axes"]["result"]["value"] == "VALID EXCEPT DECLARED DEVIATIONS (1)"

        # badge_min_tier="production_shape" filters out toy/smoke; "smoke" keeps smoke
        decl["parity"]["badge_min_tier"] = "production_shape"
        cl_prod, _, _ = compute_axes_and_clauses(
            declaration=decl,
            cells=[
                {
                    "cell_id": "a" * 16,
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "declared_kind": "within_tolerance",
                    "verdict": "fail",
                    "overlays": [],
                },
                {
                    "cell_id": "b" * 16,
                    "data_tier": "production_shape",
                    "pairing": "fixture",
                    "declared_kind": "within_tolerance",
                    "verdict": "pass",
                    "overlays": [],
                },
            ],
        )
        assert cl_prod[0]["passing"] == 1 and cl_prod[0]["required"] == 1

        decl["parity"]["badge_min_tier"] = "smoke"
        cl_smoke, _, _ = compute_axes_and_clauses(
            declaration=decl,
            cells=[
                {
                    "cell_id": "a" * 16,
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "declared_kind": "within_tolerance",
                    "verdict": "pass",
                    "overlays": [],
                }
            ],
        )
        assert cl_smoke[0]["passing"] == 1

    def test_sealed_dump_grading_and_spoofing_nc(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store_dir = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        store = ParityStore(store_dir)

        # Ingest real oracle dump [100.0] and fake dump [1.0]
        real_bytes = encode_npz({"scores": np.array([100.0], dtype=np.float32)})
        real_sha = hashlib.sha256(real_bytes).hexdigest()
        real_p = tmp_path / "real.npz"
        real_p.write_bytes(real_bytes)
        ingest_sealed_dump(real_p, expected_sha256=real_sha, store=store, stem="real")

        fake_bytes = encode_npz({"scores": np.array([1.0], dtype=np.float32)})
        fake_sha = hashlib.sha256(fake_bytes).hexdigest()
        fake_p = tmp_path / "fake.npz"
        fake_p.write_bytes(fake_bytes)
        ingest_sealed_dump(fake_p, expected_sha256=fake_sha, store=store, stem="fake")

        decl_toml = materialize_test_declaration(
            render_declaration_scaffold("sealed-demo-v1").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                real_sha,
                1,
            )
        )
        decl_path = repo / "sealed.parity.bth.toml"
        decl_path.write_text(decl_toml, encoding="utf-8")
        decl = tomllib.loads(decl_toml)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)

        # Spoof attempt 1: self-reported reference_arrays=[1.0] matching ours=[1.0] MUST NOT override sealed_dump
        for rid_s in ("r-spoof-bundle", "r-spoof-dump", "r-ok"):
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid_s,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat,
            )
        _o_sb = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-demo-v1",
            cell_id=cid,
            run_id="r-spoof-bundle",
            ours_arrays={"scores": _o_sb},
            reference_arrays={"scores": _o_sb},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_sb}, {"scores": _o_sb}),
        )
        g_spoof1 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-spoof-bundle"],
            track_run=False,
        )
        assert g_spoof1.result["cells"][0]["verdict"] == "fail"
        assert "kind_shortfall" in g_spoof1.result["cells"][0]["flags"]

        # Spoof attempt 2: mismatched reference_dump_sha256=fake_sha MUST fail with fixture_mismatch
        _o_sd = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-demo-v1",
            cell_id=cid,
            run_id="r-spoof-dump",
            ours_arrays={"scores": _o_sd},
            reference_dump_sha256=fake_sha,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_sd}),
        )
        g_spoof2 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-spoof-dump"],
            track_run=False,
        )
        assert g_spoof2.result["cells"][0]["verdict"] == "fail"
        assert g_spoof2.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # Valid sealed_dump grading passes
        _o_ok = np.array([100.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="sealed-demo-v1",
            cell_id=cid,
            run_id="r-ok",
            ours_arrays={"scores": _o_ok},
            reference_dump_sha256=real_sha,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_ok}),
        )
        seed_passing_nc(
            store_dir,
            cat,
            "sealed-demo-v1",
            "score-main",
            ref_arr=np.array([100.0], dtype=np.float32),
        )
        g_ok = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-ok"],
            track_run=False,
        )
        assert g_ok.result["cells"][0]["verdict"] == "pass"

    def test_verify_tamper_resistance_and_cell_runs_and_decl_edit(self, tmp_path: Path) -> None:
        _repo, store, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r1",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r2-added",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_852 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r1",
            ours_arrays={"scores": _o_852},
            reference_arrays={"scores": _o_852},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_852}, {"scores": _o_852}),
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        graded = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            cell_runs={cid: ["r1"]},
            as_of="2026-11-24T12:00:00Z",
        )
        # cell_runs persisted -> --verify without passing cell_runs succeeds
        assert graded.result["grade_inputs"]["cell_runs"] == {cid: ["r1"]}
        assert (
            grade_parity_record(
                decl_path, parity_store=store, catalog_dir=cat, verify=True
            ).verified
            is True
        )
        # track_run=True wrote a Run into catalog
        assert graded.grade_run_id is not None
        assert any(r.id == graded.grade_run_id for r in read_runs(cat))

        # Weakening a stored gate stage fails --verify. Replay reads the stored stages, so that a
        # result verifies on a machine without the folder it was graded beside; what a weakened
        # stage changes is that the headline must name it.
        obj = json.loads(graded.result_path.read_text(encoding="utf-8"))
        obj["grade_inputs"]["gate_stages"]["G01"] = "shadow"
        obj["gates"][0]["stage"] = "shadow"
        graded.result_path.write_text(
            json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        with pytest.raises(ParityVerifyError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

        # Restore valid result, then add a new run to store -> fresh discovery detects divergence
        grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        _o_r2 = np.array([99.0], dtype=np.float32)
        _r_r2 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r2-added",
            ours_arrays={"scores": _o_r2},
            reference_arrays={"scores": _r_r2},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_r2}, {"scores": _r_r2}),
        )
        with pytest.raises(ParityVerifyError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

        # Edited declaration fails --verify
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1e-2"),
            encoding="utf-8",
        )
        with pytest.raises(ParityVerifyError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_g04_g10_edge_cases_bitwise_non_invariant_tol_selection_and_cool_validity(
        self, tmp_path: Path
    ) -> None:
        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)

        # 1. Non-invariant fail run (status="completed", outcome="fail") with good arrays -> PASSES
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-fail-ok",
                exit_code=1,
                status="completed",
                outcome="fail",
            ),
            cat,
        )
        _o_910 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-fail-ok",
            ours_arrays={"scores": _o_910},
            reference_arrays={"scores": _o_910},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_910}, {"scores": _o_910}),
        )
        seed_passing_nc(store_dir, cat, "demo-record-v1", "score-main")
        g_ok = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-fail-ok"],
            track_run=False,
        )
        assert g_ok.result["cells"][0]["verdict"] == "pass"

        # 2. explicit cell_runs with invariant_fail (no manifest) -> fail (invariant_fail)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-exp-inv",
                exit_code=1,
                status="failed",
                outcome="invariant_fail",
            ),
            cat,
        )
        g_inv = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            cell_runs={cid: ["r-exp-inv"]},
            evidence_run_ids=[],
            track_run=False,
        )
        assert g_inv.result["cells"][0]["verdict"] == "fail"
        assert g_inv.result["cells"][0]["flags"] == ["invariant_fail"]

        # 3. Cool-tier archived run (NO bathos.db!) -> resolve_validity still hides it -> not_run
        cool_cat = tmp_path / "cool_only_cat"
        cool_cat.mkdir()
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-cool-arch",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cool_cat,
        )
        write_archived_item_fragment(
            ArchivedItemRecord(
                id="arch-cool",
                project_slug="demo",
                event="archived",
                run_ids=["r-cool-arch"],
                reason="cool archive",
            ),
            cool_cat,
        )
        _o_942 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-cool-arch",
            ours_arrays={"scores": _o_942},
            reference_arrays={"scores": _o_942},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_942}, {"scores": _o_942}),
        )
        assert not (cool_cat / "bathos.db").exists()
        g_cool = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cool_cat,
            evidence_run_ids=["r-cool-arch"],
            track_run=False,
        )
        assert g_cool.result["cells"][0]["verdict"] == "not_run"

        # 4. Non-finite / shape mismatch -> max_abs_diff is None (not 0.0)
        for rid_e in ("r-shape", "r-f64", "r-missing-ours", "r-bw-zero"):
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid_e,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat,
            )
        _o_961 = np.array([1.0, 2.0], dtype=np.float32)
        _r_962 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-shape",
            ours_arrays={"scores": _o_961},
            reference_arrays={"scores": _r_962},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_961}, {"scores": _r_962}),
        )
        g_shape = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-shape"],
            track_run=False,
        )
        assert g_shape.result["cells"][0]["verdict"] == "fail"
        assert g_shape.result["cells"][0]["metric_values"]["max_abs_diff"] is None

        # 5. Mismatched tolerance dtype -> fails with basis_insufficient (no tolerances[0] fallback)
        _o_975 = np.array([1.0], dtype=np.float64)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-f64",
            ours_arrays={"scores": _o_975},
            reference_arrays={"scores": _o_975},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_975}, {"scores": _o_975}),
        )
        g_tol = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-f64"],
            track_run=False,
        )
        assert g_tol.result["cells"][0]["verdict"] == "fail"
        assert g_tol.result["cells"][0]["flags"] == ["basis_insufficient"]

        # 6. Extra key in ref_arrays missing from ours_arrays -> fixture_mismatch
        _o_mo = {"scores": np.array([1.0], dtype=np.float32)}
        _r_mo = {
            "scores": np.array([1.0], dtype=np.float32),
            "extra": np.array([2.0], dtype=np.float32),
        }
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-missing-ours",
            ours_arrays=_o_mo,
            reference_arrays=_r_mo,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(_o_mo, _r_mo),
        )
        g_miss = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-missing-ours"],
            track_run=False,
        )
        assert g_miss.result["cells"][0]["verdict"] == "fail"
        assert g_miss.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # 7. Bitwise +0.0 vs -0.0 graded through grade_parity_record() -> fail (kind_shortfall)
        bw_toml = decl_path.read_text(encoding="utf-8").replace(
            'parity_kind = "within_tolerance"', 'parity_kind = "bitwise"'
        )
        bw_path = tmp_path / "repo" / "bw.parity.bth.toml"
        bw_path.write_text(bw_toml, encoding="utf-8")
        bw_decl = tomllib.loads(bw_toml)
        bw_cid = _cell_id_from_decl(bw_decl)
        # The bitwise variant is a new version: declare it, and cut a run that cites it (G03).
        declare_parity_record(bw_path, parity_store=store_dir)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(bw_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-bw-zero-v2",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_1014 = np.array([0.0], dtype=np.float32)
        _r_1015 = np.array([-0.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=bw_cid,
            run_id="r-bw-zero-v2",
            ours_arrays={"scores": _o_1014},
            reference_arrays={"scores": _r_1015},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_1014}, {"scores": _r_1015}),
        )
        g_bw = grade_parity_record(
            bw_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-bw-zero-v2"],
            track_run=False,
        )
        assert g_bw.result["cells"][0]["verdict"] == "fail"
        assert g_bw.result["cells"][0]["flags"] == ["kind_shortfall"]

    def test_prior_runs_prior_records_on_pair_overlay_hooks_and_cli_grade(
        self, tmp_path: Path
    ) -> None:
        repo, store_dir, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        # Declare a second distinct record sharing (implementation.repo, comparator identity)
        other_path = repo / "other.parity.bth.toml"
        other_path.write_text(
            decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "other-record-v1"),
            encoding="utf-8",
        )
        declare_parity_record(other_path, parity_store=store_dir)

        # Non-empty prior_runs on first declaration -> retrospective + results_seen=True + prior_records_on_pair=1
        p_toml = decl_path.read_text(encoding="utf-8").replace(
            "prior_runs = []", 'prior_runs = ["run_prev"]'
        )
        decl_path.write_text(p_toml, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store_dir)

        import bathos.parity.grader as grader_mod

        orig_hooks = list(grader_mod._REGISTERED_OVERLAY_HOOKS)
        try:
            register_overlay_hook(lambda _cell, _decl: ["stale(code)"])
            g = grade_parity_record(
                decl_path,
                parity_store=store_dir,
                catalog_dir=cat,
                as_of="2026-11-24T12:00:00Z",
                track_run=False,
            )
            assert g.result["results_seen"] is True
            assert g.result["prior_records_on_pair"] == 1
            assert g.result["clauses"][0]["axes"]["registration"]["value"] == "retrospective"
            assert "stale(code)" in g.result["cells"][0]["overlays"]
            schema = load_schema("parity_result.v1.json")
            jsonschema.validate(instance=g.result, schema=schema)
        finally:
            grader_mod._REGISTERED_OVERLAY_HOOKS[:] = orig_hooks

        # Subprocess CLI `bth parity grade` drops PROVISIONAL once all 26 checks are active
        proc = _run_bth_cli(
            "parity",
            "grade",
            str(decl_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat),
            "--no-track",
            "--as-of",
            "2026-11-24T12:00:00Z",
            cwd=repo,
        )
        assert proc.returncode == 0
        assert "PROVISIONAL" not in proc.stdout
        assert "NO RESULT" in proc.stdout
        assert "WITHIN-TOLERANCE" in proc.stdout
        assert "WITHIN_TOLERANCE" not in proc.stdout

        proc_verify = _run_bth_cli(
            "parity",
            "grade",
            str(decl_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat),
            "--verify",
            cwd=repo,
        )
        assert proc_verify.returncode == 0 and "VERIFIED:" in proc_verify.stdout

        proc_err = _run_bth_cli("parity", "grade", str(tmp_path / "missing.toml"), cwd=repo)
        assert proc_err.returncode == 1

    def test_s7_raw_zipfile_cell_evidence_and_digest_tamper(self, tmp_path: Path) -> None:
        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        store = ParityStore(store_dir)

        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-raw",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )

        def _make_raw_npz(arr: np.ndarray) -> tuple[str, dict]:
            npy_buf = io.BytesIO()
            np.save(npy_buf, arr, allow_pickle=False)
            npy_bytes = npy_buf.getvalue()
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("scores.npy", npy_bytes)
            bundle_sha = store.put_bytes(zip_buf.getvalue())
            le = (
                arr.astype(arr.dtype.newbyteorder("<"), copy=False)
                if arr.dtype.byteorder == ">"
                else arr
            )
            le_c = np.ascontiguousarray(le)
            desc = {
                "scores": {
                    "member_name": "scores.npy",
                    "dtype": le_c.dtype.str,
                    "shape": list(le_c.shape),
                    "canonical_digest": canonical_array_digest(
                        le_c.dtype.str, le_c.shape, le_c.tobytes("C")
                    ),
                }
            }
            return bundle_sha, desc

        ours_arr = np.array([1.0, 2.0], dtype=np.float32)
        ref_arr = np.array([1.0, 2.0], dtype=np.float32)
        ours_sha, ours_desc = _make_raw_npz(ours_arr)
        ref_sha, ref_desc = _make_raw_npz(ref_arr)

        manifest = {
            "schema_version": "cell_evidence.v1",
            "record_id": "demo-record-v1",
            "cell_id": cid,
            "run_id": "r-raw",
            "input_sha256": {"ours": ["a" * 64], "reference": ["a" * 64]},
            "ours_bundle_sha256": ours_sha,
            "ours_arrays": ours_desc,
            "reference_bundle_sha256": ref_sha,
            "reference_arrays": ref_desc,
            "adapter": {"name": "raw.zipfile", "version": "1.0.0"},
            "compared_calls": matching_both_sides({"scores": ours_arr}, {"scores": ref_arr}),
            "created_at": "2026-11-24T10:00:00Z",
        }
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        m_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        m_sha = store.put_bytes(m_bytes)
        atomic_write_json(
            store.root / "evidence" / "demo-record-v1" / "r-raw" / f"{cid}.json",
            {"manifest_sha256": m_sha, **manifest},
        )

        g = grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)
        assert g.result["cells"][0]["verdict"] == "pass"

        # Tamper canonical_digest in manifest blob -> digest_mismatch
        bad_m = dict(manifest)
        bad_m["ours_arrays"] = {"scores": {**ours_desc["scores"], "canonical_digest": "0" * 64}}
        bad_bytes = (json.dumps(bad_m, sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        bad_sha = store.put_bytes(bad_bytes)
        atomic_write_json(
            store.root / "evidence" / "demo-record-v1" / "r-raw" / f"{cid}.json",
            {"manifest_sha256": bad_sha, **bad_m},
        )
        g_bad = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
        )
        assert g_bad.result["cells"][0]["verdict"] == "fail"
        assert g_bad.result["cells"][0]["flags"] == ["digest_mismatch"]

    @pytest.mark.parametrize(
        "verdicts,expected_result",
        [
            (["fail", "contested"], "FAILS"),
            (["contested", "inconclusive"], "CONTESTED"),
            (["inconclusive", "declared_deviation"], "INCONCLUSIVE"),
            (["pass", "declared_deviation"], "PASSES EXCEPT DECLARED DEVIATIONS (1)"),
            (["not_run", "pass"], "PASSES"),
        ],
    )
    def test_s7_multicell_axis_table_step_precedence(
        self, verdicts: list[str], expected_result: str
    ) -> None:
        decl = tomllib.loads(render_declaration_scaffold("axis-table-v1"))
        cells = [
            {
                "cell_id": f"{idx:016x}",
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": v,
                "overlays": [],
            }
            for idx, v in enumerate(verdicts)
        ]
        clauses, _gates, _counts = compute_axes_and_clauses(
            declaration=decl, cells=cells, active_g_codes=RING0_ACTIVE_G_CODES
        )
        assert clauses[0]["axes"]["result"]["value"] == expected_result

    def test_s7_tightening_and_smoke_two_band_and_dtype_mismatch(self, tmp_path: Path) -> None:
        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        # 1. Tightening: first declaration loose (passes), then tightened (fails + dual display PASSES)
        loose_toml = decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1e-2")
        decl_path.write_text(loose_toml, encoding="utf-8")
        declare_parity_record(
            decl_path, parity_store=store_dir
        )  # loose, at the ledger clock (LEDGER_CLOCK)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-tight",
                timestamp=LEDGER_CLOCK + timedelta(hours=1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_tight = np.array([1.001], dtype=np.float32)
        _r_tight = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-tight",
            ours_arrays={"scores": _o_tight},
            reference_arrays={"scores": _r_tight},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_tight}, {"scores": _r_tight}),
        )
        tight_toml = loose_toml.replace("atol = 1e-2", "atol = 1e-6").replace(
            "rtol = 1e-4", "rtol = 0.0"
        )
        decl_path.write_text(tight_toml, encoding="utf-8")
        # The tightened file is an amendment: it must be declared (a ledger version), and only a run
        # started after that version cites it (G03, §3.17.2). Re-run the same arrays against it. The tight
        # version is declared at +2h, after r-tight (+1h), and r-tight-v3 starts at +3h.
        set_ledger_clock(LEDGER_CLOCK + timedelta(hours=2))
        declare_parity_record(decl_path, parity_store=store_dir)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-tight-v3",
                timestamp=LEDGER_CLOCK + timedelta(hours=3),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-tight-v3",
            ours_arrays={"scores": _o_tight},
            reference_arrays={"scores": _r_tight},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_tight}, {"scores": _r_tight}),
        )
        seed_passing_nc(store_dir, cat, "demo-record-v1", "score-main")
        g_tight = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
        )
        assert g_tight.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"
        # WP55 §3.17.4 / NC6: tightening after results is never penalized; registration remains prospective.
        assert g_tight.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
        assert (
            g_tight.result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"]
            == "PASSES"
        )

        # 2. S3 dtype mismatch: ours=float64, ref=float32 (tol selected from ref dtype!) -> fail + kind_shortfall
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-dtype-mm",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_mm = np.array([1.0], dtype=np.float64)
        _r_mm = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-dtype-mm",
            ours_arrays={"scores": _o_mm},
            reference_arrays={"scores": _r_mm},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_mm}, {"scores": _r_mm}),
        )
        g_mm = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-dtype-mm"],
            track_run=False,
        )
        assert g_mm.result["cells"][0]["verdict"] == "fail"
        assert g_mm.result["cells"][0]["flags"] == ["kind_shortfall"]
        assert (
            g_mm.result["cells"][0]["metric_values"]["arrays"]["scores"]["dtype_mismatch"] is True
        )

        # 3. Two-band: smoke + toy cells with badge_min_tier="smoke" vs "toy"
        smoke_decl = tomllib.loads(render_declaration_scaffold("smoke-two-band-v1"))
        smoke_decl["parity"]["badge_min_tier"] = "smoke"
        cl_smoke, _, cnt_smoke = compute_axes_and_clauses(
            declaration=smoke_decl,
            cells=[
                {
                    "cell_id": "a" * 16,
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "declared_kind": "within_tolerance",
                    "verdict": "pass",
                    "overlays": [],
                },
                {
                    "cell_id": "b" * 16,
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "declared_kind": "within_tolerance",
                    "verdict": "fail",
                    "overlays": [],
                },
            ],
        )
        assert cl_smoke[0]["passing"] == 1 and cl_smoke[0]["required"] == 2
        assert cnt_smoke["required"] == 2

    def test_s7_s2_pooling_all_runs_and_per_input_fail_then_pass(self, tmp_path: Path) -> None:
        repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        store = ParityStore(store_dir)

        t0 = _after_declare(datetime(2026, 11, 24, 10, 0, 0, tzinfo=UTC))
        # Run 1 fails, Run 2 passes later in catalog timestamp (even if created_at in manifest is earlier!)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-pool-1",
                timestamp=t0,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-pool-2",
                timestamp=t0 + timedelta(minutes=5),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_p1 = np.array([1.5], dtype=np.float32)
        _r_p1 = np.array([1.0], dtype=np.float32)
        _s1, _ = write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-pool-1",
            ours_arrays={"scores": _o_p1},
            reference_arrays={"scores": _r_p1},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_p1}, {"scores": _r_p1}),
        )
        _o_p2 = np.array([1.0], dtype=np.float32)
        _s2, _ = write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-pool-2",
            ours_arrays={"scores": _o_p2},
            reference_arrays={"scores": _o_p2},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_p2}, {"scores": _o_p2}),
        )

        # Backdate r-pool-2's manifest created_at before r-pool-1 to prove catalog timestamp controls sort order
        idx2_path = store.root / "evidence" / "demo-record-v1" / "r-pool-2" / f"{cid}.json"
        idx2 = json.loads(idx2_path.read_text(encoding="utf-8"))
        m2_body = {k: v for k, v in idx2.items() if k != "manifest_sha256"}
        m2_body["created_at"] = "2020-01-01T00:00:00Z"
        m2_sha = store.put_bytes(
            (json.dumps(m2_body, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        )
        atomic_write_json(idx2_path, {"manifest_sha256": m2_sha, **m2_body})

        g_all = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
        )
        c_all = g_all.result["cells"][0]
        assert c_all["verdict"] == "fail"
        assert "pooled_run_failure" in c_all["flags"]
        assert "kind_shortfall" in c_all["flags"]
        assert [rv["run_id"] for rv in c_all["run_verdicts"]] == ["r-pool-1", "r-pool-2"]
        assert c_all["cell_evidence_sha256"] == m2_sha
        assert len(c_all["cell_evidence_sha256s"]) == 2
        assert c_all["metric_values"]["max_abs_diff"] == pytest.approx(0.5)

        # per_input pooling across two inputs where one input had a fail-then-pass
        from bathos.parity.corpus import store_corpus_list

        csha = store_corpus_list(store, ["a" * 64, "c" * 64])
        pi_toml = (
            decl_path.read_text(encoding="utf-8")
            .replace(
                'pooling_rule = "all_runs"', f'pooling_rule = "per_input"\ncorpus_sha256 = "{csha}"'
            )
            .replace("[[use]]\n", "[[use]]\nmin_n = 1\n", 1)
            .replace("demo-record-v1", "demo-per-input-v1")
        )
        pi_path = repo / "pi.parity.bth.toml"
        pi_path.write_text(pi_toml, encoding="utf-8")
        pi_decl = tomllib.loads(pi_toml)
        declare_parity_record(pi_path, parity_store=store_dir)
        pi_cid = _cell_id_from_decl(pi_decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(pi_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-pool-3",
                timestamp=t0 + timedelta(minutes=10),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        # The per-input variant has its own run rows: a run cites the version it was launched with (G03).
        for pi_run_id in ("r-pi-1", "r-pi-2"):
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    declaration_blob_sha256=_sha_file(pi_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=pi_run_id,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat,
            )
        _o_pi1 = np.array([1.5], dtype=np.float32)
        _r_pi1 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-per-input-v1",
            cell_id=pi_cid,
            run_id="r-pi-1",
            ours_arrays={"scores": _o_pi1},
            reference_arrays={"scores": _r_pi1},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_pi1}, {"scores": _r_pi1}),
        )
        _o_pi2 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-per-input-v1",
            cell_id=pi_cid,
            run_id="r-pi-2",
            ours_arrays={"scores": _o_pi2},
            reference_arrays={"scores": _o_pi2},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_pi2}, {"scores": _o_pi2}),
        )
        _o_pi3 = np.array([2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-per-input-v1",
            cell_id=pi_cid,
            run_id="r-pool-3",
            ours_arrays={"scores": _o_pi3},
            reference_arrays={"scores": _o_pi3},
            input_sha256={"ours": ["c" * 64], "reference": ["c" * 64]},
            compared_calls=matching_both_sides({"scores": _o_pi3}, {"scores": _o_pi3}),
        )
        g_pi = grade_parity_record(
            pi_path, parity_store=store_dir, catalog_dir=cat, track_run=False
        )
        c_pi = g_pi.result["cells"][0]
        assert c_pi["verdict"] == "fail"
        assert "pooled_run_failure" in c_pi["flags"]
        assert len(c_pi["run_verdicts"]) == 3

    def test_n2_nan_tolerance_cli_exits_cleanly(self, tmp_path: Path) -> None:
        repo, store_dir, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        nan_toml = decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = nan")
        nan_path = repo / "nan.parity.bth.toml"
        nan_path.write_text(nan_toml, encoding="utf-8")
        proc_nan = _run_bth_cli(
            "parity",
            "grade",
            str(nan_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat),
            "--no-track",
            cwd=repo,
        )
        assert proc_nan.returncode == 1

    def test_s4_undeclared_record_raises_and_store_identity_recorded(self, tmp_path: Path) -> None:
        repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        undec_path = repo / "undeclared.parity.bth.toml"
        undec_path.write_text(
            decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "undeclared-v1"),
            encoding="utf-8",
        )
        with pytest.raises(ParityDeclareError, match="no declared baseline"):
            grade_parity_record(
                undec_path, parity_store=store_dir, catalog_dir=cat, track_run=False
            )

        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-s4",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_s4 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-s4",
            ours_arrays={"scores": _o_s4},
            reference_arrays={"scores": _o_s4},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_s4}, {"scores": _o_s4}),
        )
        g = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-s4"],
            as_of="2026-11-24T12:00:00Z",
            track_run=True,
        )
        assert g.result["parity_store"] == {
            "path": str(Path(store_dir).resolve()),
            "layer": "cli_arg",
        }
        assert g.result["grade_inputs"]["parity_store"] == g.result["parity_store"]

        grade_run = next(r for r in read_runs(cat) if r.id == g.grade_run_id)
        assert "parity_store_layer:cli_arg" in grade_run.tags
        run_meta = json.loads(grade_run.metadata)
        assert run_meta["parity_store"] == g.result["parity_store"]
        assert run_meta["record_id"] == "demo-record-v1"

    def test_s6_evidence_run_filter_overlay_hooks_and_no_head_fallback(
        self, tmp_path: Path
    ) -> None:
        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-s6",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_s6 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-s6",
            ours_arrays={"scores": _o_s6},
            reference_arrays={"scores": _o_s6},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_s6}, {"scores": _o_s6}),
        )

        def _custom_hook(_cell: dict, _decl: dict) -> list[str]:
            return ["stale(code)"]

        g = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-s6"],
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
            overlay_hooks=(_custom_hook,),
        )
        assert g.result["grade_inputs"]["evidence_run_ids_filter"] == ["r-s6"]
        assert len(g.result["grade_inputs"]["overlay_hooks"]) == 1

        # --verify with matching args succeeds, mismatched evidence_run_ids or hooks fails ParityVerifyError
        assert (
            grade_parity_record(
                decl_path,
                parity_store=store_dir,
                catalog_dir=cat,
                evidence_run_ids=["r-s6"],
                verify=True,
                overlay_hooks=(_custom_hook,),
            ).verified
            is True
        )
        with pytest.raises(ParityVerifyError):
            grade_parity_record(
                decl_path, parity_store=store_dir, catalog_dir=cat, verify=True, overlay_hooks=()
            )

        # missing head_commit in store raises ParityDeclareError (no git rev-parse fallback)
        store = ParityStore(store_dir)
        first_json = store.root / "declarations" / "demo-record-v1" / "first.json"
        first_obj = json.loads(first_json.read_text(encoding="utf-8"))
        sha = first_obj["declaration_sha256"]
        first_obj["head_commit"] = ""
        first_json.write_text(json.dumps(first_obj), encoding="utf-8")
        ver_json = store.root / "declarations" / "demo-record-v1" / f"{sha}.json"
        ver_obj = json.loads(ver_json.read_text(encoding="utf-8"))
        ver_obj["head_commit"] = ""
        ver_json.write_text(json.dumps(ver_obj), encoding="utf-8")
        with pytest.raises(ParityDeclareError, match="missing declared head_commit"):
            grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)

    def test_s5_corrupt_cool_archived_items_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store_dir, _cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        cool_cat = tmp_path / "corrupt_cool_cat"
        cool_cat.mkdir()
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-s5",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cool_cat,
        )
        _o_s5 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-s5",
            ours_arrays={"scores": _o_s5},
            reference_arrays={"scores": _o_s5},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_s5}, {"scores": _o_s5}),
        )
        arch_dir = cool_cat / "archived_items"
        arch_dir.mkdir(parents=True)

        def _boom(_cat: Path | str) -> list:
            raise RuntimeError("corrupt archived_items ledger")

        monkeypatch.setattr("bathos.parity.grader.read_archived_item_fragments", _boom)
        with pytest.raises(RuntimeError, match="corrupt archived_items ledger"):
            grade_parity_record(
                decl_path,
                parity_store=store_dir,
                catalog_dir=cool_cat,
                evidence_run_ids=["r-s5"],
                track_run=False,
            )

    def test_exact_run_lookup_skips_mixed_timestamp_cool_fragments_and_rejects_prefixes(
        self, tmp_path: Path
    ) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)

        full_rid = "run-exact-1234567890"
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id=full_rid,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        compact(cat)

        # Drop an unrelated legacy fragment whose `timestamp` column is string instead of timestamp[us, tz=UTC]
        legacy_dir = cat / "runs" / "legacy-other"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.table({"id": ["old-run"], "timestamp": ["2025-01-01T00:00:00Z"]}),
            legacy_dir / "run_old.parquet",
        )

        # Prefix of an existing run_id must NOT match (treated as unknown -> inconclusive)
        _o_ex = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="run-exact",
            ours_arrays={"scores": _o_ex},
            reference_arrays={"scores": _o_ex},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_ex}, {"scores": _o_ex}),
        )
        g_prefix = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["run-exact"],
            track_run=False,
        )
        assert g_prefix.result["cells"][0]["verdict"] == "inconclusive"

        # Exact run_id resolves cleanly from warm/index catalog despite incompatible cool fragment
        _o_full = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id=full_rid,
            ours_arrays={"scores": _o_full},
            reference_arrays={"scores": _o_full},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_full}, {"scores": _o_full}),
        )
        seed_passing_nc(store_dir, cat, "demo-record-v1", "score-main")
        g_ok = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=[full_rid],
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert g_ok.result["cells"][0]["verdict"] == "pass"
        assert (
            grade_parity_record(
                decl_path,
                parity_store=store_dir,
                catalog_dir=cat,
                evidence_run_ids=[full_rid],
                verify=True,
            ).verified
            is True
        )

    def test_item3_run_project_ownership_failed_status_unknown_flag_and_explicit_cell_runs(
        self, tmp_path: Path
    ) -> None:
        _repo, store_dir, cat, decl_path, decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id_from_decl(decl)
        store = ParityStore(store_dir)

        # Subcase A: run from another project_slug with passing arrays -> not_run + wrong_project_run
        write_run(
            Run(
                project_slug="other-project",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-other-proj",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_op = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-other-proj",
            ours_arrays={"scores": _o_op},
            reference_arrays={"scores": _o_op},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_op}, {"scores": _o_op}),
        )
        g_a = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-other-proj"],
            track_run=False,
        )
        assert g_a.result["cells"][0]["verdict"] == "not_run"
        assert "wrong_project_run" in g_a.result["cells"][0]["flags"]

        # Subcase B: status="failed" with matching arrays -> inconclusive + run_failed (never pass)
        # whereas status="completed", outcome="fail" still passes per G04
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-status-failed",
                exit_code=1,
                status="failed",
                outcome="fail",
            ),
            cat,
        )
        _o_sf = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-status-failed",
            ours_arrays={"scores": _o_sf},
            reference_arrays={"scores": _o_sf},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_sf}, {"scores": _o_sf}),
        )
        g_b1 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-status-failed"],
            track_run=False,
        )
        assert g_b1.result["cells"][0]["verdict"] == "inconclusive"
        assert "run_failed" in g_b1.result["cells"][0]["flags"]

        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-completed-outcome-fail",
                exit_code=1,
                status="completed",
                outcome="fail",
            ),
            cat,
        )
        _o_b2 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-completed-outcome-fail",
            ours_arrays={"scores": _o_b2},
            reference_arrays={"scores": _o_b2},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_b2}, {"scores": _o_b2}),
        )
        seed_passing_nc(store_dir, cat, "demo-record-v1", "score-main")
        g_b2 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-completed-outcome-fail"],
            track_run=False,
        )
        assert g_b2.result["cells"][0]["verdict"] == "pass"

        # Subcase C: unknown manifest run beside a passing known run -> inconclusive + unknown_evidence_run
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-known-pass",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_kp = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-known-pass",
            ours_arrays={"scores": _o_kp},
            reference_arrays={"scores": _o_kp},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_kp}, {"scores": _o_kp}),
        )
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cid,
            run_id="r-unknown-beside",
            ours_arrays={"scores": _o_kp},
            reference_arrays={"scores": _o_kp},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_kp}, {"scores": _o_kp}),
        )
        seed_passing_nc(store, cat, "demo-record-v1", "score-main")
        g_c = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=["r-known-pass", "r-unknown-beside"],
            track_run=False,
        )
        assert g_c.result["cells"][0]["verdict"] == "inconclusive"
        assert "unknown_evidence_run" in g_c.result["cells"][0]["flags"]

        # Subcase D: explicit cell_runs={cid: ["unknown-explicit-run"]} not in catalog -> flags unknown_evidence_run
        g_d = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat,
            evidence_run_ids=[],
            cell_runs={cid: ["unknown-explicit-run"]},
            track_run=False,
        )
        assert "unknown_evidence_run" in g_d.result["cells"][0]["flags"]

    def test_item4_reject_foreign_record_or_unplanned_cell_manifest(self, tmp_path: Path) -> None:
        _repo, store_dir, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        store = ParityStore(store_dir)

        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-unplanned",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_up = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id="deadbeefcafebabe",
            run_id="r-unplanned",
            ours_arrays={"scores": _o_up},
            reference_arrays={"scores": _o_up},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_up}, {"scores": _o_up}),
        )
        with pytest.raises(CellEvidenceError, match="cell_id"):
            grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)

    def test_item6_prior_records_read_error_fails_loudly_and_no_version_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import bathos
        from bathos.parity.grader import _package_version

        _repo, store_dir, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        store = ParityStore(store_dir)

        corrupt_dir = store.root / "declarations" / "other-rec"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "first.json").write_text("{corrupt json", encoding="utf-8")

        with pytest.raises(ParityDeclareError):
            grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)

        assert _package_version() == str(bathos.__version__)
        monkeypatch.delattr(bathos, "__version__")
        with pytest.raises(AttributeError):
            _package_version()

    def test_item_a_strict_project_slug_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BTH_PROJECT_SLUG", raising=False)
        repo = tmp_path / "no_cfg_repo"
        repo.mkdir()
        _init_git_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        decl_path = repo / "demo.parity.bth.toml"
        decl_path.write_text(
            render_test_declaration("item-a-v1", impl_name="aminx"), encoding="utf-8"
        )
        declare_parity_record(decl_path, parity_store=store)

        # Missing .bth.toml and unset BTH_PROJECT_SLUG MUST raise (never fall back to implementation.name)
        with pytest.raises(ParityDeclareError, match="Cannot resolve project slug"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

        # Empty [project].slug MUST raise
        (repo / ".bth.toml").write_text('[project]\nslug = ""\n', encoding="utf-8")
        with pytest.raises(ParityDeclareError, match=r"missing non-empty \[project\]\.slug"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

        # Malformed .bth.toml MUST raise (never swallowed)
        (repo / ".bth.toml").write_text("[project\nbroken\n", encoding="utf-8")
        with pytest.raises(ParityDeclareError, match="Failed to read project config"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_item_b_prior_declaration_blob_failures(self, tmp_path: Path) -> None:
        _repo, store_dir, cat, decl_path, _decl = self._setup_workspace(tmp_path)
        declare_parity_record(decl_path, parity_store=store_dir)
        store = ParityStore(store_dir)

        # Missing referenced blob SHA -> raises ParityDeclareError
        other_dir = store.root / "declarations" / "prior-missing-blob"
        other_dir.mkdir(parents=True, exist_ok=True)
        (other_dir / "first.json").write_text(
            json.dumps({"declaration_sha256": "a" * 64}),
            encoding="utf-8",
        )
        with pytest.raises(ParityDeclareError, match="Failed to load prior declaration blob"):
            grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)

        # Invalid TOML bytes in referenced prior blob -> raises ParityDeclareError
        bad_toml_sha = store.put_bytes(b"[not valid toml\n")
        (other_dir / "first.json").write_text(
            json.dumps({"declaration_sha256": bad_toml_sha}),
            encoding="utf-8",
        )
        with pytest.raises(ParityDeclareError, match="Failed to load prior declaration blob"):
            grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False)

    def test_item_e_failed_and_nonterminal_supersession_rules(self, tmp_path: Path) -> None:
        from bathos.supersession import add_supersession_edge

        decl_for_cat: dict[
            Path, Path
        ] = {}  # the declaration file whose runs _add_run writes, per catalog

        def _make_env(name: str):
            sub = tmp_path / name
            sub.mkdir()
            repo, store_dir, cat_dir, decl_path, base_decl = self._setup_workspace(sub)
            decl_for_cat[cat_dir] = decl_path
            base_cell = base_decl["cell_plan"][0]
            # Two cells so we can also test cross-cell supersession rejection
            two_toml = decl_path.read_text(encoding="utf-8") + (
                "\n[[cell_plan]]\n"
                f'use_id = "{base_cell["use_id"]}"\n'
                f'component_id = "{base_cell["component_id"]}"\n'
                "knob_setting = { k = 2 }\n"
                'axis_value = { target = "1ubq", arm = "alt" }\n'
                'data_tier = "toy"\n'
                'pairing = "fixture"\n'
                'pooling_rule = "all_runs"\n'
                f'tolerance_id = "{base_cell["tolerance_id"]}"\n'
            )
            decl_path.write_text(two_toml, encoding="utf-8")
            decl = tomllib.loads(two_toml)
            declare_parity_record(decl_path, parity_store=store_dir)
            cid0 = _cell_id_from_decl(decl, 0)
            cid1 = _cell_id_from_decl(decl, 1)
            store = ParityStore(store_dir)
            # Populate cell 1 with a passing run in every fixture
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    id=f"r-c1-{name}",
                    timestamp=_after_declare(datetime(2026, 11, 25, 10, 30, tzinfo=UTC)),
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat_dir,
            )
            _o_me = np.array([1.0], dtype=np.float32)
            write_cell_evidence(
                store=store,
                record_id="demo-record-v1",
                cell_id=cid1,
                run_id=f"r-c1-{name}",
                ours_arrays={"scores": _o_me},
                reference_arrays={"scores": _o_me},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=matching_both_sides({"scores": _o_me}, {"scores": _o_me}),
            )
            seed_passing_nc(store_dir, cat_dir, "demo-record-v1", "score-main")
            return repo, store_dir, cat_dir, decl_path, cid0, cid1

        def _add_run(
            cat_dir: Path,
            run_id: str,
            hour: int,
            *,
            status: str = "completed",
            outcome: str = "pass",
            exit_code: int = 0,
        ) -> None:
            write_run(
                Run(
                    project_slug="demo",
                    command="bth run ev.py",
                    argv=[],
                    git_hash="0" * 40,
                    git_branch="main",
                    git_dirty=False,
                    id=run_id,
                    declaration_blob_sha256=_sha_file(decl_for_cat[cat_dir]),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    timestamp=_after_declare(datetime(2026, 11, 25, hour, 0, tzinfo=UTC)),
                    exit_code=exit_code,
                    status=status,
                    outcome=outcome,
                ),
                cat_dir,
            )

        def _write_ev(store_dir: Path, cid: str, run_id: str) -> None:
            _o_ev = np.array([1.0], dtype=np.float32)
            write_cell_evidence(
                store=store_dir,
                record_id="demo-record-v1",
                cell_id=cid,
                run_id=run_id,
                ours_arrays={"scores": _o_ev},
                reference_arrays={"scores": _o_ev},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=matching_both_sides({"scores": _o_ev}, {"scores": _o_ev}),
            )

        # 1. Failed run + later passing run with NO supersession edge -> inconclusive (run_failed)
        _r, store1, cat1, decl1, cid1_0, _ = _make_env("no_edge_fail")
        _add_run(cat1, "r-fail-1", 9, status="failed", outcome="fail", exit_code=1)
        _add_run(cat1, "r-pass-1", 10)
        _write_ev(store1, cid1_0, "r-fail-1")
        _write_ev(store1, cid1_0, "r-pass-1")
        g1 = grade_parity_record(decl1, parity_store=store1, catalog_dir=cat1, track_run=False)
        c1 = next(c for c in g1.result["cells"] if c["cell_id"] == cid1_0)
        assert c1["verdict"] == "inconclusive"
        assert "run_failed" in c1["flags"]
        assert g1.result.get("superseded_run_ids", []) == []

        # 2. Non-terminal run + later passing run with NO supersession edge -> not_run
        _r, store2, cat2, decl2, cid2_0, _ = _make_env("no_edge_running")
        _add_run(cat2, "r-run-2", 9, status="running", outcome="running", exit_code=0)
        _add_run(cat2, "r-pass-2", 10)
        _write_ev(store2, cid2_0, "r-run-2")
        _write_ev(store2, cid2_0, "r-pass-2")
        g2 = grade_parity_record(decl2, parity_store=store2, catalog_dir=cat2, track_run=False)
        c2 = next(c for c in g2.result["cells"] if c["cell_id"] == cid2_0)
        assert c2["verdict"] == "not_run"

        # 3. Failed (t1) superseded by later passing (t2 > t1) on same cell with non-empty reason -> pass
        _r, store3, cat3, decl3, cid3_0, _ = _make_env("sup_fail_ok")
        _add_run(cat3, "r-fail-3", 9, status="failed", outcome="fail", exit_code=1)
        _add_run(cat3, "r-pass-3", 10)
        _write_ev(store3, cid3_0, "r-fail-3")
        _write_ev(store3, cid3_0, "r-pass-3")
        compact(cat3)
        add_supersession_edge(
            "run", "r-fail-3", "run", "r-pass-3", "OOM on node resolved on retry", catalog_dir=cat3
        )
        g3 = grade_parity_record(decl3, parity_store=store3, catalog_dir=cat3, track_run=False)
        c3 = next(c for c in g3.result["cells"] if c["cell_id"] == cid3_0)
        assert c3["verdict"] == "pass"
        assert c3["superseded_run_ids"] == ["r-fail-3"]
        assert g3.result["superseded_run_ids"] == ["r-fail-3"]
        assert g3.result["cell_counts"]["superseded_runs"] == 1

        # 4. Non-terminal (t1) superseded by later passing (t2 > t1) on same cell with non-empty reason -> pass
        _r, store4, cat4, decl4, cid4_0, _ = _make_env("sup_run_ok")
        _add_run(cat4, "r-run-4", 9, status="running", outcome="running")
        _add_run(cat4, "r-pass-4", 10)
        _write_ev(store4, cid4_0, "r-run-4")
        _write_ev(store4, cid4_0, "r-pass-4")
        compact(cat4)
        add_supersession_edge(
            "run", "r-run-4", "run", "r-pass-4", "preempted SLURM job restarted", catalog_dir=cat4
        )
        g4 = grade_parity_record(decl4, parity_store=store4, catalog_dir=cat4, track_run=False)
        c4 = next(c for c in g4.result["cells"] if c["cell_id"] == cid4_0)
        assert c4["verdict"] == "pass"
        assert g4.result["superseded_run_ids"] == ["r-run-4"]

        # 5. NC: empty reason does NOT supersede -> stays inconclusive (run_failed)
        _r, store5, cat5, decl5, cid5_0, _ = _make_env("empty_reason")
        _add_run(cat5, "r-fail-5", 9, status="failed", outcome="fail", exit_code=1)
        _add_run(cat5, "r-pass-5", 10)
        _write_ev(store5, cid5_0, "r-fail-5")
        _write_ev(store5, cid5_0, "r-pass-5")
        compact(cat5)
        add_supersession_edge("run", "r-fail-5", "run", "r-pass-5", "   ", catalog_dir=cat5)
        g5 = grade_parity_record(decl5, parity_store=store5, catalog_dir=cat5, track_run=False)
        c5 = next(c for c in g5.result["cells"] if c["cell_id"] == cid5_0)
        assert c5["verdict"] == "inconclusive"
        assert "run_failed" in c5["flags"]
        assert g5.result.get("superseded_run_ids", []) == []

        # 6. NC (wrong direction): earlier passing (t1) listed as superseding later failed (t2 > t1) -> does NOT supersede
        _r, store6, cat6, decl6, cid6_0, _ = _make_env("wrong_direction")
        _add_run(cat6, "r-pass-6", 9)
        _add_run(cat6, "r-fail-6", 10, status="failed", outcome="fail", exit_code=1)
        _write_ev(store6, cid6_0, "r-pass-6")
        _write_ev(store6, cid6_0, "r-fail-6")
        compact(cat6)
        add_supersession_edge(
            "run", "r-fail-6", "run", "r-pass-6", "invalid backward edge", catalog_dir=cat6
        )
        g6 = grade_parity_record(decl6, parity_store=store6, catalog_dir=cat6, track_run=False)
        c6 = next(c for c in g6.result["cells"] if c["cell_id"] == cid6_0)
        assert c6["verdict"] == "inconclusive"
        assert "run_failed" in c6["flags"]
        assert g6.result.get("superseded_run_ids", []) == []

        # 7. NC (cross-cell): later passing run belongs to a different cell -> does NOT supersede
        _r, store7, cat7, decl7, cid7_0, cid7_1 = _make_env("cross_cell")
        _add_run(cat7, "r-fail-7", 9, status="failed", outcome="fail", exit_code=1)
        _write_ev(store7, cid7_0, "r-fail-7")
        compact(cat7)
        add_supersession_edge(
            "run", "r-fail-7", "run", "r-c1-cross_cell", "different cell run", catalog_dir=cat7
        )
        g7 = grade_parity_record(decl7, parity_store=store7, catalog_dir=cat7, track_run=False)
        c7 = next(c for c in g7.result["cells"] if c["cell_id"] == cid7_0)
        assert c7["verdict"] == "inconclusive"
        assert "run_failed" in c7["flags"]
        assert g7.result.get("superseded_run_ids", []) == []


class TestRing1FindingsWeightsAndDirtyRuns:
    def _setup_repo_with_run(
        self, tmp_path: Path, *, git_dirty: bool = False
    ) -> tuple[Path, Path, Path, Path, dict]:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        decl_path = repo / "demo.parity.bth.toml"
        raw_toml = render_test_declaration("demo-weights-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=git_dirty,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-ev-1",
                # This helper writes the run before the test declares the record: start it after.
                timestamp=datetime.now(UTC) + timedelta(hours=1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_f4 = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-weights-v1",
            cell_id=cid,
            run_id="r-ev-1",
            ours_arrays={"scores": _o_f4},
            reference_arrays={"scores": _o_f4},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _o_f4}, {"scores": _o_f4}),
        )
        seed_passing_nc(store, cat, "demo-weights-v1", "score-main")
        if git_dirty:
            write_pin_copy(store, "r-ev-1")  # G07: a dirty tree needs a pin snapshot
        return repo, store, cat, decl_path, decl

    def test_finding1_weights_artifact_hash_verified_and_tamper_refused(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.grader import ParityGradeError

        repo, store, cat, decl_path, _decl = self._setup_repo_with_run(tmp_path)
        weights_file = repo / "data" / "weights" / "model.eqx.zst"
        weights_file.parent.mkdir(parents=True)
        weights_bytes = b"trained-weights-payload-v1"
        weights_file.write_bytes(weights_bytes)
        weights_sha = hashlib.sha256(weights_bytes).hexdigest()

        base_toml = decl_path.read_text(encoding="utf-8")
        decl_path.write_text(
            base_toml
            + (
                "\n[implementation.weights]\n"
                'artifact_path = "data/weights/model.eqx.zst"\n'
                f'artifact_sha256 = "{weights_sha}"\n'
                'source_checkpoint_status = "rederived"\n'
                'hf_repo = "bathos-tests/aminx-weights"\n'
                'hf_revision = "8c2e4a6f0b1d3e5a7c9b1d3f5e7a9c0b2d4e6f8a"\n'
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_path, parity_store=store)

        graded = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert graded.result["implementation_weights"] == {
            "artifact_path": "data/weights/model.eqx.zst",
            "artifact_sha256": weights_sha,
            "source_checkpoint_status": "rederived",
            "hf_repo": "bathos-tests/aminx-weights",
            "hf_revision": "8c2e4a6f0b1d3e5a7c9b1d3f5e7a9c0b2d4e6f8a",
        }
        res_schema = load_schema("parity_result.v1.json")
        jsonschema.validate(instance=graded.result, schema=res_schema)

        # (a) Mutate bytes on disk so hash != artifact_sha256 -> grader refuses with ParityGradeError
        weights_file.write_bytes(b"corrupted-weights-bytes")
        with pytest.raises(ParityGradeError, match="artifact_sha256 mismatch"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        with pytest.raises(ParityGradeError, match="artifact_sha256 mismatch"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

        # (b) Remove weights file on disk -> grader refuses with ParityGradeError
        weights_file.unlink()
        with pytest.raises(ParityGradeError, match="does not exist"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_finding3_loads_trained_params_and_invalid_status_fail_closed_in_grader(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.grader import ParityGradeError, _verify_implementation_weights

        repo, store, cat, decl_path, _decl = self._setup_repo_with_run(tmp_path)
        base_toml = decl_path.read_text(encoding="utf-8")

        # loads_trained_parameters = true without [implementation.weights] refused
        decl_path.write_text(
            base_toml.replace(
                "third_party = false", "third_party = false\nloads_trained_parameters = true"
            ),
            encoding="utf-8",
        )
        with pytest.raises(ParityValidationError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        with pytest.raises(ParityGradeError, match="loads_trained_parameters"):
            _verify_implementation_weights(
                declaration=tomllib.loads(decl_path.read_text(encoding="utf-8")),
                decl_path=decl_path,
                manifests=[],
            )

        # Invalid source_checkpoint_status refused both by validate_declaration and grader fail-closed helper
        wfile = repo / "data" / "weights" / "model.eqx.zst"
        wfile.parent.mkdir(parents=True)
        wbytes = b"bytes"
        wfile.write_bytes(wbytes)
        wsha = hashlib.sha256(wbytes).hexdigest()
        for bad_st in ("verified_local", "Attested_Only", "attested-only"):
            decl_path.write_text(
                base_toml
                + (
                    "\n[implementation.weights]\n"
                    'artifact_path = "data/weights/model.eqx.zst"\n'
                    f'artifact_sha256 = "{wsha}"\n'
                    f'source_checkpoint_status = "{bad_st}"\n'
                ),
                encoding="utf-8",
            )
            with pytest.raises(ParityValidationError):
                grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
            with pytest.raises(ParityGradeError, match="source_checkpoint_status"):
                _verify_implementation_weights(
                    declaration=tomllib.loads(decl_path.read_text(encoding="utf-8")),
                    decl_path=decl_path,
                    manifests=[],
                )

    def test_finding3_manifest_weights_requires_declaration_weights(self, tmp_path: Path) -> None:
        from bathos.parity.grader import ParityGradeError

        (tmp_path / "no_weights_needed").mkdir()
        _r0, store0, cat0, decl0, _d0 = self._setup_repo_with_run(tmp_path / "no_weights_needed")
        declare_parity_record(decl0, parity_store=store0)
        g0 = grade_parity_record(decl0, parity_store=store0, catalog_dir=cat0, track_run=False)
        assert "implementation_weights" not in g0.result

        # Manifest declaring weights_path or weights_sha256 without [implementation.weights] -> ParityGradeError
        for extra_key, extra_val in (("weights_path", "data/w.bin"), ("weights_sha256", "d" * 64)):
            sub = tmp_path / f"manifest_{extra_key}"
            sub.mkdir()
            repo, store, cat, decl_path, decl = self._setup_repo_with_run(sub)
            declare_parity_record(decl_path, parity_store=store)
            cid = _cell_id_from_decl(decl)
            ev_index_path = store / "evidence" / "demo-weights-v1" / "r-ev-1" / f"{cid}.json"
            idx_obj = json.loads(ev_index_path.read_text(encoding="utf-8"))
            idx_body = {k: v for k, v in idx_obj.items() if k != "manifest_sha256"}
            idx_body[extra_key] = extra_val
            m_bytes = (
                json.dumps(idx_body, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
            ).encode("utf-8")
            m_sha = ParityStore(store).put_bytes(m_bytes)
            atomic_write_json(ev_index_path, {"manifest_sha256": m_sha, **idx_body})

            with pytest.raises(ParityGradeError, match="implementation.weights"):
                grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_finding4_dirty_evidence_runs_recorded_and_mock_defaults_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Clean run
        (tmp_path / "clean").mkdir()
        _rc, store_c, cat_c, decl_c, _dc = self._setup_repo_with_run(
            tmp_path / "clean", git_dirty=False
        )
        declare_parity_record(decl_c, parity_store=store_c)
        gc = grade_parity_record(decl_c, parity_store=store_c, catalog_dir=cat_c, track_run=False)
        assert gc.result["evidence_runs"][0]["git_dirty"] is False
        assert gc.result["has_dirty_evidence_run"] is False
        assert gc.result["dirty_evidence_run_ids"] == []

        # Dirty run
        (tmp_path / "dirty").mkdir()
        _rd, store_d, cat_d, decl_d, _dd = self._setup_repo_with_run(
            tmp_path / "dirty", git_dirty=True
        )
        declare_parity_record(decl_d, parity_store=store_d)
        gd = grade_parity_record(decl_d, parity_store=store_d, catalog_dir=cat_d, track_run=False)
        assert gd.result["evidence_runs"][0]["git_dirty"] is True
        assert gd.result["has_dirty_evidence_run"] is True
        assert gd.result["dirty_evidence_run_ids"] == ["r-ev-1"]
        # A dirty tree with a full pin snapshot (written by the fixture) does not block the cell (G07)
        assert gd.result["cells"][0]["verdict"] == "pass"

        # Mock run without git_dirty attribute defaults cleanly to False; mock with git_dirty=True preserves True.
        # The mock carries a 40-hex git_hash: a run with no usable git state counts as dirty (spec §3.11.2).
        from types import SimpleNamespace

        monkeypatch.setattr(
            "bathos.parity.grader._load_runs_by_id",
            lambda _cat, _rids: {
                "r-ev-1": SimpleNamespace(
                    id="r-ev-1",
                    project_slug="demo",
                    status="completed",
                    outcome="pass",
                    timestamp=_after_declare_iso(),
                    git_hash="0" * 40,
                    declaration_blob_sha256=_sha_file(decl_c),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                )
            },
        )
        gm = grade_parity_record(decl_c, parity_store=store_c, catalog_dir=cat_c, track_run=False)
        assert gm.result["evidence_runs"][0]["git_dirty"] is False
        assert gm.result["has_dirty_evidence_run"] is False

        # Mock run with git_dirty=True preserves True
        monkeypatch.setattr(
            "bathos.parity.grader._load_runs_by_id",
            lambda _cat, _rids: {
                "r-ev-1": SimpleNamespace(
                    id="r-ev-1",
                    project_slug="demo",
                    status="completed",
                    outcome="pass",
                    timestamp=_after_declare_iso(),
                    git_dirty=True,
                    declaration_blob_sha256=_sha_file(decl_c),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                )
            },
        )
        gm_dirty = grade_parity_record(
            decl_c, parity_store=store_c, catalog_dir=cat_c, track_run=False
        )
        assert gm_dirty.result["evidence_runs"][0]["git_dirty"] is True
        assert gm_dirty.result["has_dirty_evidence_run"] is True
        assert gm_dirty.result["dirty_evidence_run_ids"] == ["r-ev-1"]


class TestRing1Finding5BackendVersionMismatch:
    def _setup_graded_record(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        recorded_numpy: str,
    ) -> tuple[Path, Path, Path, Path, dict]:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)
        decl_path = repo / "demo.parity.bth.toml"
        raw_toml = render_test_declaration("demo-f5-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id_from_decl(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-f5-1",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_f5 = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-f5-v1",
            cell_id=cid,
            run_id="r-f5-1",
            ours_arrays={"scores": _o_f5},
            reference_arrays={"scores": _o_f5},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides({"scores": _o_f5}, {"scores": _o_f5}),
        )

        def _fake_recorded_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = recorded_numpy
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_recorded_backend)
        graded = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        return repo, store, cat, decl_path, graded.result

    def test_verify_numpy_only_difference_is_environment_not_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.errors import (
            EXCEPTION_TO_CODE,
            BathosErrorCode,
        )
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        assert (
            EXCEPTION_TO_CODE["ParityBackendVersionMismatchError"]
            is BathosErrorCode.PARITY_BACKEND_VERSION_MISMATCH
        )

        _repo, store, cat, decl_path, _res = self._setup_graded_record(
            tmp_path, monkeypatch, recorded_numpy="2.5.5"
        )

        def _fake_local_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local_backend)
        res_path = _repo / "demo.parity.result.json"
        stored_bytes = res_path.read_bytes()
        # Revision 11: a numpy-only difference is environment, so verify passes (spec §9.3.3).
        # The earlier behaviour (a ParityBackendVersionMismatchError) is retired.
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.verified is True
        assert graded.environment_note == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert res_path.read_bytes() == stored_bytes

    def test_verify_backend_version_mismatch_semantic_match_false_with_tampered_cell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.errors import ParityBackendVersionMismatchError
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        repo, store, cat, decl_path, _res = self._setup_graded_record(
            tmp_path, monkeypatch, recorded_numpy="2.5.5"
        )
        res_path = repo / "demo.parity.result.json"
        obj = json.loads(res_path.read_text(encoding="utf-8"))
        obj["cells"][0]["verdict"] = "fail"
        res_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        def _fake_local_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local_backend)
        # Content differs and numpy differs: the cause is content, so the plain verify error is raised, and
        # the environment difference is only a secondary line (not the backend-mismatch error class).
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

        exc = exc_info.value
        assert not isinstance(exc, ParityBackendVersionMismatchError)
        msg = str(exc)
        assert "Secondary, not the cause" in msg
        assert "numpy 2.5.1 vs 2.5.5" in msg

    def test_verify_matching_backend_with_tampered_cell_raises_base_verify_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.errors import ParityBackendVersionMismatchError
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        def _same_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        repo, store, cat, decl_path, _res = self._setup_graded_record(
            tmp_path, monkeypatch, recorded_numpy="2.5.1"
        )
        res_path = repo / "demo.parity.result.json"
        obj = json.loads(res_path.read_text(encoding="utf-8"))
        obj["cells"][0]["verdict"] = "fail"
        res_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _same_backend)
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert not isinstance(exc_info.value, ParityBackendVersionMismatchError)

    def test_cli_grade_verify_backend_mismatch_exits_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.cli_cyclopts import app
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        _repo, store, cat, decl_path, _res = self._setup_graded_record(
            tmp_path, monkeypatch, recorded_numpy="2.5.5"
        )

        def _fake_local_backend() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local_backend)
        # Revision 11: numpy-only is environment, so the CLI verify exits 0. The CLI prints
        # "VERIFIED: <path>"; the environment note is carried on GradeResult.environment_note.
        app(
            [
                "parity",
                "grade",
                str(decl_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--verify",
            ],
            exit_on_error=False,
        )
        out_txt = capsys.readouterr().out
        lines = out_txt.splitlines()
        assert lines[0] == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert lines[1].startswith("VERIFIED: ")
        assert "result_verified: true" in lines
        assert "parity_backend_version_mismatch" not in out_txt

        # --json prints the STORED result under result_verified, with the structured environment list.
        app(
            [
                "parity",
                "grade",
                str(decl_path),
                "--parity-store",
                str(store),
                "--catalog-dir",
                str(cat),
                "--verify",
                "--json",
            ],
            exit_on_error=False,
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["result_verified"] is True
        assert payload["environment_note"] == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert payload["environment_differs"] == [
            {"field": "numpy", "replay": "2.5.1", "recorded": "2.5.5"}
        ]
        stored = json.loads((_repo / "demo.parity.result.json").read_text(encoding="utf-8"))
        assert payload["result"] == stored
        assert payload["result"]["grade_inputs"]["comparison_backend"]["numpy_version"] == "2.5.5"


class TestRing1Finding6AminxMultiRunSingleStore:
    COMMIT_F530 = "f530f919" + "0" * 32
    RUN_EARLY_CLEAN = "b822a73d000000000000000000000001"
    RUN_MID_DIRTY = "1559f25c000000000000000000000002"
    RUN_LATEST_CLEAN = "211bdde3000000000000000000000003"

    def _setup_aminx_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, Path, Path, list[str]]:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "aminx"\n', encoding="utf-8")
        store_dir = tmp_path / "parity-store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        store = ParityStore(store_dir)
        dump_bytes = encode_npz({"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_p = tmp_path / "frustrampnn_1ubq.npz"
        dump_p.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_p, expected_sha256=dump_sha, store=store, stem="frustrampnn_1ubq")

        raw_toml = materialize_test_declaration(
            render_declaration_scaffold("aminx-frustrampnn-score-v1", impl_name="aminx").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        base_decl = tomllib.loads(raw_toml)
        c0 = base_decl["cell_plan"][0]
        raw_toml = raw_toml + (
            "\n[[cell_plan]]\n"
            f'use_id = "{c0["use_id"]}"\n'
            f'component_id = "{c0["component_id"]}"\n'
            "knob_setting = { k = 2 }\n"
            'axis_value = { target = "2ptl" }\n'
            'data_tier = "toy"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            f'tolerance_id = "{c0["tolerance_id"]}"\n'
        )
        decl_path = repo / "aminx-frustrampnn-score-v1.parity.bth.toml"
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        cids = [_cell_id_from_decl(decl, 0), _cell_id_from_decl(decl, 1)]

        monkeypatch.setattr("bathos.parity.declare._capture_git_head", lambda _d: self.COMMIT_F530)
        declare_parity_record(decl_path, parity_store=store_dir)

        runs_spec = [
            (self.RUN_EARLY_CLEAN, False, _after_declare(datetime(2026, 11, 25, 8, 0, tzinfo=UTC))),
            (self.RUN_MID_DIRTY, True, _after_declare(datetime(2026, 11, 25, 9, 0, tzinfo=UTC))),
            (
                self.RUN_LATEST_CLEAN,
                False,
                _after_declare(datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),
            ),
        ]
        for rid, is_dirty, ts in runs_spec:
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid,
                    timestamp=ts,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat_dir,
            )
            if is_dirty:
                write_pin_copy(store_dir, rid)  # G07: a dirty tree needs a pin snapshot
            _o_f6 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            for cid in cids:
                write_cell_evidence(
                    store=store,
                    record_id="aminx-frustrampnn-score-v1",
                    cell_id=cid,
                    run_id=rid,
                    ours_arrays={"scores": _o_f6},
                    reference_dump_sha256=dump_sha,
                    input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                    compared_calls=matching_both_sides({"scores": _o_f6}),
                )
        seed_passing_nc(
            store_dir,
            cat_dir,
            "aminx-frustrampnn-score-v1",
            "score-main",
            project_slug="aminx",
            ref_arr=np.array([1.0, 2.0, 3.0], dtype=np.float32),
        )
        return repo, store_dir, cat_dir, decl_path, cids

    def test_coexisting_three_runs_no_edge_flags_dirty_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store_dir, cat_dir, decl_path, _cids = self._setup_aminx_store(tmp_path, monkeypatch)
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert graded.result["has_dirty_evidence_run"] is True
        assert graded.result["dirty_evidence_run_ids"] == [self.RUN_MID_DIRTY]
        assert graded.result.get("superseded_run_ids", []) == []
        assert all(c["verdict"] == "pass" for c in graded.result["cells"])
        ev_by_id = {er["run_id"]: er for er in graded.result["evidence_runs"]}
        assert set(ev_by_id) == {self.RUN_EARLY_CLEAN, self.RUN_MID_DIRTY, self.RUN_LATEST_CLEAN}
        assert ev_by_id[self.RUN_MID_DIRTY]["git_dirty"] is True
        assert ev_by_id[self.RUN_MID_DIRTY]["is_hidden"] is False

    def test_valid_forward_supersession_hides_dirty_run_from_dirty_flags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.supersession import add_supersession_edge

        _repo, store_dir, cat_dir, decl_path, _cids = self._setup_aminx_store(tmp_path, monkeypatch)
        compact(cat_dir)
        add_supersession_edge(
            "run",
            self.RUN_MID_DIRTY,
            "run",
            self.RUN_LATEST_CLEAN,
            "dirty working tree run replaced by clean rerun",
            catalog_dir=cat_dir,
        )
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert graded.result["superseded_run_ids"] == [self.RUN_MID_DIRTY]
        assert graded.result["cell_counts"]["superseded_runs"] == 1
        assert graded.result["has_dirty_evidence_run"] is False
        assert graded.result["dirty_evidence_run_ids"] == []
        ev_by_id = {er["run_id"]: er for er in graded.result["evidence_runs"]}
        assert ev_by_id[self.RUN_MID_DIRTY]["validity_state"] == "superseded"
        assert ev_by_id[self.RUN_MID_DIRTY]["is_hidden"] is True

        # Also supersede earlier ungraded clean run -> superseded_runs == 2
        add_supersession_edge(
            "run",
            self.RUN_EARLY_CLEAN,
            "run",
            self.RUN_LATEST_CLEAN,
            "superseded earlier ungraded run",
            catalog_dir=cat_dir,
        )
        graded2 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert graded2.result["superseded_run_ids"] == sorted(
            [self.RUN_MID_DIRTY, self.RUN_EARLY_CLEAN]
        )
        assert graded2.result["cell_counts"]["superseded_runs"] == 2
        assert graded2.result["has_dirty_evidence_run"] is False
        assert graded2.result["dirty_evidence_run_ids"] == []

    def test_invalid_supersession_edges_do_not_supersede_dirty_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.supersession import add_supersession_edge

        # 1. Empty reason does NOT supersede 1559f25c
        sub1 = tmp_path / "empty_reason"
        sub1.mkdir()
        _r1, store1, cat1, decl1, _c1 = self._setup_aminx_store(sub1, monkeypatch)
        compact(cat1)
        add_supersession_edge(
            "run", self.RUN_MID_DIRTY, "run", self.RUN_LATEST_CLEAN, "", catalog_dir=cat1
        )
        g1 = grade_parity_record(
            decl1,
            parity_store=store1,
            catalog_dir=cat1,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert g1.result.get("superseded_run_ids", []) == []
        assert g1.result["has_dirty_evidence_run"] is True
        assert g1.result["dirty_evidence_run_ids"] == [self.RUN_MID_DIRTY]

        # 2. Reverse chronological direction (pointing from earlier 1559f25c to later 211bdde3) does NOT supersede
        sub2 = tmp_path / "reverse_dir"
        sub2.mkdir()
        _r2, store2, cat2, decl2, _c2 = self._setup_aminx_store(sub2, monkeypatch)
        compact(cat2)
        add_supersession_edge(
            "run",
            self.RUN_LATEST_CLEAN,
            "run",
            self.RUN_MID_DIRTY,
            "invalid reverse chronological edge",
            catalog_dir=cat2,
        )
        add_supersession_edge(
            "run",
            self.RUN_MID_DIRTY,
            "run",
            self.RUN_EARLY_CLEAN,
            "invalid backward edge to earlier run",
            catalog_dir=cat2,
        )
        g2 = grade_parity_record(
            decl2,
            parity_store=store2,
            catalog_dir=cat2,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert g2.result.get("superseded_run_ids", []) == []
        assert g2.result["has_dirty_evidence_run"] is True
        assert g2.result["dirty_evidence_run_ids"] == [self.RUN_MID_DIRTY]

    def test_hidden_dirty_run_alongside_active_dirty_run_in_other_cell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.supersession import add_supersession_edge

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "aminx"\n', encoding="utf-8")
        store_dir = tmp_path / "parity-store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        store = ParityStore(store_dir)
        dump_bytes = encode_npz({"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_p = tmp_path / "frustrampnn_1ubq.npz"
        dump_p.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_p, expected_sha256=dump_sha, store=store, stem="frustrampnn_1ubq")

        raw_toml = materialize_test_declaration(
            render_declaration_scaffold("aminx-frustrampnn-score-v1", impl_name="aminx").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        base_decl = tomllib.loads(raw_toml)
        c0 = base_decl["cell_plan"][0]
        raw_toml = raw_toml + (
            "\n[[cell_plan]]\n"
            f'use_id = "{c0["use_id"]}"\n'
            f'component_id = "{c0["component_id"]}"\n'
            "knob_setting = { k = 2 }\n"
            'axis_value = { target = "2ptl" }\n'
            'data_tier = "toy"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            f'tolerance_id = "{c0["tolerance_id"]}"\n'
        )
        decl_path = repo / "aminx-frustrampnn-score-v1.parity.bth.toml"
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        cid0, cid1 = _cell_id_from_decl(decl, 0), _cell_id_from_decl(decl, 1)

        monkeypatch.setattr("bathos.parity.declare._capture_git_head", lambda _d: self.COMMIT_F530)
        declare_parity_record(decl_path, parity_store=store_dir)

        r_hidden_dirty = "1559f25c000000000000000000000011"
        r_clean_c0 = "211bdde3000000000000000000000012"
        r_active_dirty_c1 = "1559f25c000000000000000000000013"
        for rid, is_dirty, status, outcome, ts, cid in (
            (
                r_hidden_dirty,
                True,
                "failed",
                "fail",
                _after_declare(datetime(2026, 11, 25, 8, 0, tzinfo=UTC)),
                cid0,
            ),
            (
                r_clean_c0,
                False,
                "completed",
                "pass",
                _after_declare(datetime(2026, 11, 25, 9, 0, tzinfo=UTC)),
                cid0,
            ),
            (
                r_active_dirty_c1,
                True,
                "completed",
                "pass",
                _after_declare(datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),
                cid1,
            ),
        ):
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid,
                    timestamp=ts,
                    exit_code=0 if status == "completed" else 1,
                    status=status,
                    outcome=outcome,
                ),
                cat_dir,
            )
            if is_dirty:
                write_pin_copy(store_dir, rid)  # G07: a dirty tree needs a pin snapshot
            _o_sup = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            write_cell_evidence(
                store=store,
                record_id="aminx-frustrampnn-score-v1",
                cell_id=cid,
                run_id=rid,
                ours_arrays={"scores": _o_sup},
                reference_dump_sha256=dump_sha,
                input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
                compared_calls=matching_both_sides({"scores": _o_sup}),
            )
        compact(cat_dir)
        add_supersession_edge(
            "run",
            r_hidden_dirty,
            "run",
            r_clean_c0,
            "failed dirty run retried cleanly",
            catalog_dir=cat_dir,
        )

        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        assert graded.result["superseded_run_ids"] == [r_hidden_dirty]
        assert graded.result["has_dirty_evidence_run"] is True
        assert graded.result["dirty_evidence_run_ids"] == [r_active_dirty_c1]
        ev_by_id = {er["run_id"]: er for er in graded.result["evidence_runs"]}
        assert ev_by_id[r_hidden_dirty]["is_hidden"] is True
        assert ev_by_id[r_active_dirty_c1]["is_hidden"] is False

    def test_partial_cell_supersession_keeps_shared_dirty_run_active_and_flagged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.supersession import add_supersession_edge

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "aminx"\n', encoding="utf-8")
        store_dir = tmp_path / "parity-store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        store = ParityStore(store_dir)
        dump_bytes = encode_npz({"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_p = tmp_path / "frustrampnn_1ubq.npz"
        dump_p.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_p, expected_sha256=dump_sha, store=store, stem="frustrampnn_1ubq")

        raw_toml = materialize_test_declaration(
            render_declaration_scaffold("aminx-frustrampnn-score-v1", impl_name="aminx").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        base_decl = tomllib.loads(raw_toml)
        c0 = base_decl["cell_plan"][0]
        raw_toml = raw_toml + (
            "\n[[cell_plan]]\n"
            f'use_id = "{c0["use_id"]}"\n'
            f'component_id = "{c0["component_id"]}"\n'
            "knob_setting = { k = 2 }\n"
            'axis_value = { target = "2ptl" }\n'
            'data_tier = "toy"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            f'tolerance_id = "{c0["tolerance_id"]}"\n'
        )
        decl_path = repo / "aminx-frustrampnn-score-v1.parity.bth.toml"
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        cid0, cid1 = _cell_id_from_decl(decl, 0), _cell_id_from_decl(decl, 1)

        monkeypatch.setattr("bathos.parity.declare._capture_git_head", lambda _d: self.COMMIT_F530)
        declare_parity_record(decl_path, parity_store=store_dir)

        # R_dirty runs both cid0 and cid1; R_clean only reruns cid0 and supersedes R_dirty
        for rid, is_dirty, ts, cell_ids in (
            (
                self.RUN_MID_DIRTY,
                True,
                _after_declare(datetime(2026, 11, 25, 9, 0, tzinfo=UTC)),
                (cid0, cid1),
            ),
            (
                self.RUN_LATEST_CLEAN,
                False,
                _after_declare(datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),
                (cid0,),
            ),
        ):
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    id=rid,
                    timestamp=ts,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                ),
                cat_dir,
            )
            if is_dirty:
                write_pin_copy(store_dir, rid)  # G07: a dirty tree needs a pin snapshot
            for cid in cell_ids:
                _o_pcs = np.array([1.0, 2.0, 3.0], dtype=np.float32)
                write_cell_evidence(
                    store=store,
                    record_id="aminx-frustrampnn-score-v1",
                    cell_id=cid,
                    run_id=rid,
                    ours_arrays={"scores": _o_pcs},
                    reference_dump_sha256=dump_sha,
                    input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
                    compared_calls=matching_both_sides({"scores": _o_pcs}),
                )
        compact(cat_dir)
        add_supersession_edge(
            "run",
            self.RUN_MID_DIRTY,
            "run",
            self.RUN_LATEST_CLEAN,
            "partial rerun for cell 0 only",
            catalog_dir=cat_dir,
        )

        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        cells_by_id = {c["cell_id"]: c for c in graded.result["cells"]}
        assert cells_by_id[cid0].get("superseded_run_ids") == [self.RUN_MID_DIRTY]
        assert "superseded_run_ids" not in cells_by_id[cid1]
        assert any(rv["run_id"] == self.RUN_MID_DIRTY for rv in cells_by_id[cid1]["run_verdicts"])
        assert graded.result["superseded_run_ids"] == [self.RUN_MID_DIRTY]
        assert graded.result["cell_counts"]["superseded_runs"] == 1

        ev_by_id = {er["run_id"]: er for er in graded.result["evidence_runs"]}
        assert ev_by_id[self.RUN_MID_DIRTY]["is_hidden"] is False
        assert ev_by_id[self.RUN_MID_DIRTY]["validity_state"] == "current"
        assert graded.result["has_dirty_evidence_run"] is True
        assert graded.result["dirty_evidence_run_ids"] == [self.RUN_MID_DIRTY]


class TestRevision11VerifySeparatesEnvironment:
    """Spec §9.3.3 (revision 11): verify compares content and environment separately.

    Environment fields are `grade_inputs.comparison_backend.numpy_version` and the store path and
    layer (in `grade_inputs.parity_store` and at the top level). Every other field is content.
    """

    def _setup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, Path, Path, Path]:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        helper = TestRing1Finding5BackendVersionMismatch()
        repo, store, cat, decl_path, _res = helper._setup_graded_record(
            tmp_path,
            monkeypatch,
            recorded_numpy=str(real_get_backend_identity()["numpy_version"]),
        )
        return repo, store, cat, decl_path, repo / "demo.parity.result.json"

    @staticmethod
    def _edit(res_path: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
        obj = json.loads(res_path.read_text(encoding="utf-8"))
        mutate(obj)
        res_path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def test_clean_replay_has_no_environment_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, _res = self._setup(tmp_path, monkeypatch)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.verified is True
        assert graded.environment_note is None

    def test_store_path_edited_in_both_copies_is_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            obj["grade_inputs"]["parity_store"]["path"] = "/elsewhere/store"
            obj["parity_store"]["path"] = "/elsewhere/store"

        self._edit(res_path, _mut)
        edited = res_path.read_bytes()
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.verified is True
        assert graded.environment_note is not None
        assert graded.environment_note.startswith(
            "VERIFIED (environment differs: parity_store.path "
        )
        assert "vs /elsewhere/store" in graded.environment_note
        assert res_path.read_bytes() == edited

    def test_store_layer_edited_in_both_copies_is_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            obj["grade_inputs"]["parity_store"]["layer"] = "env_override"
            obj["parity_store"]["layer"] = "env_override"

        self._edit(res_path, _mut)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.verified is True
        assert graded.environment_note is not None
        assert "parity_store.layer" in graded.environment_note
        assert "vs env_override" in graded.environment_note

    def test_store_path_edited_in_one_copy_only_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            obj["grade_inputs"]["parity_store"]["path"] = "/elsewhere/store"

        self._edit(res_path, _mut)
        with pytest.raises(ParityVerifyError, match="two different parity stores"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_store_under_home_writes_tilde_path_and_verifies_raw_home_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home_user"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        sub = fake_home / "ws"
        sub.mkdir()
        _repo, store, cat, decl_path, res_path = self._setup(sub, monkeypatch)
        obj = json.loads(res_path.read_text(encoding="utf-8"))
        assert obj["parity_store"]["path"].startswith("~/")
        assert obj["grade_inputs"]["parity_store"]["path"] == obj["parity_store"]["path"]
        assert str(fake_home) not in obj["parity_store"]["path"]

        raw_path = str(store.resolve())

        def _mut(rec: dict[str, Any]) -> None:
            rec["parity_store"]["path"] = raw_path
            rec["grade_inputs"]["parity_store"]["path"] = raw_path

        self._edit(res_path, _mut)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.verified is True
        assert graded.environment_note is not None
        assert graded.environment_note.startswith(
            "VERIFIED (environment differs: parity_store.path "
        )
        assert f"vs {raw_path}" in graded.environment_note

    def test_numpy_only_difference_passes_with_exact_statement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)
        stored = res_path.read_bytes()
        recorded_np = str(real_get_backend_identity()["numpy_version"])

        def _fake_local() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "9.9.9"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert (
            graded.environment_note
            == f"VERIFIED (environment differs: numpy 9.9.9 vs {recorded_np})"
        )
        assert res_path.read_bytes() == stored

    def test_numpy_plus_metric_difference_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.errors import ParityBackendVersionMismatchError
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)
        self._edit(res_path, lambda obj: obj["cells"][0].__setitem__("verdict", "fail"))

        def _fake_local() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "9.9.9"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        # The cause is content: the plain verify error, with the numpy difference only as a secondary line.
        assert not isinstance(exc_info.value, ParityBackendVersionMismatchError)
        assert "numpy 9.9.9 vs" in str(exc_info.value)

    def test_grader_version_edit_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)
        self._edit(res_path, lambda obj: obj.__setitem__("grader_version", "0.0.0-edited"))
        with pytest.raises(ParityVerifyError, match="a different grader must reproduce"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    @pytest.mark.parametrize("field", ["file_sha256", "name", "distribution"])
    def test_backend_content_field_edit_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)
        self._edit(
            res_path,
            lambda obj: obj["grade_inputs"]["comparison_backend"].__setitem__(field, "edited"),
        )
        with pytest.raises(ParityVerifyError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_numpy_and_grader_version_both_edited_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            obj["grade_inputs"]["comparison_backend"]["numpy_version"] = "0.0.1"
            obj["grader_version"] = "0.0.0-edited"

        self._edit(res_path, _mut)
        with pytest.raises(ParityVerifyError):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    @pytest.mark.parametrize("field", ["file_sha256", "name", "distribution"])
    def test_numpy_edited_with_backend_content_field_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
    ) -> None:
        _repo, store, cat, decl_path, res_path = self._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            backend = obj["grade_inputs"]["comparison_backend"]
            backend["numpy_version"] = "0.0.1"
            backend[field] = "edited"

        self._edit(res_path, _mut)
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_strip_removes_only_the_environment_fields(self) -> None:
        from bathos.parity.grader import _strip_environment, serialize_result

        base: dict[str, Any] = {
            "grader_version": "1",
            "parity_store": {"path": "/a", "layer": "explicit"},
            "grade_inputs": {
                "as_of": "2026-01-01T00:00:00Z",
                "parity_store": {"path": "/a", "layer": "explicit"},
                "comparison_backend": {
                    "numpy_version": "2.5.5",
                    "file_sha256": "abc",
                    "name": "numpy",
                },
            },
        }
        stripped = _strip_environment(base)
        assert stripped == {
            "grader_version": "1",
            "parity_store": {},
            "grade_inputs": {
                "as_of": "2026-01-01T00:00:00Z",
                "parity_store": {},
                "comparison_backend": {"file_sha256": "abc", "name": "numpy"},
            },
        }
        # Mutant killer: a sibling edit must still change the stripped bytes, or verify would pass it.
        sibling = json.loads(json.dumps(base))
        sibling["grade_inputs"]["comparison_backend"]["file_sha256"] = "edited"
        assert serialize_result(_strip_environment(sibling)) != serialize_result(stripped)
        grader_edit = json.loads(json.dumps(base))
        grader_edit["grader_version"] = "2"
        assert serialize_result(_strip_environment(grader_edit)) != serialize_result(stripped)


class TestGraderVersionRefusal:
    """A result recorded under a different grader version is refused and names both versions (spec §3.11).

    The running version is read from `_package_version()` at call time and the other version is injected
    with monkeypatch, so no test hard-codes the package version or needs a reinstall.
    """

    def test_mismatch_names_both_versions_first_and_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.grader import _package_version

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, _res = helper._setup(tmp_path, monkeypatch)
        recorded = _package_version()
        monkeypatch.setattr("bathos.parity.grader._package_version", lambda: "9.9.9-other")
        with pytest.raises(ParityVerifyError) as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        msg = str(exc_info.value)
        assert msg.startswith(
            f"recorded under grader {recorded!r}, this is grader '9.9.9-other': "
            "a different grader must reproduce the bytes or fail (spec §3.11)"
        )
        # nothing is regraded on this path, so the message no longer claims a byte difference
        assert "regenerated bytes differ" not in msg
        assert "`bth parity grade " in msg

    def test_mismatch_is_not_downgraded_by_environment_only_difference(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.grader import _package_version
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, _res = helper._setup(tmp_path, monkeypatch)
        recorded = _package_version()

        def _fake_local() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "9.9.9"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        monkeypatch.setattr("bathos.parity.grader._package_version", lambda: "9.9.9-other")
        with pytest.raises(ParityVerifyError, match="recorded under grader") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert f"recorded under grader {recorded!r}" in str(exc_info.value)
        assert "environment differs" not in str(exc_info.value)

    def test_equal_versions_with_content_difference_keep_the_plain_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(res_path, lambda obj: obj["cells"][0].__setitem__("verdict", "fail"))
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert "recorded under grader" not in str(exc_info.value)

    def test_cli_grade_verify_mismatch_exits_nonzero_with_both_versions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.cli_cyclopts import app
        from bathos.parity.grader import _package_version

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, _res = helper._setup(tmp_path, monkeypatch)
        recorded = _package_version()
        monkeypatch.setattr("bathos.parity.grader._package_version", lambda: "9.9.9-other")
        with pytest.raises(SystemExit) as sysexit:
            app(
                [
                    "parity",
                    "grade",
                    str(decl_path),
                    "--parity-store",
                    str(store),
                    "--catalog-dir",
                    str(cat),
                    "--verify",
                ],
                exit_on_error=False,
            )
        assert sysexit.value.code == 1
        captured = capsys.readouterr()
        assert f"recorded under grader {recorded!r}" in captured.err + captured.out


def _strip_revision11_fields(obj: dict[str, Any]) -> None:
    """Make a result look as an earlier build wrote it: no revision 11 dirty-run fields."""
    for er in obj["evidence_runs"]:
        for key in ("git_hash", "git_provenance_source", "cited_by_counted_cell"):
            er.pop(key, None)
    obj["cell_counts"].pop("dirty_runs", None)


class TestEnvironmentSetAndExtraKeys:
    """One environment set for grade and report verify; any other parity_store key is content (spec §3.11)."""

    def test_extra_key_in_both_result_store_copies_is_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)

        def _mut(obj: dict[str, Any]) -> None:
            obj["grade_inputs"]["parity_store"]["note"] = "extra"
            obj["parity_store"]["note"] = "extra"

        helper._edit(res_path, _mut)
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_extra_key_in_one_result_store_copy_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(
            res_path, lambda obj: obj["grade_inputs"]["parity_store"].__setitem__("note", "extra")
        )
        with pytest.raises(ParityVerifyError, match="two different parity stores"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    def test_grade_and_report_share_one_environment_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity import schema
        from bathos.parity.grader import _strip_environment

        store = {"path": "p", "layer": "l", "note": "n"}
        env, content = schema.split_store_environment(store)
        assert set(env) == {"path", "layer"}
        assert content == {"note": "n"}
        res = {
            "parity_store": dict(store),
            "grade_inputs": {
                "parity_store": dict(store),
                "comparison_backend": {"numpy_version": "1", "file_sha256": "x"},
            },
        }
        stripped = _strip_environment(res)
        assert stripped["parity_store"] == content
        assert stripped["grade_inputs"]["parity_store"] == content
        assert stripped["grade_inputs"]["comparison_backend"] == {"file_sha256": "x"}
        # Changing the one shared set changes the grade strip and the report split together.
        monkeypatch.setattr(schema, "ENVIRONMENT_STORE_KEYS", ("path",))
        _env2, content2 = schema.split_store_environment(store)
        assert content2 == {"layer": "l", "note": "n"}
        assert _strip_environment(res)["parity_store"] == {"layer": "l", "note": "n"}

    def test_stored_result_is_parsed_from_the_verified_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert graded.stored_result == json.loads(res_path.read_bytes().decode("utf-8"))


class TestPreRevision11SameGrader:
    """Same grader_version, but the stored result lacks the revision 11 fields (spec §3.11).

    The message says so first, names the missing fields, and is a failure, never an environment difference.
    """

    def test_grade_verify_names_the_pre_revision11_result_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.grader import _package_version

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(res_path, _strip_revision11_fields)
        running = _package_version()
        with pytest.raises(ParityVerifyError) as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        msg = str(exc_info.value)
        assert msg.startswith(
            "this result predates the dirty-run fields (revision 11) and was graded by an earlier build "
            f"of grader {running!r}; regrade it"
        )
        assert "evidence_runs[0].git_hash" in msg
        assert "cell_counts.dirty_runs" in msg
        # nothing is regraded on this path, so the message gives the commands instead
        assert msg.index("predates") < msg.index("`bth parity grade ")
        assert "regenerated bytes differ" not in msg
        assert exc_info.value.__class__ is ParityVerifyError
        assert "environment" not in msg

    def test_cli_grade_verify_pre_revision11_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.cli_cyclopts import app

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(res_path, _strip_revision11_fields)
        with pytest.raises(SystemExit) as sysexit:
            app(
                [
                    "parity",
                    "grade",
                    str(decl_path),
                    "--parity-store",
                    str(store),
                    "--catalog-dir",
                    str(cat),
                    "--verify",
                ],
                exit_on_error=False,
            )
        assert sysexit.value.code == 1
        captured = capsys.readouterr()
        assert "predates the dirty-run fields (revision 11)" in captured.err + captured.out

    def test_complete_result_with_content_difference_keeps_plain_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(res_path, lambda obj: obj["cells"][0].__setitem__("verdict", "fail"))
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert "predates" not in str(exc_info.value)

    def test_schema_flags_older_result_but_the_friendly_refusal_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.schema import validate_result_structure

        helper = TestRevision11VerifySeparatesEnvironment()
        _repo, store, cat, decl_path, res_path = helper._setup(tmp_path, monkeypatch)
        helper._edit(res_path, _strip_revision11_fields)
        older = json.loads(res_path.read_text(encoding="utf-8"))
        # The structural and JSON schema checks now require the revision 11 fields...
        codes = {issue.path for issue in validate_result_structure(older)}
        assert "result.cell_counts.dirty_runs" in codes
        assert "result.evidence_runs[0].git_hash" in codes
        schema = load_schema("parity_result.v1.json")
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=older, schema=schema)
        # ...but verify never runs them first: the user sees the revision 11 refusal, not a schema error.
        with pytest.raises(ParityVerifyError) as exc_info:
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert str(exc_info.value).startswith(
            "this result predates the dirty-run fields (revision 11)"
        )


class TestDirtyRunPredicate:
    """Spec §3.11.2: a run counts toward `dirty runs (k)` when it is dirty or has no usable git state."""

    @staticmethod
    def _entry(**overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "run_id": "r-x",
            "git_hash": "a" * 40,
            "git_dirty": False,
            "git_provenance_source": "git",
            "cited_by_counted_cell": True,
            "is_hidden": False,
        }
        base.update(overrides)
        return base

    def test_predicate_cases(self) -> None:
        from bathos.parity.schema import evidence_run_counts_as_dirty

        e = self._entry
        assert evidence_run_counts_as_dirty(e()) is False
        assert evidence_run_counts_as_dirty(e(git_dirty=True)) is True
        assert evidence_run_counts_as_dirty(e(git_hash="unknown")) is True
        assert evidence_run_counts_as_dirty(e(git_hash="failed:not_a_repo")) is True
        assert evidence_run_counts_as_dirty(e(git_hash=None)) is True
        assert evidence_run_counts_as_dirty(e(git_provenance_source="none")) is True
        assert evidence_run_counts_as_dirty(e(git_hash="A" * 40)) is True
        assert evidence_run_counts_as_dirty(e(git_group_status="captured")) is False
        assert evidence_run_counts_as_dirty(e(git_group_status="failed:not_a_repo")) is True
        assert evidence_run_counts_as_dirty(e(git_group_status="failed:no_verified_sha")) is True
        assert evidence_run_counts_as_dirty(e(git_group_status="failed:not_computed")) is True
        # hidden (superseded) and not cited by a counted cell: never counted, even when dirty
        assert (
            evidence_run_counts_as_dirty(e(git_hash="unknown", git_dirty=True, is_hidden=True))
            is False
        )
        assert evidence_run_counts_as_dirty(e(git_dirty=True, cited_by_counted_cell=False)) is False
        assert (
            evidence_run_counts_as_dirty(e(git_group_status="failed:not_a_repo", is_hidden=True))
            is False
        )
        assert (
            evidence_run_counts_as_dirty(
                e(git_group_status="failed:not_a_repo", cited_by_counted_cell=False)
            )
            is False
        )

    def test_entry_without_revision11_fields_raises_naming_them(self) -> None:
        from bathos.parity.schema import evidence_run_counts_as_dirty

        old = {"run_id": "r-old", "git_dirty": True, "is_hidden": False}
        with pytest.raises(ValueError, match="git_hash") as exc_info:
            evidence_run_counts_as_dirty(old)
        assert "recorded before the revision 11 fields" in str(exc_info.value)

    def test_cited_by_counted_cell_only_counts_counted_tiers(self) -> None:
        from bathos.parity.grader import _runs_cited_by_counted_cells

        cells = [
            {"data_tier": "smoke", "evidence_run_ids": ["r-smoke"]},
            {"data_tier": "production_shape", "evidence_run_ids": ["r-prod"]},
        ]
        declaration = {"parity": {"badge_min_tier": "production_shape"}}
        # A run cited only by a cell below badge_min_tier is not cited by a counted cell.
        assert _runs_cited_by_counted_cells(cells, declaration) == {"r-prod"}
        assert _runs_cited_by_counted_cells(cells, {"parity": {"badge_min_tier": "smoke"}}) == {
            "r-smoke",
            "r-prod",
        }

        # A run superseded on a counted cell is not cited by that counted cell, even if active on smoke.
        sup_cells = [
            {"data_tier": "smoke", "evidence_run_ids": ["r-dirty"], "superseded_run_ids": []},
            {
                "data_tier": "production_shape",
                "evidence_run_ids": ["r-dirty", "r-clean"],
                "superseded_run_ids": ["r-dirty"],
            },
        ]
        assert _runs_cited_by_counted_cells(sup_cells, declaration) == {"r-clean"}


class TestRevision11CitedAndUnknownRuns:
    """Grader-level controls for `dirty runs (k)`: a real grade run, with the catalog row varied."""

    @staticmethod
    def _graded(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: dict[str, Any] | None
    ) -> dict[str, Any]:
        from types import SimpleNamespace

        helper = TestRing1FindingsWeightsAndDirtyRuns()
        _rc, store, cat, decl, _dc = helper._setup_repo_with_run(tmp_path, git_dirty=False)
        declare_parity_record(decl, parity_store=store)
        if rows is not None:
            monkeypatch.setattr(
                "bathos.parity.grader._load_runs_by_id",
                lambda _cat, _rids: {
                    rid: SimpleNamespace(
                        id=rid,
                        project_slug="demo",
                        status="completed",
                        outcome="pass",
                        timestamp=_after_declare_iso(),
                        declaration_blob_sha256=_sha_file(decl),
                        epistemic_class="confirmatory",
                        stage_name="validation",
                        env_completeness="complete",
                        **attrs,
                    )
                    for rid, attrs in rows.items()
                },
            )
        return grade_parity_record(
            decl, parity_store=store, catalog_dir=cat, track_run=False
        ).result

    def test_run_cited_by_counted_cell_with_unknown_hash_counts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = self._graded(
            tmp_path,
            monkeypatch,
            {
                "r-ev-1": {
                    "git_hash": "unknown",
                    "git_dirty": False,
                    "git_provenance_source": "unverified-env",
                }
            },
        )
        entry = result["evidence_runs"][0]
        assert entry["run_id"] == "r-ev-1"
        assert entry["cited_by_counted_cell"] is True
        assert entry["git_hash"] == "unknown"
        assert entry["git_provenance_source"] == "unverified-env"
        assert result["cell_counts"]["dirty_runs"] == 1
        assert result["dirty_evidence_run_ids"] == ["r-ev-1"]

    def test_run_cited_by_counted_cell_with_missing_row_counts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The catalog has no row for the cited run: it has no recorded git state, and the badge cannot say
        # the tree was clean when nothing recorded it, so it counts (spec §3.11.2).
        result = self._graded(tmp_path, monkeypatch, rows={})
        entry = result["evidence_runs"][0]
        assert entry["cited_by_counted_cell"] is True
        assert entry["git_hash"] is None
        assert entry["git_provenance_source"] is None
        assert result["cell_counts"]["dirty_runs"] == 1

    def test_clean_cited_run_is_not_counted_and_records_git_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = self._graded(
            tmp_path,
            monkeypatch,
            {"r-ev-1": {"git_hash": "0" * 40, "git_dirty": False, "git_provenance_source": "git"}},
        )
        entry = result["evidence_runs"][0]
        assert entry["git_hash"] == "0" * 40
        assert entry["git_provenance_source"] == "git"
        assert entry["git_dirty"] is False
        assert result["cell_counts"]["dirty_runs"] == 0
        assert result["dirty_evidence_run_ids"] == []

    def test_env_blob_sha256_and_git_group_status_from_store_and_inline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.env_capture import canonical_json
        from bathos.parity.store import ParityStore

        # 1. Clean env blob stored in ParityStore -> real env_blob_sha256 populated, git_group_status="captured", dirty_runs=0
        sub_clean = tmp_path / "clean_blob"
        sub_clean.mkdir()
        clean_blob = {
            "schema": "bathos.env_blob/1",
            "git": {"status": "captured", "commit": {"status": "captured", "value": "0" * 40}},
        }
        clean_bytes = canonical_json(clean_blob)
        clean_sha = hashlib.sha256(clean_bytes).hexdigest()

        helper = TestRing1FindingsWeightsAndDirtyRuns()
        _rc, store_c, cat_c, decl_c, _dc = helper._setup_repo_with_run(sub_clean, git_dirty=False)
        ParityStore(store_c).put_bytes(clean_bytes)
        declare_parity_record(decl_c, parity_store=store_c)
        from types import SimpleNamespace

        monkeypatch.setattr(
            "bathos.parity.grader._load_runs_by_id",
            lambda _cat, _rids: {
                "r-ev-1": SimpleNamespace(
                    id="r-ev-1",
                    project_slug="demo",
                    status="completed",
                    outcome="pass",
                    timestamp=_after_declare_iso(),
                    declaration_blob_sha256=_sha_file(decl_c),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    git_hash="0" * 40,
                    git_dirty=False,
                    git_provenance_source="git",
                    env_blob_sha256=clean_sha,
                    env_blob_inline=None,
                )
            },
        )
        res_clean = grade_parity_record(
            decl_c, parity_store=store_c, catalog_dir=cat_c, track_run=False
        ).result
        entry_clean = res_clean["evidence_runs"][0]
        assert entry_clean["env_blob_sha256"] == clean_sha
        assert entry_clean["git_group_status"] == "captured"
        assert res_clean["cell_counts"]["dirty_runs"] == 0
        assert res_clean["dirty_evidence_run_ids"] == []

        # 2. Negative control: failed:<reason> git group in env_blob_inline counts as dirty even when git_dirty=False & 40-hex sha
        sub_fail = tmp_path / "failed_git_blob"
        sub_fail.mkdir()
        failed_blob = {
            "schema": "bathos.env_blob/1",
            "git": {
                "status": "failed:not_a_repo",
                "commit": {"status": "failed:not_a_repo", "value": None},
            },
        }
        failed_bytes = canonical_json(failed_blob)
        failed_sha = hashlib.sha256(failed_bytes).hexdigest()
        _rf, store_f, cat_f, decl_f, _df = helper._setup_repo_with_run(sub_fail, git_dirty=False)
        declare_parity_record(decl_f, parity_store=store_f)
        monkeypatch.setattr(
            "bathos.parity.grader._load_runs_by_id",
            lambda _cat, _rids: {
                "r-ev-1": SimpleNamespace(
                    id="r-ev-1",
                    project_slug="demo",
                    status="completed",
                    outcome="pass",
                    timestamp=_after_declare_iso(),
                    declaration_blob_sha256=_sha_file(decl_f),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                    git_hash="0" * 40,
                    git_dirty=False,
                    git_provenance_source="git",
                    env_blob_sha256=failed_sha,
                    env_blob_inline=failed_bytes.decode("ascii"),
                )
            },
        )
        res_fail = grade_parity_record(
            decl_f, parity_store=store_f, catalog_dir=cat_f, track_run=False
        ).result
        entry_fail = res_fail["evidence_runs"][0]
        assert entry_fail["env_blob_sha256"] == failed_sha
        assert entry_fail["git_group_status"] == "failed:not_a_repo"
        assert res_fail["cell_counts"]["dirty_runs"] == 1
        assert res_fail["dirty_evidence_run_ids"] == ["r-ev-1"]

    def test_superseded_dirty_run_on_counted_cell_active_on_smoke_cell_not_counted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.compact import compact
        from bathos.supersession import add_supersession_edge

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)

        raw = (
            render_test_declaration("sup-smoke-v1", impl_name="demo")
            .replace(
                'kind = "sealed_dump"\n'
                'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
                'kind = "upstream_live"\n'
                'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
            )
            .replace('axis_value = { input = "example" }', 'axis_value = { input = "counted" }')
        )
        base_decl = tomllib.loads(raw)
        c0 = base_decl["cell_plan"][0]
        raw_split = raw + (
            "\n[[cell_plan]]\n"
            f'use_id = "{c0["use_id"]}"\n'
            f'component_id = "{c0["component_id"]}"\n'
            "knob_setting = {}\n"
            'axis_value = { input = "smoke" }\n'
            'data_tier = "smoke"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            f'tolerance_id = "{c0["tolerance_id"]}"\n'
        )
        decl_path = repo / "sup-smoke-v1.parity.bth.toml"
        decl_path.write_text(raw_split, encoding="utf-8")
        decl = tomllib.loads(raw_split)
        monkeypatch.setattr("bathos.parity.declare._capture_git_head", lambda _d: "0" * 40)
        declare_parity_record(decl_path, parity_store=store)

        cid_prod = _cell_id_from_decl(decl, 0)
        cid_smoke = _cell_id_from_decl(decl, 1)
        decl_sha = _sha_file(decl_path)

        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=True,
                declaration_blob_sha256=decl_sha,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-dirty-smoke",
                timestamp=_after_declare(datetime(2026, 11, 24, 1, 0, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_pin_copy(store, "r-dirty-smoke")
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
                id="r-clean-prod",
                timestamp=_after_declare(datetime(2026, 11, 24, 2, 0, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_smk = np.array([1.0, 2.0], dtype=np.float32)
        for cid, rid in (
            (cid_prod, "r-dirty-smoke"),
            (cid_smoke, "r-dirty-smoke"),
            (cid_prod, "r-clean-prod"),
        ):
            write_cell_evidence(
                store=store,
                record_id="sup-smoke-v1",
                cell_id=cid,
                run_id=rid,
                ours_arrays={"scores": _o_smk},
                reference_arrays={"scores": _o_smk},
                input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
                compared_calls=matching_both_sides({"scores": _o_smk}, {"scores": _o_smk}),
            )
        compact(cat)
        add_supersession_edge(
            "run",
            "r-dirty-smoke",
            "run",
            "r-clean-prod",
            "superseded on counted cell",
            catalog_dir=cat,
        )
        res = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        ).result
        dirty_entry = next(e for e in res["evidence_runs"] if e["run_id"] == "r-dirty-smoke")
        assert dirty_entry["is_hidden"] is False
        assert dirty_entry["cited_by_counted_cell"] is False
        assert res["cell_counts"]["dirty_runs"] == 0
        assert res["dirty_evidence_run_ids"] == []


class TestPendingConversionAndPreResultsAntiBypassGate:
    _SRC_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    def test_pending_conversion_unconditionally_refused_in_grader(self, tmp_path: Path) -> None:
        from bathos.parity.grader import ParityGradeError, _verify_implementation_weights

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)

        decl_path = repo / "pending.parity.bth.toml"
        raw = render_test_declaration("demo-pending-v1", impl_name="aminx") + (
            "\n[implementation.weights]\n"
            'source_checkpoint_status = "pending_conversion"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{self._SRC_SHA}"\n'
        )
        decl_path.write_text(raw, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)

        with pytest.raises(ParityGradeError, match="pending_conversion"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

        # Even if someone constructs a dict with artifact_path + pending_conversion, _verify_implementation_weights refuses
        with pytest.raises(ParityGradeError, match="pending_conversion"):
            _verify_implementation_weights(
                declaration={
                    "implementation": {
                        "weights": {
                            "artifact_path": "data/w.bin",
                            "artifact_sha256": self._SRC_SHA,
                            "source_checkpoint_status": "pending_conversion",
                        }
                    }
                },
                decl_path=decl_path,
                manifests=[],
            )

    def test_grader_anti_bypass_gate_refuses_pre_results_amendment_after_results(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.amend import amend_parity_record
        from bathos.parity.grader import ParityGradeError

        # 1. Run starts before amended v2 ledger entry -> ParityGradeError
        repo = tmp_path / "repo1"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "store1"
        cat = tmp_path / "cat1"
        init_catalog(cat)

        decl_path = repo / "bypass.parity.bth.toml"
        raw_v1 = render_test_declaration("demo-bypass-v1", impl_name="aminx")
        decl_path.write_text(raw_v1, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store)
        decl_v1 = tomllib.loads(raw_v1)
        cid = _cell_id_from_decl(decl_v1)

        # Amend pre-results (no evidence exists yet) to create v2 with phase = "pre_results"
        amend_parity_record(
            decl_path, reason="pre-results tweak", parity_store=store, catalog_dir=cat
        )
        decl_sha_v2 = _sha_file(decl_path)

        # Now write an evidence run whose timestamp is BEFORE LEDGER_CLOCK (results_start <= v2.appended_at)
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
                id="r-before-v2",
                timestamp=LEDGER_CLOCK - timedelta(minutes=5),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        _o_by = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store,
            record_id="demo-bypass-v1",
            cell_id=cid,
            run_id="r-before-v2",
            ours_arrays={"scores": _o_by},
            reference_arrays={"scores": _o_by},
            input_sha256={"ours": ["3b7d1f9e" * 8], "reference": ["4f8e2c1a" * 8]},
            compared_calls=matching_both_sides({"scores": _o_by}, {"scores": _o_by}),
        )

        with pytest.raises(
            ParityGradeError, match="pre_results amendment cannot apply after results exist"
        ):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

        # 2. first_has_prior_runs=True with [amendment].phase="pre_results" -> ParityGradeError
        repo2 = tmp_path / "repo2"
        repo2.mkdir()
        _init_git_repo(repo2)
        (repo2 / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store2 = tmp_path / "store2"
        cat2 = tmp_path / "cat2"
        init_catalog(cat2)

        decl_path2 = repo2 / "prior.parity.bth.toml"
        raw2 = render_test_declaration("demo-prior-v1", impl_name="aminx").replace(
            "prior_runs = []", 'prior_runs = ["run_prev_1"]'
        )
        decl_path2.write_text(raw2, encoding="utf-8")
        v1_res = declare_parity_record(decl_path2, parity_store=store2)
        decl_path2.write_text(
            raw2.replace(
                'badge_min_tier = "toy"',
                f'badge_min_tier = "toy"\nsupersedes = "demo-prior-v1@{v1_res.declaration_sha256[:12]}"',
            )
            + '\n[amendment]\nphase = "pre_results"\nreason = "forged pre_results with prior_runs"\n',
            encoding="utf-8",
        )
        declare_parity_record(decl_path2, parity_store=store2)

        with pytest.raises(
            ParityGradeError, match="pre_results amendment cannot apply after results exist"
        ):
            grade_parity_record(decl_path2, parity_store=store2, catalog_dir=cat2, track_run=False)


def _pool_decision_identity(arr: Any) -> Any:
    return arr


_FAILING_RNG_WITNESS = {
    "rng_streams": {
        "passed": False,
        "status": "fail",
        "reason": "STREAM_UNUSED",
        "sites": [
            {"site_id": "noise", "cursor": 1, "length": 4, "overflow": False, "status": "unused"}
        ],
        "c_rng0": {
            "passed": True,
            "reason": None,
            "random_primitives": [],
            "generator_constructions": [],
        },
    }
}
_FAILING_CNP_WITNESS = {
    "c_np": {
        "status": "failed",
        "passed": False,
        "reason": "c_np_failed",
        "off_1_sha256": "a" * 64,
        "off_2_sha256": "a" * 64,
        "on_sha256": "b" * 64,
    }
}


def _rewrite_decl_for_pooling(
    raw: str,
    *,
    record_id: str,
    kind: str,
    black_box: bool = False,
    custom_metric_impl: str | None = None,
    ref_implementation: bool = False,
) -> str:
    text = raw.replace("demo-record-v1", record_id)
    if black_box:
        text = text.replace('instrumentation = "instrumented"', 'instrumentation = "black_box"')
        start = text.find("[[component]]")
        end = text.find("[[use]]")
        if start != -1 and end != -1 and start < end:
            text = text[:start] + text[end:]
    if ref_implementation:
        text = text.replace(
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
            'kind = "reference_implementation"\n'
            'identity = { repo = "https://github.com/bathos-tests/ref-impl", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f", entrypoint = "ref_pkg:run_ref" }',
        )
    if kind == "approximate":
        metric_line = (
            f'metric = {{ id = "pool_custom", impl = "{custom_metric_impl}" }}'
            if custom_metric_impl
            else 'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }'
        )
        text = text.replace(
            'parity_kind = "within_tolerance"\n'
            'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
            'parity_kind = "approximate"\n'
            f"{metric_line}\n"
            'quality_metric = "max_abs_diff"\n'
            "quality_budget = 1e-4\n"
            'gained_quantity = "latency"\n'
            'gained_measurement = "ms"',
        )
    elif kind == "behavioural":
        text = text.replace(
            'parity_kind = "within_tolerance"\n'
            'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
            'parity_kind = "behavioural"\n'
            'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
            'decision_function = "bathos.parity.decisions:identity"\n'
            "threshold = 1.0\n"
            "min_n = 1",
        )
        text = text.replace('pooling_rule = "all_runs"', 'pooling_rule = "per_input"')
    return text


def _seed_two_matching_runs(
    *,
    store: ParityStore,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    witnesses: dict[str, Any],
    per_input: bool = False,
    corpus_sha256: str | None = None,
) -> None:
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    inp = "a" * 64
    for idx, run_id in enumerate(("r-pool-a", "r-pool-b")):
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id=run_id,
                timestamp=_after_declare(datetime(2026, 11, 24, 10, idx, 0, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        compared = matching_both_sides({"scores": arr}, {"scores": arr.copy()})
        kwargs: dict[str, Any] = {
            "store": store,
            "record_id": record_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "input_sha256": {"ours": [inp], "reference": [inp]},
            "compared_calls": compared,
            "witnesses": witnesses,
        }
        if per_input:
            kwargs["per_input"] = {
                inp: {
                    "ours": {"status": "accepted", "arrays": {"scores": arr}},
                    "reference": {"status": "accepted", "arrays": {"scores": arr.copy()}},
                }
            }
            kwargs["corpus_sha256"] = corpus_sha256
            for call in compared:
                call["input_sha256"] = inp
        else:
            kwargs["ours_arrays"] = {"scores": arr}
            kwargs["reference_arrays"] = {"scores": arr.copy()}
        write_cell_evidence(**kwargs)


_REFERENCE_RAN_WITNESS = {
    "g24_dispatch": {"dispatch_count": 1, "delegated_to_reference": True, "passed": False}
}


@pytest.mark.parametrize(
    ("path_name", "flag", "witnesses", "ref_implementation"),
    [
        ("custom", "rng_check_failed", _FAILING_RNG_WITNESS, False),
        ("custom", "c_np_failed", _FAILING_CNP_WITNESS, False),
        ("custom", "own_path_not_shown", _REFERENCE_RAN_WITNESS, True),
        ("builtin", "rng_check_failed", _FAILING_RNG_WITNESS, False),
        ("builtin", "c_np_failed", _FAILING_CNP_WITNESS, False),
        ("builtin", "own_path_not_shown", _REFERENCE_RAN_WITNESS, True),
        ("behavioural", "rng_check_failed", _FAILING_RNG_WITNESS, False),
        ("behavioural", "c_np_failed", _FAILING_CNP_WITNESS, False),
        ("behavioural", "own_path_not_shown", _REFERENCE_RAN_WITNESS, True),
    ],
)
def test_pooling_does_not_overwrite_g13_g14_g24_failures(
    tmp_path: Path,
    path_name: str,
    flag: str,
    witnesses: dict[str, Any],
    ref_implementation: bool,
) -> None:
    """Pooled agreeing runs must keep G13/G14/G24 failures instead of rewriting the cell to pass."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = f"pool-{path_name}-{flag.replace('_', '-')}-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    custom_impl = None
    if path_name == "custom":
        metrics_dir = repo / "metrics"
        metrics_dir.mkdir()
        plugin = metrics_dir / "pool_metric.py"
        plugin.write_text(
            "import numpy as np\n"
            "def pool_max_abs(ours, ref, **_kw):\n"
            "    diffs = [np.max(np.abs(np.asarray(ours[k], dtype=np.float64) - np.asarray(ref[k], dtype=np.float64))) for k in sorted(ours)]\n"
            "    val = float(max(diffs) if diffs else 0.0)\n"
            "    return {'value': val, 'max_abs_diff': val}\n",
            encoding="utf-8",
        )
        plugin_sha = hashlib.sha256(plugin.read_bytes()).hexdigest()
        custom_impl = f"file:metrics/pool_metric.py:pool_max_abs@{plugin_sha}"
    kind = "behavioural" if path_name == "behavioural" else "approximate"
    raw = _rewrite_decl_for_pooling(
        raw,
        record_id=record_id,
        kind=kind,
        custom_metric_impl=custom_impl,
        ref_implementation=ref_implementation,
    )
    decl_path = repo / "pool.parity.bth.toml"
    corpus_sha = None
    if path_name == "behavioural":
        from bathos.parity.corpus import store_corpus_list

        corpus_sha = store_corpus_list(ParityStore(store_dir), ["a" * 64])
        raw = raw.replace(
            'pooling_rule = "per_input"',
            f'pooling_rule = "per_input"\ncorpus_sha256 = "{corpus_sha}"',
        )
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    store = ParityStore(store_dir)
    _seed_two_matching_runs(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=record_id,
        cell_id=cid,
        witnesses=witnesses,
        per_input=(path_name == "behavioural"),
        corpus_sha256=corpus_sha,
    )
    seed_passing_nc(store, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert flag in cell["flags"]
    assert cell["verdict"] != "pass"
    if cell.get("run_verdicts"):
        assert all(
            rv["verdict"] != "pass" or flag in rv.get("flags", []) for rv in cell["run_verdicts"]
        )


def test_black_box_pooling_does_not_overwrite_rng_check_failed(tmp_path: Path) -> None:
    """Black-box records with no [[component]] still keep rng_check_failed across pooled runs."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "pool-black-box-rng-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = _rewrite_decl_for_pooling(raw, record_id=record_id, kind="approximate", black_box=True)
    decl_path = repo / "pool-bb.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    store = ParityStore(store_dir)
    _seed_two_matching_runs(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=record_id,
        cell_id=cid,
        witnesses=_FAILING_RNG_WITNESS,
    )
    seed_passing_nc(store, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert "rng_check_failed" in cell["flags"]
    assert cell["verdict"] != "pass"


def test_untrusted_decision_function_is_never_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Arbitrary unpinned decision_function must fail closed without importing attacker code."""
    marker = tmp_path / "imported.flag"
    evil_dir = tmp_path / "evil_mod"
    evil_dir.mkdir()
    (evil_dir / "evil_decision.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported', encoding='utf-8')\n"
        "def decide(x):\n"
        "    return True\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(evil_dir))

    imported: list[str] = []
    real_import = __import__("importlib").import_module

    def _guard(name: str, package: str | None = None):
        imported.append(name)
        if name == "evil_decision" or name.startswith("evil_decision."):
            raise AssertionError("untrusted decision_function was imported in-process")
        return real_import(name, package)

    monkeypatch.setattr("importlib.import_module", _guard)

    from bathos.parity.grader_kinds import resolve_decision_fn

    assert resolve_decision_fn("evil_decision:decide") is None
    assert "evil_decision" not in imported
    assert not marker.exists()

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-untrusted-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'decision_function = "evil_decision:decide"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    decl_path = repo / "evil.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    with pytest.raises(Exception):
        declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    assert not marker.exists()
    assert "evil_decision" not in imported


def test_builtin_decision_function_grades_behavioural_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-builtin-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'decision_function = "bathos.parity.decisions:identity"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    decl_path = repo / "builtin.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-builtin",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-builtin",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": arr}, {"scores": arr.copy()}),
    )
    seed_passing_nc(store_dir, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    assert graded.result["cells"][0]["verdict"] == "pass"


def test_file_pinned_decision_function_runs_in_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SHA-pinned decision_function is accepted and never imported in the grader process."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    pinned = repo / "pinned_decision.py"
    pinned.write_text(
        "import numpy as np\n"
        "def decide(x):\n"
        "    a = np.asarray(x).reshape(-1)\n"
        "    return float(a[0])\n",
        encoding="utf-8",
    )
    sha = hashlib.sha256(pinned.read_bytes()).hexdigest()
    imported: list[str] = []
    real_import = __import__("importlib").import_module

    def _guard(name: str, package: str | None = None):
        imported.append(name)
        if name in {"pinned_decision", "_bth_decision"}:
            raise AssertionError("file_pinned decision_function was imported in-process")
        return real_import(name, package)

    monkeypatch.setattr("importlib.import_module", _guard)

    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-pinned-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        f'decision_function = "file:pinned_decision.py:decide@{sha}"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    decl_path = repo / "pinned.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-pinned",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-pinned",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": arr}, {"scores": arr.copy()}),
    )
    seed_passing_nc(store_dir, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    assert graded.result["cells"][0]["verdict"] == "pass"
    assert "pinned_decision" not in imported
    assert "_bth_decision" not in imported


def test_unresolvable_file_pinned_decision_function_fails_g23_nc(tmp_path: Path) -> None:
    """An unresolvable file:-pinned decision_function must not count as G23 NC discrimination."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    pinned = repo / "pinned_decision.py"
    pinned.write_text(
        "import numpy as np\n"
        "def decide(x):\n"
        "    a = np.asarray(x).reshape(-1)\n"
        "    return float(a[0])\n",
        encoding="utf-8",
    )
    sha = hashlib.sha256(pinned.read_bytes()).hexdigest()

    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-unresolvable-nc-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        f'decision_function = "file:pinned_decision.py:decide@{sha}"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    decl_path = repo / "unresolvable.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-unresolvable",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-unresolvable",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": arr}, {"scores": arr.copy()}),
    )
    seed_passing_nc(store_dir, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))

    pinned.unlink()
    cas_blob = ParityStore(store_dir).blob_path(sha)
    if cas_blob.is_file():
        cas_blob.unlink()

    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert "use_not_discriminated" in cell["flags"]
    assert cell["verdict"] != "pass"


def test_unresolvable_file_pinned_decision_function_with_per_input_nc_fails_g23(
    tmp_path: Path,
) -> None:
    """A behavioural NC with per_input must still fail G23 when decision_function cannot resolve."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    pinned = repo / "pinned_decision.py"
    pinned.write_text(
        "import numpy as np\n"
        "def decide(x):\n"
        "    a = np.asarray(x).reshape(-1)\n"
        "    return float(a[0])\n",
        encoding="utf-8",
    )
    sha = hashlib.sha256(pinned.read_bytes()).hexdigest()

    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-unresolvable-nc-per-input-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        f'decision_function = "file:pinned_decision.py:decide@{sha}"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    decl_path = repo / "unresolvable-per-input.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-unresolvable-pi",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-unresolvable-pi",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": arr}, {"scores": arr.copy()}),
    )
    seed_passing_nc(
        store_dir,
        cat,
        record_id,
        decl["use"][0]["id"],
        decl_sha=_sha_file(decl_path),
        per_input={"a" * 64: {"agreed": False}},
    )

    pinned.unlink()
    cas_blob = ParityStore(store_dir).blob_path(sha)
    if cas_blob.is_file():
        cas_blob.unlink()

    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert "use_not_discriminated" in cell["flags"]
    assert cell["verdict"] != "pass"


def test_unresolvable_file_pinned_decision_function_with_expect_cells_per_input_fails_g23(
    tmp_path: Path,
) -> None:
    """A behavioural expect_cells NC with cell_specs[].per_input must fail G23 when decision_function cannot resolve."""
    from bathos.parity.grader_kinds import (
        check_g23_use_discrimination,
        write_negative_control_evidence,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    pinned = repo / "pinned_decision.py"
    pinned.write_text(
        "import numpy as np\n"
        "def decide(x):\n"
        "    a = np.asarray(x).reshape(-1)\n"
        "    return float(a[0])\n",
        encoding="utf-8",
    )
    sha = hashlib.sha256(pinned.read_bytes()).hexdigest()

    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "dec-unresolvable-nc-expect-cells-pi-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "behavioural"\n'
        'metric = { id = "beh", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        f'decision_function = "file:pinned_decision.py:decide@{sha}"\n'
        "threshold = 1.0\n"
        "min_n = 1",
    )
    raw = raw.replace(
        'negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27", expect = "fail" }',
        'negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27", expect = "fail", '
        'expect_cells = [{ use_id = "score-main", axis_values = [{ input = "example" }] }], '
        'expect_cells_mode = "exact", domain_scope = "agreeing_only" }',
    )
    decl_path = repo / "unresolvable-expect-cells-per-input.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    use_id = decl["use"][0]["id"]
    nc_run_id = "nc-unresolvable-expect-cells-pi"
    write_run(
        Run(
            project_slug="demo",
            command="bth run nc.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=nc_run_id,
            timestamp=datetime.now(UTC) + timedelta(minutes=2),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id=record_id,
        use_id=use_id,
        run_id=nc_run_id,
        actor={
            "kind": "agent",
            "name": "nc-runner-independent",
            "model": "claude-model-x",
            "session_id": "sess-nc",
            "dispatch_id": "dsp_0000000000000099",
            "agent_id": "agt-nc",
        },
        n_crashed=0,
        defect_location="implementation",
        cell_specs=[
            {
                "cell_id": cid,
                "per_input": {"a" * 64: {"agreed": False}},
            }
        ],
        compared_calls=[{"side": side, "outcome": "returned"} for side in ("ours", "reference")],
    )

    pinned.unlink()
    cas_blob = ParityStore(store_dir).blob_path(sha)
    if cas_blob.is_file():
        cas_blob.unlink()

    plan = decl["cell_plan"][0]
    cells = [
        {
            "cell_id": cid,
            "use_id": use_id,
            "component_id": plan["component_id"],
            "knob_setting": plan["knob_setting"],
            "axis_value": plan["axis_value"],
            "data_tier": plan["data_tier"],
            "pairing": plan["pairing"],
            "verdict": "pass",
            "flags": [],
            "achieved_kinds": ["behavioural"],
        }
    ]
    diag_out: dict[str, Any] = {}
    check_g23_use_discrimination(
        ParityStore(store_dir),
        record_id=record_id,
        cells=cells,
        uses_by_id={use_id: decl["use"][0]},
        tols_by_id={},
        terminal_run_ids={nc_run_id},
        record_root=repo,
        g23_diagnostics_out=diag_out,
    )
    cell = cells[0]
    assert "use_not_discriminated" in cell["flags"]
    assert cell["verdict"] != "pass"
    diag = diag_out[use_id]
    assert "decision_function_unresolved" in diag
    assert diag["unresolved_cell"] == cid


def _agreement_use(*, threshold: float = 0.97, metric: str = "exact_match_rate") -> dict[str, Any]:
    return {
        "id": "ss-agree",
        "parity_kind": "approximate",
        "quality_metric": metric,
        "quality_budget": threshold,
        "gained_quantity": "latency",
        "gained_measurement": "ms",
        "metric": {"id": metric, "impl": "bathos.parity.metrics:compare_bitwise"},
    }


def test_approximate_agreement_string_labels_pass_at_threshold() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind
    from bathos.parity.npy_stdlib import StringArray

    ours = StringArray.from_sequence(["H", "E", "C", "H"] * 25)  # 100 labels
    ref_vals = ["H", "E", "C", "H"] * 25
    ref_vals[0] = "C"
    ref_vals[1] = "C"  # 98/100 = 0.98
    ref = StringArray.from_sequence(ref_vals)
    result = evaluate_approximate_kind(
        use=_agreement_use(threshold=0.97),
        ours_arrays={"ss": ours},
        ref_arrays={"ss": ref},
    )
    assert result["verdict"] == "pass"
    assert result["metric_values"]["agreement"] == pytest.approx(0.98)


def test_approximate_agreement_tiny_shortfall_fails() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind

    n = 10000
    ours = np.ones(n, dtype=np.int32)
    ref = np.ones(n, dtype=np.int32)
    # 9699/10000 = 0.9699 < 0.97
    ref[:301] = 0
    result = evaluate_approximate_kind(
        use=_agreement_use(threshold=0.97, metric="agreement_rate"),
        ours_arrays={"labels": ours},
        ref_arrays={"labels": ref},
    )
    assert result["metric_values"]["agreement"] == pytest.approx(0.9699)
    assert result["verdict"] == "fail"


def test_approximate_agreement_shape_mismatch_and_empty_fail_closed() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind

    mismatch = evaluate_approximate_kind(
        use=_agreement_use(),
        ours_arrays={"ss": np.array([1, 0, 1], dtype=np.int32)},
        ref_arrays={"ss": np.array([1, 0], dtype=np.int32)},
    )
    assert mismatch["verdict"] != "pass"
    empty = evaluate_approximate_kind(
        use=_agreement_use(),
        ours_arrays={"ss": np.array([], dtype=np.int32)},
        ref_arrays={"ss": np.array([], dtype=np.int32)},
    )
    assert empty["verdict"] != "pass"


def test_numeric_approximate_still_rejects_string_arrays() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind
    from bathos.parity.npy_stdlib import StringArray
    from bathos.parity.schema import ParityValidationError

    with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
        evaluate_approximate_kind(
            use={
                "id": "num",
                "parity_kind": "approximate",
                "quality_metric": "max_abs_diff",
                "quality_budget": 1e-4,
                "gained_quantity": "latency",
                "gained_measurement": "ms",
                "metric": {
                    "id": "max_abs_diff",
                    "impl": "bathos.parity.metrics:within_tolerance@builtin",
                },
            },
            ours_arrays={"ss": StringArray.from_sequence(["H", "E"])},
            ref_arrays={"ss": StringArray.from_sequence(["H", "E"])},
        )


def test_approximate_agreement_nan_labels_fail_closed() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind

    ours = np.array([1.0, np.nan, 0.0], dtype=np.float64)
    ref = np.array([1.0, np.nan, 0.0], dtype=np.float64)
    result = evaluate_approximate_kind(
        use=_agreement_use(threshold=0.97),
        ours_arrays={"labels": ours},
        ref_arrays={"labels": ref},
    )
    assert result["verdict"] != "pass"
    reason = str(result["metric_values"].get("reason") or "")
    assert (
        "nan" in reason.lower() or "non-finite" in reason.lower() or "nonfinite" in reason.lower()
    )


def test_approximate_agreement_bool_arrays() -> None:
    from bathos.parity.grader_kinds import evaluate_approximate_kind

    ours = np.array([True, False, True], dtype=bool)
    ref = np.array([True, False, True], dtype=bool)
    passed = evaluate_approximate_kind(
        use=_agreement_use(threshold=0.97),
        ours_arrays={"flags": ours},
        ref_arrays={"flags": ref},
    )
    assert passed["verdict"] == "pass"
    assert passed["metric_values"]["agreement"] == pytest.approx(1.0)

    ref_mismatch = np.array([True, True, True], dtype=bool)
    failed = evaluate_approximate_kind(
        use=_agreement_use(threshold=0.97),
        ours_arrays={"flags": ours},
        ref_arrays={"flags": ref_mismatch},
    )
    assert failed["verdict"] == "fail"
    assert failed["metric_values"]["agreement"] == pytest.approx(2.0 / 3.0)


def _grade_agreement_ss(
    tmp_path: Path,
    *,
    record_id: str,
    ours_labels: list[str],
    ref_labels: list[str],
) -> dict[str, Any]:
    from bathos.parity.npy_stdlib import StringArray

    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "approximate"\n'
        'metric = { id = "exact_match_rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'quality_metric = "exact_match_rate"\n'
        "quality_budget = 0.97\n"
        'gained_quantity = "latency"\n'
        'gained_measurement = "ms"',
    )
    raw = raw.replace('tolerance_id = "f32-owner"\n', "")
    decl_path = repo / "ss.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    ours = StringArray.from_sequence(ours_labels)
    ref = StringArray.from_sequence(ref_labels)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-ss",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-ss",
        ours_arrays={"ss": ours},
        reference_arrays={"ss": ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"ss": ours}, {"ss": ref}),
    )
    seed_passing_nc(store_dir, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    return graded.result["cells"][0]


def test_grade_parity_record_e3_secondary_structure_agreement(tmp_path: Path) -> None:
    labels = ["H", "E", "C", "H"] * 25
    pass_ref = list(labels)
    pass_ref[0] = "C"
    pass_ref[1] = "C"  # 98/100 = 0.98
    passed = _grade_agreement_ss(
        tmp_path / "pass",
        record_id="e3-ss-pass-v1",
        ours_labels=labels,
        ref_labels=pass_ref,
    )
    assert passed["verdict"] == "pass"
    assert passed["metric_values"]["agreement"] == pytest.approx(0.98)

    fail_ref = list(labels)
    fail_ref[:4] = ["C", "C", "H", "E"]  # 96/100 = 0.96
    failed = _grade_agreement_ss(
        tmp_path / "fail",
        record_id="e3-ss-fail-v1",
        ours_labels=labels,
        ref_labels=fail_ref,
    )
    assert failed["verdict"] == "fail"
    assert failed["metric_values"]["agreement"] == pytest.approx(0.96)


def test_pooling_does_not_overwrite_degenerate_capture(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "pool-degenerate-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = _rewrite_decl_for_pooling(raw, record_id=record_id, kind="approximate")
    decl_path = repo / "pool-deg.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    store = ParityStore(store_dir)
    nan_arr = np.array([np.nan, np.nan, np.nan], dtype=np.float32)
    inp = "a" * 64
    for idx, run_id in enumerate(("r-deg-a", "r-deg-b")):
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id=run_id,
                timestamp=_after_declare(datetime(2026, 11, 24, 10, idx, 0, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_cell_evidence(
            store=store,
            record_id=record_id,
            cell_id=cid,
            run_id=run_id,
            ours_arrays={"scores": nan_arr},
            reference_arrays={"scores": nan_arr.copy()},
            input_sha256={"ours": [inp], "reference": [inp]},
            compared_calls=matching_both_sides({"scores": nan_arr}, {"scores": nan_arr.copy()}),
        )
    seed_passing_nc(store, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert "degenerate_capture" in cell["flags"]
    assert cell["verdict"] != "pass"


def test_evaluate_cell_selects_tolerance_when_tolerance_id_omitted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "tol-omit-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = raw.replace('tolerance_id = "f32-owner"\n', "")
    decl_path = repo / "tol-omit.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    assert "tolerance_id" not in decl["cell_plan"][0]
    cid = _cell_id_from_decl(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-tol",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r-tol",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": arr}, {"scores": arr.copy()}),
    )
    seed_passing_nc(store_dir, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat, track_run=False
    )
    cell = graded.result["cells"][0]
    assert cell["verdict"] == "pass"
    assert cell["tolerance_ref"] == "f32-owner"


def test_fl1870_5_withheld_replay_preserves_first_grade_inputs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    record_id = "fl1870-5-v1"
    raw = render_test_declaration(record_id).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    strict_toml = raw.replace("atol = 1e-4", "atol = 1e-6").replace("rtol = 1e-4", "rtol = 0.0")
    decl_path = repo / "fl1870.parity.bth.toml"
    decl_path.write_text(strict_toml, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store, repo_root=repo)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _cell_id_from_decl(decl)
    ours = np.array([1.001], dtype=np.float32)
    ref = np.array([1.0], dtype=np.float32)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r1",
            timestamp=LEDGER_CLOCK + timedelta(hours=1),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cid,
        run_id="r1",
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
    )
    seed_passing_nc(store, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    loose_toml = strict_toml.replace("atol = 1e-6", "atol = 1e-2")
    decl_path.write_text(loose_toml, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(hours=2))
    declare_parity_record(decl_path, parity_store=store, repo_root=repo)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r-loose-v2",
            timestamp=LEDGER_CLOCK + timedelta(hours=3),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cid,
        run_id="r-loose-v2",
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
    )
    seed_passing_nc(store, cat, record_id, decl["use"][0]["id"], decl_sha=_sha_file(decl_path))
    second = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert second.result["dual_display_result"] is not None
    stored_gi = dict(second.result["grade_inputs"])
    verified = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        track_run=False,
        verify=True,
        withheld_shas=["a" * 64],
    )
    replay_gi = verified.result["grade_inputs"]
    for key in (
        "first_drift_run_id",
        "first_drift_result_sha256",
        "first_proving_run_id",
        "first_proving_result_sha256",
        "first_nc_run_ids_by_use",
    ):
        if key in stored_gi:
            assert replay_gi.get(key) == stored_gi[key]
    assert verified.result["dual_display_result"] is not None
