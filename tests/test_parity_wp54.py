"""Tests for WP54 (#7226): parity-store packed-unit bundles and unconditional cisternal-core[numpy] metrics."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cisternal_core.compare as cc_compare
import cisternal_core.pack as cc_pack
import numpy as np
import pytest
import tomlkit
import zstandard

from bathos.catalog import init_catalog, write_run
from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import store_loaded_files
from bathos.parity.grader import grade_parity_record, serialize_result
from bathos.parity.judgement import append_judgement, parse_judgement
from bathos.parity.metrics import (
    ArrayPayload,
    ComparisonBackend,
    ComparisonProtocolError,
    compare_association,
    compare_bitwise,
    compare_bitwise_strings,
    compare_cell,
    compare_ci_within_margin,
    compare_within_tolerance,
    get_backend_identity,
    get_comparison_backend,
    get_stats_backend_info,
)
from bathos.parity.npy_stdlib import StringArray, canonical_array_digest, encode_npz
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import (
    ALYNXR_RECORD_FILENAME,
    PACK_FILE,
    PACK_INDEX,
    SUPPORTED_UNIT_PACK_SCHEMAS,
    UNIT_RECORD_FILENAME,
    ParityBundleIntegrityError,
    ParityStore,
)
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import without_declared_frameworks
from tests._parity_judgements import (
    TEST_UPSTREAM_COMMIT,
    install_declare_seed,
    render_test_declaration,
)

FIXTURE_ALYNXR = Path(__file__).resolve().parent / "fixtures" / "alynxr_cd8e5a9"


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _init_git_repo(repo_dir: Path, *, slug: str) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\nname = "WP54"\n', encoding="utf-8")
    env = _git_env()
    subprocess.run(["git", "init"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "wp54@example.com"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(["git", "config", "user.name", "WP54 Test"], cwd=str(repo_dir), env=env, check=True)
    (repo_dir / "impl.py").write_text("def score(x):\n    return x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _dump_toml(data: dict[str, Any]) -> str:
    return tomlkit.dumps(data)


def _npy_bytes_from_ndarray(arr: np.ndarray) -> bytes:
    buf = io.BytesIO()
    np.save(buf, arr, allow_pickle=False)
    return buf.getvalue()


class TestParityStorePackedUnitBundles:
    def test_write_and_read_packed_unit_parity_and_idempotence(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        members = {
            "arrays/scores.npy": b"SCORE_DATA_V1",
            "meta.json": b'{"cell":"c0","tier":"toy"}\n',
            "nested/sub/notes.txt": b"deterministic parity member\n",
        }
        unit_dir = store.write_packed_unit("units/bundle-1", members, run_id="run_wp54_1")
        assert store.is_packed_unit("units/bundle-1") is True
        assert (unit_dir / UNIT_RECORD_FILENAME).is_file()
        assert (unit_dir / PACK_FILE).is_file()
        assert (unit_dir / PACK_INDEX).is_file()
        assert not (unit_dir / "meta.json").exists()

        info = store.verify_unit_bundle("units/bundle-1", verify_pack=True)
        assert info.layout == "packed_unit"
        assert info.storage_schema in SUPPORTED_UNIT_PACK_SCHEMAS
        assert info.n_members == 3
        assert info.members == ("arrays/scores.npy", "meta.json", "nested/sub/notes.txt")
        assert store.list_unit_members("units/bundle-1") == list(info.members)

        for rel, expected in members.items():
            assert store.read_unit_member("units/bundle-1", rel) == expected

        # Idempotent rewrite with identical content succeeds; different content refuses
        store.write_packed_unit("units/bundle-1", members, run_id="run_wp54_2")
        with pytest.raises(ParityBundleIntegrityError, match="differs from new"):
            store.write_packed_unit("units/bundle-1", {**members, "meta.json": b'{"cell":"c1"}\n'})

    def test_nc_plain_layout_unit_and_packed_copy_have_identical_digest(self, tmp_path: Path) -> None:
        """Spec WP54 NC: a plain-layout unit and its packed copy produce the exact same digest on read."""
        store = ParityStore(tmp_path / "store")
        payloads = {
            "alpha.bin": b"\x00\x01\x02\x03alpha",
            "sub/beta.json": b'{"k":[1,2,3]}\n',
        }

        def _populate(d: Path) -> None:
            for rel, raw in payloads.items():
                p = d / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)

        store.write_unit_dir("units/plain-copy", _populate)
        store.write_unit_dir("units/packed-copy", _populate)
        assert store.is_packed_unit("units/plain-copy") is False

        plain_info = store.verify_unit_bundle("units/plain-copy")
        plain_digest = store.unit_content_digest("units/plain-copy")
        assert plain_info.layout == "loose_unit"

        store.pack_unit_dir("units/packed-copy", run_id="run_pack_1")
        assert store.is_packed_unit("units/packed-copy") is True
        packed_info = store.verify_unit_bundle("units/packed-copy")
        packed_digest = store.unit_content_digest("units/packed-copy")
        assert packed_info.layout == "packed_unit"

        assert packed_digest == plain_digest
        assert store.list_unit_members("units/packed-copy") == store.list_unit_members("units/plain-copy")
        for rel, expected in payloads.items():
            assert store.read_unit_member("units/plain-copy", rel) == expected
            assert store.read_unit_member("units/packed-copy", rel) == expected

        # Also test loose unit with an unpacked unit.json record
        store.write_unit_dir("units/loose-with-record", _populate)
        cc_pack.write_unit_record(store.root / "units/loose-with-record", input_digest="a" * 64, run_id="r1")
        assert store.is_packed_unit("units/loose-with-record") is False
        assert store.unit_content_digest("units/loose-with-record") == plain_digest

    @pytest.mark.parametrize(
        "schema_name",
        ["alynxr.unit_pack/1", "xtrax.unit_pack/1", "cisternal_core.unit_pack/1"],
    )
    def test_supports_all_three_unit_pack_schemas_and_alynxr_fixture(
        self, tmp_path: Path, schema_name: str
    ) -> None:
        store = ParityStore(tmp_path / "store")
        unit_rel = f"units/schema_{schema_name.replace('.', '_').replace('/', '_')}"
        store.write_packed_unit(unit_rel, {"a.txt": b"one", "b.txt": b"two"})
        unit_path = store.root / unit_rel / UNIT_RECORD_FILENAME
        rec = json.loads(unit_path.read_text(encoding="utf-8"))
        rec["storage"]["schema"] = schema_name
        unit_path.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")

        info = store.verify_unit_bundle(unit_rel, verify_pack=True)
        assert info.storage_schema == schema_name
        assert store.read_unit_member(unit_rel, "a.txt") == b"one"
        assert store.read_unit_member(unit_rel, "b.txt") == b"two"

        if schema_name == "alynxr.unit_pack/1":
            alynxr_rel = "units/alynxr_fixture"
            shutil.copytree(FIXTURE_ALYNXR, store.root / alynxr_rel)
            assert store.is_packed_unit(alynxr_rel) is True
            ainfo = store.verify_unit_bundle(alynxr_rel, verify_pack=True)
            assert ainfo.storage_schema == "alynxr.unit_pack/1"
            assert ainfo.n_members == 3
            assert store.unit_content_digest(alynxr_rel) == ainfo.content_digest
            fasta = store.read_unit_member(alynxr_rel, "query.fasta")
            assert len(fasta) > 0

    def test_standalone_tar_and_tar_zst_dual_layout_bundles(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        members = {"x/one.bin": b"hello-tar", "two.txt": b"world-tar"}
        expected_digest = cc_pack.digest_of_members(
            {k: hashlib.sha256(v).hexdigest() for k, v in members.items()}
        )

        # 1. Plain PAX .tar bundle with loose members
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for name, data in sorted(members.items()):
                ti = tarfile.TarInfo(name=name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        tar_bytes = tar_buf.getvalue()
        (store.root / "bundles").mkdir(parents=True, exist_ok=True)
        tar_path = store.root / "bundles" / "plain.tar"
        tar_path.write_bytes(tar_bytes)
        tar_sha = hashlib.sha256(tar_bytes).hexdigest()

        info_tar = store.verify_unit_bundle(
            "bundles/plain.tar", expected_content_digest=expected_digest, expected_pack_sha256=tar_sha
        )
        assert info_tar.layout == "tar"
        assert info_tar.content_digest == expected_digest
        assert store.read_unit_member("bundles/plain.tar", "x/one.bin") == b"hello-tar"

        # 2. Standalone .tar.zst wrapping a cisternal_core.pack unit
        store.write_packed_unit("units/src_for_tar_zst", members)
        src_dir = store.root / "units" / "src_for_tar_zst"
        inner_tar = io.BytesIO()
        with tarfile.open(fileobj=inner_tar, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for p in sorted(src_dir.iterdir()):
                data = p.read_bytes()
                ti = tarfile.TarInfo(name=p.name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        cctx = zstandard.ZstdCompressor(level=3)
        zst_bytes = cctx.compress(inner_tar.getvalue())
        zst_path = store.root / "bundles" / "packed.tar.zst"
        zst_path.write_bytes(zst_bytes)

        info_zst = store.verify_unit_bundle("bundles/packed.tar.zst", expected_content_digest=expected_digest)
        assert info_zst.layout == "tar_zst"
        assert info_zst.content_digest == expected_digest
        assert info_zst.storage_schema == "alynxr.unit_pack/1"
        assert store.read_unit_member("bundles/packed.tar.zst", "two.txt") == b"world-tar"

    def test_nc_altered_pack_checksum_and_corruption_refused_fail_closed(self, tmp_path: Path) -> None:
        """Spec WP54 NC: a bundle whose pack checksum or payload is altered refuses on read."""
        store = ParityStore(tmp_path / "store")
        store.write_packed_unit("units/bad_pack_sha", {"a.bin": b"payload-a", "b.bin": b"payload-b"})
        unit_file = store.root / "units/bad_pack_sha" / UNIT_RECORD_FILENAME
        rec = json.loads(unit_file.read_text(encoding="utf-8"))
        rec["storage"]["pack_sha256"] = "0" * 64
        unit_file.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")

        for op in (
            lambda: store.verify_unit_bundle("units/bad_pack_sha", verify_pack=True),
            lambda: store.unit_content_digest("units/bad_pack_sha"),
            lambda: store.list_unit_members("units/bad_pack_sha"),
            lambda: store.read_unit_member("units/bad_pack_sha", "a.bin"),
        ):
            with pytest.raises(ParityBundleIntegrityError):
                op()

        # Corrupt a byte inside members.tar.zst
        store.write_packed_unit("units/corrupt_blob", {"a.bin": b"payload-a"})
        pack_p = store.root / "units/corrupt_blob" / PACK_FILE
        raw_pack = bytearray(pack_p.read_bytes())
        raw_pack[-5] ^= 0xFF
        pack_p.write_bytes(bytes(raw_pack))
        with pytest.raises(ParityBundleIntegrityError):
            store.read_unit_member("units/corrupt_blob", "a.bin")

        # Corrupt index_sha256
        store.write_packed_unit("units/corrupt_idx", {"a.bin": b"payload-a"})
        idx_p = store.root / "units/corrupt_idx" / PACK_INDEX
        idx_p.write_text('{"members":{}}\n', encoding="utf-8")
        with pytest.raises(ParityBundleIntegrityError):
            store.verify_unit_bundle("units/corrupt_idx")

        # Corrupt alynxr_unit.json pack_sha256
        shutil.copytree(FIXTURE_ALYNXR, store.root / "units/alynxr_bad")
        a_rec_p = store.root / "units/alynxr_bad" / ALYNXR_RECORD_FILENAME
        a_rec = json.loads(a_rec_p.read_text(encoding="utf-8"))
        a_rec["storage"]["pack_sha256"] = "f" * 64
        a_rec_p.write_text(json.dumps(a_rec), encoding="utf-8")
        with pytest.raises(ParityBundleIntegrityError):
            store.read_unit_member("units/alynxr_bad", "query.fasta")

        # Symlinked pack blob refused
        store.write_packed_unit("units/symlinked_pack", {"a.bin": b"payload-a"})
        outside = tmp_path / "outside.tar.zst"
        outside.write_bytes((store.root / "units/symlinked_pack" / PACK_FILE).read_bytes())
        (store.root / "units/symlinked_pack" / PACK_FILE).unlink()
        (store.root / "units/symlinked_pack" / PACK_FILE).symlink_to(outside)
        with pytest.raises(ParityBundleIntegrityError):
            store.verify_unit_bundle("units/symlinked_pack")

        # Corrupt standalone .tar.zst or mismatched checksum refused
        (store.root / "bundles").mkdir(exist_ok=True)
        bad_zst = store.root / "bundles/corrupt.tar.zst"
        bad_zst.write_bytes(b"not-valid-zstd-data")
        with pytest.raises(ParityBundleIntegrityError):
            store.verify_unit_bundle("bundles/corrupt.tar.zst")

        # Symlink inside .tar refused
        bad_tar_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo(name="evil_link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        (store.root / "bundles/symlink.tar").write_bytes(bad_tar_buf.getvalue())
        with pytest.raises(ParityBundleIntegrityError):
            store.verify_unit_bundle("bundles/symlink.tar")

    def test_ring0_to_4_cas_migration_reads_unchanged_and_rejects_corruption(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        s1 = store.put_bytes(b"ring0-blob-alpha")
        s2 = store.put_bytes(b"ring0-blob-beta")
        assert store.has(s1) and store.has(s2)

        pack_dir = store.pack_cas_blobs([s1, s2], pack_name="ring0_migrated", delete_loose=True)
        assert (pack_dir / PACK_FILE).is_file()
        assert not store.blob_path(s1).exists()
        assert not store.blob_path(s2).exists()

        # Dual-layout reads seamlessly after migration
        assert store.has(s1) is True
        assert store.has(s2) is True
        assert store.get_bytes(s1) == b"ring0-blob-alpha"
        assert store.get_bytes(s2) == b"ring0-blob-beta"
        assert store.resolve_prefix(s1[:12]) == s1

        # Altering pack checksum refuses get_bytes
        rec_p = pack_dir / UNIT_RECORD_FILENAME
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        rec["storage"]["pack_sha256"] = "0" * 64
        rec_p.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityBundleIntegrityError):
            store.get_bytes(s1)

    def test_error_code_registered(self) -> None:
        assert EXCEPTION_TO_CODE["ParityBundleIntegrityError"] is BathosErrorCode.CATALOG_ERROR


class TestUnconditionalComparisonBackendAndWp49Regrade:
    def test_metrics_unconditionally_uses_cisternal_core_comparison_backend(self) -> None:
        backend = get_comparison_backend()
        assert isinstance(backend, ComparisonBackend)
        assert get_stats_backend_info()["provider"] == "cisternal-core"
        assert get_backend_identity() == cc_compare.get_backend_identity()

        with pytest.raises(ModuleNotFoundError):
            import importlib

            importlib.import_module("bathos.parity._stats_fallback")

        # Direct ComparisonBackend.compare_cell execution via bathos.parity.metrics.compare_cell
        a = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        b = np.array([1.0, 2.0005, 3.0], dtype=np.float32)
        npy_a = _npy_bytes_from_ndarray(a)
        npy_b = _npy_bytes_from_ndarray(b)
        dig_a = canonical_array_digest("<f4", (3,), a.tobytes("C"))
        dig_b = canonical_array_digest("<f4", (3,), b.tobytes("C"))

        res_cell = compare_cell(
            [ArrayPayload(name="scores", canonical_digest=dig_a, npy_bytes=npy_a, dtype="<f4", shape=(3,))],
            [ArrayPayload(name="scores", canonical_digest=dig_b, npy_bytes=npy_b, dtype="<f4", shape=(3,))],
            kind="within_tolerance",
            params={"atol": 1e-3, "rtol": 0.0},
        )
        assert res_cell["all_within_tolerance"] is True
        assert res_cell["max_abs_diff"] == pytest.approx(0.0005, abs=1e-6)
        assert "achieved_kinds" not in res_cell

        # NC: backend returning achieved_kinds is rejected by protocol enforcement
        class _BadBackend:
            def backend_identity(self) -> dict[str, str]:
                return {"name": "bad"}

            def compare_cell(self, ours, ref, *, kind, params=None) -> dict[str, Any]:  # noqa: ARG002
                return {"achieved_kinds": ["within_tolerance"]}

        with pytest.raises(ComparisonProtocolError, match="achieved_kinds"):
            compare_cell([], [], kind="bitwise", backend=_BadBackend())

    def test_metrics_helpers_match_cisternal_core_backend_directly(self) -> None:
        backend = cc_compare.get_numpy_backend()
        x = np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64)
        y = np.array([1.0, 2.01, 2.99, 4.02, 5.0], dtype=np.float64)
        assert compare_bitwise(x, x).to_dict() == {
            **backend.compare_bitwise(x, x),
            "shape_ours": list(x.shape),
            "shape_ref": list(x.shape),
        }
        assert compare_within_tolerance(x, y, atol=0.05, rtol=0.0).to_dict() == backend.compare_within_tolerance(
            x, y, atol=0.05, rtol=0.0
        )
        sa = StringArray.from_sequence(["aa", "bb"])
        assert compare_bitwise_strings(sa, sa).equal is True

        assoc_b = compare_association(x, y, method="spearman", threshold=0.8)
        assoc_cc = backend.compare_association(x, y, method="spearman", threshold=0.8)
        assert assoc_b.value == assoc_cc["statistic"]
        assert assoc_b.ci_low == assoc_cc["ci_low"]

        dist_b = compare_ci_within_margin(x, y, delta=0.5, n_bootstrap=200, seed=0)
        dist_cc = backend.compare_ci_within_margin(x, y, delta=0.5, n_bootstrap=200, seed=0)
        assert dist_b.mean_diff == dist_cc["mean_diff"]
        assert dist_b.ci_low == dist_cc["ci_low"]
        assert dist_b.ci_high == dist_cc["ci_high"]

    def test_nc_wp49_fixture_regraded_through_backend_is_byte_identical_and_survives_cas_pack(
        self, tmp_path: Path
    ) -> None:
        """Spec WP54 NC: WP49 fixture results regraded through WP05d and backend are byte-identical."""
        proj = tmp_path / "proj"
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)
        head = _init_git_repo(proj, slug="wp54-demo")

        store = ParityStore(store_dir)
        ref_scores = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        ours_scores = np.array([1.0, 2.0005, 3.0, 4.0], dtype=np.float32)
        dump_bytes = encode_npz({"scores": ref_scores})
        dump_sha = store.put_bytes(dump_bytes)

        record_id = "wp54-wp49-regrade-v1"
        decl_text = render_test_declaration(record_id, impl_name="aminx")
        decl_data = tomllib.loads(without_declared_frameworks(decl_text))
        decl_data["parity"]["badge_min_tier"] = "toy"
        decl_data["reference"] = [
            {
                "id": "sealed-ref",
                "role": "comparator",
                "kind": "sealed_dump",
                "identity": {
                    "dump_sha256": dump_sha,
                    "producer_run_id": "run_prod_wp54",
                    "upstream_commit": TEST_UPSTREAM_COMMIT,
                },
                "licence": "MIT",
            }
        ]
        base_cell = dict(decl_data["cell_plan"][0])
        decl_data["cell_plan"] = [{**base_cell, "data_tier": "toy", "pairing": "fixture"}]
        decl_path = proj / f"{record_id}.parity.bth.toml"
        decl_path.write_text(_dump_toml(decl_data), encoding="utf-8")
        dec = declare_parity_record(decl_path, parity_store=store_dir, repo_root=proj)

        append_judgement(
            store_dir,
            parse_judgement(
                {
                    "id": "jdg_" + "b" * 16,
                    "step": "choose_metric",
                    "subject": f"{record_id}:u0",
                    "choice": "max_abs_diff",
                    "rationale": "Bounds worst-case coordinate error.",
                    "alternatives": [{"option": "rmse", "why_set_aside": "averages outliers"}],
                    "wrong_if": "single outlier coordinate diverges",
                    "actor": {"kind": "person", "name": "reviewer"},
                    "created_at": "2026-12-06T10:00:00+00:00",
                }
            ),
        )

        env_sha = store.put_bytes(
            json.dumps(
                {
                    "schema": "bathos.env_blob/1",
                    "groups": {
                        "python": {"version": "3.13.0"},
                        "accelerators": {"jax": None, "torch": None},
                        "threads_precision": {},
                        "git": {"status": "ok", "commit": head, "dirty": False},
                    },
                    "bathos": {"launcher": {"commit": head, "version": "0.22.0"}},
                },
                sort_keys=True,
            ).encode("utf-8")
        )
        inp_bytes = b"wp49-fixture-input"
        inp_sha = store.put_bytes(inp_bytes)
        cid = compute_cell_id(
            base_cell["component_id"],
            base_cell["use_id"],
            base_cell["knob_setting"],
            base_cell["axis_value"],
            "toy",
            "fixture",
        )
        rid = "run_wp54_ev_0"
        write_run(
            Run(
                id=rid,
                project_slug="wp54-demo",
                command="python impl.py",
                argv=["python", "impl.py"],
                git_hash=head,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="git",
                timestamp=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
                duration_s=0.1,
                exit_code=0,
                status="completed",
                outcome="pass",
                epistemic_class="confirmatory",
                stage_name="validation",
                declaration_blob_sha256=dec.declaration_sha256,
                env_blob_sha256=env_sha,
                env_completeness="complete",
            ),
            cat_dir,
        )
        store_loaded_files(
            run_id=rid,
            merged={
                "schema": "bathos.loaded_files/4",
                "code_keys": [
                    {
                        "package": "aminx",
                        "status": "ok",
                        "code_digest": "e1f2a3b4c5d67890123456789abcdef0123456789abcdef0123456789abcdef0",
                        "scope": "package",
                        "coverage": "full",
                    }
                ],
            },
            cwd=proj,
            environ={"BTH_PARITY_STORE": str(store_dir)},
        )
        cc_records = matching_both_sides({"scores": ours_scores})
        for cc_rec in cc_records:
            if cc_rec.get("side") == "ours":
                cc_rec["code_key"] = {
                    "status": "deferred",
                    "provider": "file_hash",
                    "package": "aminx",
                }
        write_cell_evidence(
            store=store_dir,
            record_id=record_id,
            cell_id=cid,
            run_id=rid,
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"scores": ours_scores},
            reference_dump_sha256=dump_sha,
            compared_calls=cc_records,
        )
        seed_passing_nc(store_dir, cat_dir, record_id, str(decl_data["use"][0]["id"]))

        fixed_as_of = "2026-12-06T12:05:00+00:00"
        g1 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=proj / "g1.parity.result.json",
            as_of=fixed_as_of,
            track_run=False,
        )
        g2 = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=proj / "g2.parity.result.json",
            as_of=fixed_as_of,
            track_run=False,
        )
        assert g1.result["grade_inputs"]["comparison_backend"] == cc_compare.get_backend_identity()
        assert serialize_result(g1.result) == serialize_result(g2.result)

        # Verify that direct ComparisonBackend.compare_cell agrees with graded cell metric
        cc_cell = compare_cell(
            [ArrayPayload(name="scores", canonical_digest=canonical_array_digest("<f4", (4,), ours_scores.tobytes("C")), npy_bytes=_npy_bytes_from_ndarray(ours_scores), dtype="<f4", shape=(4,))],
            [ArrayPayload(name="scores", canonical_digest=canonical_array_digest("<f4", (4,), ref_scores.tobytes("C")), npy_bytes=_npy_bytes_from_ndarray(ref_scores), dtype="<f4", shape=(4,))],
            kind="within_tolerance",
            params={"atol": 1e-2, "rtol": 1e-3},
        )
        assert cc_cell["all_within_tolerance"] is True

        # Pack the Ring 0-4 CAS blobs into cisternal_core.pack and verify grade --verify passes unchanged
        store.pack_cas_blobs(pack_name="wp49_migrated", delete_loose=True)
        gv = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=proj / "g1.parity.result.json",
            verify=True,
            track_run=False,
        )
        assert gv.verified is True
        assert serialize_result(gv.result) == serialize_result(g1.result)
