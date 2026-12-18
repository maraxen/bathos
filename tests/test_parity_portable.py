"""Tests for WP58: Portable parity record export/import, tar hardening, withheld accounting, and clean-shell replay."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.judgement import (
    append_judgement,
    judgement_root,
    parse_judgement,
)
from bathos.parity.ledger import append_declaration_once, high_water_mark
from bathos.parity.pin_copy import store_pin_copy
from bathos.parity.portable import (
    PORTABLE_MANIFEST_FILENAME,
    PortableSecurityError,
    export_portable_record,
    import_portable_record,
)
from bathos.parity.report import (
    ParityReportVerifyError,
    build_parity_report,
    canonical_report_bytes,
    verify_parity_report,
)
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore, atomic_write_bytes
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import without_declared_frameworks
from tests._parity_judgements import (
    TEST_UPSTREAM_COMMIT,
    install_declare_seed,
    render_test_declaration,
)


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _run_bth_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
    clean_env: bool = False,
) -> subprocess.CompletedProcess[str]:
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    if clean_env:
        clean_home = cwd.parent / "_clean_home" if cwd else Path("/tmp")
        clean_home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(clean_home),
            "PYTHONPATH": src_dir,
        }
    else:
        env = dict(os.environ)
        env["PYTHONPATH"] = src_dir + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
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


def _init_git_repo(repo_dir: Path, slug: str = "demo-proj") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text(
        f'[project]\nslug = "{slug}"\nname = "Demo"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _make_graded_record(
    tmp_path: Path,
    *,
    num_cells: int = 2,
    dirty_run: bool = False,
    with_weights: bool = False,
    with_post_hwm: bool = False,
    record_id: str = "portable-demo-v1",
) -> dict[str, Any]:
    proj = tmp_path / "proj"
    store_dir = tmp_path / "exporter_store"
    cat_dir = tmp_path / "exporter_catalog"
    init_catalog(cat_dir)
    head = _init_git_repo(proj, slug="demo-proj")

    store = ParityStore(store_dir)
    raw_dump_bytes = _npz_bytes({"logits": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
    dump_sha = store.put_bytes(raw_dump_bytes)

    weights_sha: str | None = None
    weights_rel: str | None = None
    if with_weights:
        w_file = proj / "weights" / "model.bin"
        w_file.parent.mkdir(parents=True, exist_ok=True)
        w_bytes = b"portable-weights-payload-v1"
        w_file.write_bytes(w_bytes)
        weights_sha = hashlib.sha256(w_bytes).hexdigest()
        weights_rel = "weights/model.bin"

    decl_text = render_test_declaration(
        record_id,
        impl_name="aminx",
    )
    decl_data = tomllib.loads(without_declared_frameworks(decl_text))
    decl_data["parity"]["badge_min_tier"] = "toy"
    decl_data["reference"] = [
        {
            "id": "sealed-ref",
            "role": "comparator",
            "kind": "sealed_dump",
            "identity": {
                "dump_sha256": dump_sha,
                "producer_run_id": "run_prod_sealed",
                "upstream_commit": TEST_UPSTREAM_COMMIT,
            },
            "licence": "MIT",
        }
    ]
    base_cell = dict(decl_data["cell_plan"][0])
    decl_data["cell_plan"] = [
        {
            **base_cell,
            "knob_setting": {"cell": f"c{i}"},
            "data_tier": "toy",
            "pairing": "fixture",
        }
        for i in range(num_cells)
    ]
    if with_weights:
        assert weights_rel and weights_sha
        decl_data["implementation"]["loads_trained_parameters"] = True
        decl_data["implementation"]["weights"] = {
            "artifact_path": weights_rel,
            "artifact_sha256": weights_sha,
            "source_checkpoint_status": "rederived",
        }

    decl_path = proj / f"{record_id}.parity.bth.toml"
    decl_path.write_text(_dump_toml_dict(decl_data), encoding="utf-8")
    dec_res = declare_parity_record(decl_path, parity_store=store_dir, repo_root=proj)

    # Record an independent judgement entry in judgements/
    jdg = parse_judgement(
        {
            "id": "jdg_" + "a" * 16,
            "step": "choose_metric",
            "subject": f"{record_id}:u0",
            "choice": "max_abs_diff",
            "rationale": "Bounds worst-case elementwise error across all coordinates.",
            "alternatives": [{"option": "rmse", "why_set_aside": "averages out single outliers"}],
            "wrong_if": "single outlier coordinate diverges beyond tolerance",
            "actor": {"kind": "person", "name": "reviewer"},
            "created_at": "2026-12-06T10:00:00+00:00",
        }
    )
    append_judgement(store_dir, jdg)

    env_blob = json.dumps(
        {
            "schema": "bathos.env_blob/1",
            "groups": {
                "python": {"version": "3.13.0"},
                "accelerators": {"jax": None, "torch": None},
                "threads_precision": {},
                "git": {"status": "ok", "commit": head, "dirty": dirty_run},
            },
            "bathos": {"launcher": {"commit": head, "version": "0.19.1"}},
        },
        sort_keys=True,
    ).encode("utf-8")
    env_sha = store.put_bytes(env_blob)

    input_bytes_list: list[bytes] = []
    input_shas: list[str] = []
    cell_ids: list[str] = []
    run_ids: list[str] = []
    manifest_shas: list[str] = []
    ours_bundle_shas: list[str] = []

    for i in range(num_cells):
        cid = _cell_id(decl_data, i)
        cell_ids.append(cid)
        rid = f"run_ev_{i}"
        run_ids.append(rid)
        inp_bytes = f"input-payload-{i}".encode()
        input_bytes_list.append(inp_bytes)
        in_sha = store.put_bytes(inp_bytes)
        input_shas.append(in_sha)

        is_dirty = dirty_run and i == 0
        run = Run(
            id=rid,
            project_slug="demo-proj",
            command=f"python run_cell_{i}.py",
            argv=["python", f"run_cell_{i}.py"],
            git_hash=head,
            git_branch="main",
            git_dirty=is_dirty,
            git_provenance_source="git",
            timestamp=datetime(2026, 12, 6, 12, 0, i, tzinfo=UTC),
            duration_s=0.1,
            exit_code=0,
            status="completed",
            outcome="pass",
            epistemic_class="confirmatory",
            stage_name="validation",
            declaration_blob_sha256=dec_res.declaration_sha256,
            env_blob_sha256=env_sha,
            env_completeness="complete",
        )
        write_run(run, cat_dir)

        if is_dirty:
            store_pin_copy(
                run_id=rid,
                fields={
                    "dirty": True,
                    "snapshot_mode": "full",
                    "wip_commit": "d4e5f6a7b8c90123456789abcdef0123456789ab",
                    "wip_ref_ok": True,
                    "run_ref_ok": True,
                    "skipped_paths": [],
                    "ignored_declared_paths": [],
                    "unpinned_reason": None,
                },
                cwd=proj,
                environ={"BTH_PARITY_STORE": str(store_dir)},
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

        ours_arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        cc_records = matching_both_sides({"logits": ours_arr})
        for cc_rec in cc_records:
            if cc_rec.get("side") == "ours":
                cc_rec["code_key"] = {
                    "status": "deferred",
                    "provider": "file_hash",
                    "package": "aminx",
                }
        m_sha, manifest = write_cell_evidence(
            store=store_dir,
            record_id=record_id,
            cell_id=cid,
            run_id=rid,
            ours_arrays={"logits": ours_arr},
            input_sha256={"ours": [in_sha], "reference": [in_sha]},
            reference_dump_sha256=dump_sha,
            compared_calls=cc_records,
        )
        manifest_shas.append(m_sha)
        ours_bundle_shas.append(str(manifest["ours_bundle_sha256"]))

    seed_passing_nc(store_dir, cat_dir, record_id, str(decl_data["use"][0]["id"]))

    res = grade_parity_record(
        decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        track_run=False,
    )
    rep_path, report = build_parity_report(
        res.result_path,
        decl_path=decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
    )

    post_hwm_ledger_id: str | None = None
    post_hwm_judgement_id: str | None = None
    if with_post_hwm:
        # Append ledger and judgement entries AFTER grading to verify HWM-bounded export
        other_sha = store.put_bytes(b"post-hwm-other-decl\n")
        le = append_declaration_once(
            store_dir,
            record_id="post-hwm-other-rec",
            declaration_sha256=other_sha,
            pair_key="https://example.com/other|ref",
            payload={"record_id": "post-hwm-other-rec", "declaration_sha256": other_sha},
        )
        assert le is not None
        post_hwm_ledger_id = le.entry_id

        post_jdg = parse_judgement(
            {
                "id": "jdg_" + "f" * 16,
                "step": "choose_metric",
                "subject": "post-hwm:u0",
                "choice": "mae",
                "rationale": "Appended after grade to verify HWM slice boundary.",
                "alternatives": [{"option": "rmse", "why_set_aside": "different weighting"}],
                "wrong_if": "outlier dominates",
                "actor": {"kind": "person", "name": "later-reviewer"},
                "created_at": "2026-12-06T13:00:00+00:00",
            }
        )
        append_judgement(store_dir, post_jdg)
        post_hwm_judgement_id = high_water_mark(judgement_root(store_dir))

    return {
        "proj": proj,
        "store_dir": store_dir,
        "cat_dir": cat_dir,
        "decl_path": decl_path,
        "result_path": res.result_path,
        "report_path": rep_path,
        "report": report,
        "result": res.result,
        "record_id": record_id,
        "cell_ids": cell_ids,
        "run_ids": run_ids,
        "input_shas": input_shas,
        "ours_bundle_shas": ours_bundle_shas,
        "dump_sha": dump_sha,
        "weights_sha": weights_sha,
        "post_hwm_ledger_id": post_hwm_ledger_id,
        "post_hwm_judgement_id": post_hwm_judgement_id,
    }


def _npz_bytes(arrays: dict[str, np.ndarray]) -> bytes:
    buf = io.BytesIO()
    np.savez(buf, **arrays)
    return buf.getvalue()


def _dump_toml_dict(data: dict[str, Any]) -> str:
    """Serialize simple test declaration dict to valid TOML."""
    lines: list[str] = []
    scalars: list[tuple[str, Any]] = []
    tables: list[tuple[str, Any]] = []
    lists_of_tables: list[tuple[str, list[Any]]] = []
    for k, v in data.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            lists_of_tables.append((k, v))
        else:
            scalars.append((k, v))
    for k, v in scalars:
        lines.append(f"{k} = {_toml_val(v)}")
    for k, v in tables:
        _emit_toml_table(lines, [k], v)
    for k, arr in lists_of_tables:
        for item in arr:
            lines.append(f"\n[[{k}]]")
            _emit_toml_body(lines, [k], item)
    return "\n".join(lines) + "\n"


def _emit_toml_table(lines: list[str], prefix: list[str], tbl: dict[str, Any]) -> None:
    lines.append(f"\n[{'.'.join(prefix)}]")
    _emit_toml_body(lines, prefix, tbl)


def _emit_toml_body(lines: list[str], prefix: list[str], tbl: dict[str, Any]) -> None:
    nested: list[tuple[str, dict[str, Any]]] = []
    for k, v in tbl.items():
        if isinstance(v, dict):
            if k in (
                "identity",
                "knob_setting",
                "axis_value",
                "metric",
                "basis_evidence",
                "fallback_use",
                "frameworks",
            ):
                lines.append(f"{k} = {_toml_inline(v)}")
            else:
                nested.append((k, v))
        else:
            lines.append(f"{k} = {_toml_val(v)}")
    for k, v in nested:
        _emit_toml_table(lines, [*prefix, k], v)


def _toml_inline(d: dict[str, Any]) -> str:
    parts = [f"{k} = {_toml_val(v)}" for k, v in d.items()]
    return "{ " + ", ".join(parts) + " }"


def _toml_val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_val(x) for x in v) + "]"
    if isinstance(v, dict):
        return _toml_inline(v)
    return json.dumps(v)


def _rewrite_tar_with_mutation(
    src_tar: Path,
    dst_tar: Path,
    *,
    mutate_fn: Any,
) -> None:
    entries: list[tuple[tarfile.TarInfo, bytes]] = []
    with tarfile.open(src_tar, "r:") as tf:
        for m in tf.getmembers():
            data = tf.extractfile(m).read() if m.isreg() else b""
            entries.append((m, data))
    mutated = mutate_fn(entries)
    with tarfile.open(dst_tar, "w", format=tarfile.PAX_FORMAT) as tf:
        for info, payload in mutated:
            tf.addfile(info, io.BytesIO(payload) if info.isreg() else None)


class TestPortableRecordExportImport:
    def test_deterministic_export_and_clean_shell_import_round_trip(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2, dirty_run=True, with_post_hwm=True)
        out1 = tmp_path / "export1.tar"
        out2 = tmp_path / "export2.tar"

        exp1 = export_portable_record(
            rec["report_path"],
            out1,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
        )
        exp2 = export_portable_record(
            rec["report_path"],
            out2,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
        )
        assert exp1["tar_sha256"] == exp2["tar_sha256"]
        assert out1.read_bytes() == out2.read_bytes()

        # Verify deterministic PAX tar attributes and bounded HWM ledger/judgement slicing
        with tarfile.open(out1, "r:") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            assert names == sorted(names)
            for m in members:
                assert m.isreg()
                assert m.mtime == 0
                assert m.uid == 0
                assert m.gid == 0
                assert m.uname == ""
                assert m.gname == ""
                assert m.mode == 0o644
            assert rec["post_hwm_ledger_id"] is not None
            assert f"store/ledger/entry_{rec['post_hwm_ledger_id']}.parquet" not in names
            assert rec["post_hwm_judgement_id"] is not None
            assert (
                f"store/judgements/ledger/entry_{rec['post_hwm_judgement_id']}.parquet" not in names
            )
            assert "store/ledger/.lock" not in names
            assert "store/ledger/ledger_index.json" not in names

            p_manifest = json.loads(
                tf.extractfile(PORTABLE_MANIFEST_FILENAME).read().decode("utf-8")
            )
            assert p_manifest["bundle_sha256"] == rec["report"]["bundle_sha256"]
            assert p_manifest["project_slug"] == "demo-proj"
            assert all(r["source"] == "exporter_statement" for r in p_manifest["run_records"])

        # Clean-shell CLI import into an empty store with NO .bth.toml and NO catalog
        clean_cwd = tmp_path / "clean_shell"
        clean_cwd.mkdir()
        clean_store = tmp_path / "importer_store"
        clean_out = tmp_path / "imported_record"
        proc = _run_bth_cli(
            "parity",
            "import",
            str(out1),
            "--parity-store",
            str(clean_store),
            "--out-dir",
            str(clean_out),
            cwd=clean_cwd,
            clean_env=True,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert "replayed from stored arrays; runs not re-executed" in proc.stdout
        assert "exporter's statement" in proc.stdout
        assert "exporter's" in proc.stdout
        assert "VERIFIED (environment differs:" in proc.stdout
        assert rec["report"]["badge"]["t0"] in proc.stdout
        assert rec["report"]["badge"]["t1"] in proc.stdout
        assert "withheld=0" in proc.stdout
        # Import must never create a catalog or evidence runs (telemetry logs live separately)
        assert not (clean_cwd / ".bth").exists()
        assert not (tmp_path / "_clean_home" / ".bth" / "catalog" / "bathos.db").exists()
        assert not (tmp_path / "_clean_home" / ".bth" / "catalog" / "index.db").exists()
        assert not (tmp_path / "_clean_home" / ".bth" / "catalog" / "runs").exists()
        assert not (clean_store / "catalog").exists()

    def test_export_refuses_when_verify_fails(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        rep = json.loads(rec["report_path"].read_text(encoding="utf-8"))
        rep["badge"]["t0"] = "TAMPERED"
        rec["report_path"].write_text(json.dumps(rep), encoding="utf-8")

        out_tar = tmp_path / "should_not_exist.tar"
        with pytest.raises(ParityReportVerifyError):
            export_portable_record(
                rec["report_path"],
                out_tar,
                parity_store=rec["store_dir"],
                catalog_dir=rec["cat_dir"],
            )
        assert not out_tar.exists()

    def test_nc_tampered_member_rejected_and_store_untouched(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        good_tar = tmp_path / "good.tar"
        export_portable_record(
            rec["report_path"], good_tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
        )

        tampered_tar = tmp_path / "tampered.tar"
        target_member = f"record/{rec['result_path'].name}"

        def _corrupt(
            entries: list[tuple[tarfile.TarInfo, bytes]],
        ) -> list[tuple[tarfile.TarInfo, bytes]]:
            out = []
            for info, data in entries:
                if info.name == target_member:
                    data = data[:-2] + b"X\n"
                    info.size = len(data)
                out.append((info, data))
            return out

        _rewrite_tar_with_mutation(good_tar, tampered_tar, mutate_fn=_corrupt)
        clean_store = tmp_path / "untouched_store"
        with pytest.raises(PortableSecurityError, match=target_member):
            import_portable_record(tampered_tar, parity_store=clean_store)
        assert not clean_store.exists()

    def test_nc_undeclared_tar_member_rejected_and_store_untouched(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        good_tar = tmp_path / "good.tar"
        export_portable_record(
            rec["report_path"], good_tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
        )

        extra_tar = tmp_path / "extra.tar"

        def _add_extra(
            entries: list[tuple[tarfile.TarInfo, bytes]],
        ) -> list[tuple[tarfile.TarInfo, bytes]]:
            ti = tarfile.TarInfo(name="store/sneaky/extra.txt")
            payload = b"sneaky"
            ti.size = len(payload)
            ti.type = tarfile.REGTYPE
            return [*entries, (ti, payload)]

        _rewrite_tar_with_mutation(good_tar, extra_tar, mutate_fn=_add_extra)
        clean_store = tmp_path / "untouched_store"
        with pytest.raises(PortableSecurityError, match="Undeclared tar member"):
            import_portable_record(extra_tar, parity_store=clean_store)
        assert not clean_store.exists()

    @pytest.mark.parametrize(
        "attack",
        [
            "symlink",
            "hardlink",
            "dir",
            "fifo",
            "traversal",
            "absolute",
            "backslash",
            "nul",
            "duplicate",
            "pax_override",
        ],
    )
    def test_nc_tar_hardening_rejects_malicious_members(self, tmp_path: Path, attack: str) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        good_tar = tmp_path / "good.tar"
        export_portable_record(
            rec["report_path"], good_tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
        )
        bad_tar = tmp_path / f"bad_{attack}.tar"

        if attack == "pax_override":
            # Craft raw tar with PAX header path differing from header name
            with tarfile.open(bad_tar, "w", format=tarfile.PAX_FORMAT) as tf:
                ti = tarfile.TarInfo(name="safe.txt")
                ti.size = 2
                ti.pax_headers = {"path": "../evil.txt"}
                tf.addfile(ti, io.BytesIO(b"hi"))
        else:

            def _mutate(
                entries: list[tuple[tarfile.TarInfo, bytes]],
            ) -> list[tuple[tarfile.TarInfo, bytes]]:
                if attack == "duplicate":
                    first_info, first_data = entries[0]
                    dup = tarfile.TarInfo(name=first_info.name)
                    dup.size = len(first_data)
                    dup.type = tarfile.REGTYPE
                    return [*entries, (dup, first_data)]
                ti = tarfile.TarInfo(name="evil")
                if attack == "symlink":
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = "/etc/passwd"
                    return [(ti, b"")]
                if attack == "hardlink":
                    ti.type = tarfile.LNKTYPE
                    ti.linkname = "portable_manifest.json"
                    return [(ti, b"")]
                if attack == "dir":
                    ti.type = tarfile.DIRTYPE
                    ti.name = "store"
                    return [(ti, b"")]
                if attack == "fifo":
                    ti.type = tarfile.FIFOTYPE
                    return [(ti, b"")]
                if attack == "traversal":
                    ti.name = "store/../../escape"
                elif attack == "absolute":
                    ti.name = "/tmp/abs_escape"
                elif attack == "backslash":
                    ti.name = "store\\aa\\bb"
                elif attack == "nul":
                    ti.name = "store/bad\x00name"
                ti.type = tarfile.REGTYPE
                ti.size = 2
                return [(ti, b"ok")]

            _rewrite_tar_with_mutation(good_tar, bad_tar, mutate_fn=_mutate)

        clean_store = tmp_path / f"untouched_{attack}"
        with pytest.raises(PortableSecurityError):
            import_portable_record(bad_tar, parity_store=clean_store)
        assert not clean_store.exists()

    def test_nc_withheld_member_verifies_chain_and_skips_only_referencing_cell(
        self, tmp_path: Path
    ) -> None:
        rec = _make_graded_record(tmp_path, num_cells=2)
        withheld_input_sha = rec["input_shas"][0]
        withheld_cell_id = rec["cell_ids"][0]
        replayed_cell_id = rec["cell_ids"][1]

        # Empty reason refused
        with pytest.raises(ValueError, match="non-empty reason"):
            export_portable_record(
                rec["report_path"],
                tmp_path / "bad_withheld.tar",
                parity_store=rec["store_dir"],
                catalog_dir=rec["cat_dir"],
                withheld_members={withheld_input_sha: "   "},
            )

        out_tar = tmp_path / "withheld.tar"
        exp = export_portable_record(
            rec["report_path"],
            out_tar,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            withheld_members={withheld_input_sha: "CC BY-NC-SA non-redistributable input"},
        )
        assert exp["withheld_members"] == 1
        assert exp["bundle_sha256"] == rec["report"]["bundle_sha256"]
        with tarfile.open(out_tar, "r:") as tf:
            names = set(tf.getnames())
            assert f"store/{withheld_input_sha[:2]}/{withheld_input_sha}" not in names

        clean_store = tmp_path / "clean_withheld_store"
        clean_out = tmp_path / "clean_withheld_out"
        imp = import_portable_record(out_tar, parity_store=clean_store, out_dir=clean_out)
        assert imp["verified"] is True
        assert imp["withheld_members"] == 1
        assert imp["skipped_cells"] == [withheld_cell_id]
        assert replayed_cell_id not in imp["skipped_cells"]
        assert "no replay claimed" in imp["replay_statement"]

        # Direct report.py status == "withheld" check: missing reason fails, non-empty reason verifies
        direct_store = ParityStore(tmp_path / "direct_withheld_store")
        # Copy all files except withheld_input_sha from clean_store
        for p in clean_store.rglob("*"):
            if p.is_file():
                rel = p.relative_to(clean_store)
                dst = direct_store.root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(p.read_bytes())
        t3_obj = json.loads(direct_store.get_bytes(rec["report"]["bundle_sha256"]).decode("utf-8"))
        for item in t3_obj["inputs"]:
            if item["sha256"] == withheld_input_sha:
                item["status"] = "withheld"
                item["reason"] = "non-redistributable"
        new_t3_bytes = canonical_report_bytes(t3_obj)
        new_bundle_sha = direct_store.put_bytes(new_t3_bytes)
        atomic_write_bytes(
            direct_store.root / "bundles" / f"{rec['record_id']}.parity.bundle.json", new_t3_bytes
        )

        rep_obj = json.loads(
            clean_out.joinpath(rec["report_path"].name).read_text(encoding="utf-8")
        )
        rep_body = {k: v for k, v in rep_obj.items() if k != "badge"}
        rep_body["bundle_sha256"] = new_bundle_sha
        from bathos.parity.badge import render_t0, render_t1

        h2 = hashlib.sha256(canonical_report_bytes(rep_body)).hexdigest()
        t1 = render_t1(rep_body, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(rep_body, h1)
        rep_obj_new = {**rep_body, "badge": {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}}
        direct_rep = rec["proj"] / "direct_withheld.parity.report.json"
        direct_res = rec["proj"] / "direct_withheld.parity.result.json"
        direct_decl = rec["proj"] / "direct_withheld.parity.bth.toml"
        direct_rep.write_bytes(canonical_report_bytes(rep_obj_new))
        direct_res.write_bytes(clean_out.joinpath(rec["result_path"].name).read_bytes())
        direct_decl.write_bytes(clean_out.joinpath(rec["decl_path"].name).read_bytes())

        res_direct = verify_parity_report(
            direct_rep,
            result_path=direct_res,
            decl_path=direct_decl,
            parity_store=direct_store.root,
            catalog_dir=rec["cat_dir"],
        )
        assert res_direct["verified"] is True
        assert res_direct["withheld_members"] == 1
        assert res_direct["skipped_cells"] == [withheld_cell_id]

        # Empty reason on status == "withheld" in T3 manifest must be refused
        for item in t3_obj["inputs"]:
            if item["sha256"] == withheld_input_sha:
                item["reason"] = "   "
        bad_t3_bytes = canonical_report_bytes(t3_obj)
        bad_bundle_sha = direct_store.put_bytes(bad_t3_bytes)
        rep_body["bundle_sha256"] = bad_bundle_sha
        h2_b = hashlib.sha256(canonical_report_bytes(rep_body)).hexdigest()
        t1_b = render_t1(rep_body, h2_b)
        h1_b = hashlib.sha256(t1_b.encode("utf-8")).hexdigest()
        t0_b = render_t0(rep_body, h1_b)
        bad_rep = rec["proj"] / "bad_withheld_reason.parity.report.json"
        bad_rep.write_bytes(
            canonical_report_bytes(
                {
                    **rep_body,
                    "badge": {"t0": t0_b, "t1": t1_b, "t1_sha256": h1_b, "t2_sha256": h2_b},
                }
            )
        )
        with pytest.raises(ParityReportVerifyError, match="missing non-empty reason"):
            verify_parity_report(
                bad_rep,
                result_path=direct_res,
                decl_path=direct_decl,
                parity_store=direct_store.root,
                catalog_dir=rec["cat_dir"],
            )

        # Tampering with a NON-withheld cell in the imported record must still fail array replay
        non_withheld_res_obj = json.loads(direct_res.read_text(encoding="utf-8"))
        for c in non_withheld_res_obj["cells"]:
            if c["cell_id"] == replayed_cell_id:
                c["verdict"] = "fail"
        tampered_res = rec["proj"] / "tampered_non_withheld.parity.result.json"
        from bathos.parity.grader import serialize_result

        tampered_res.write_bytes(serialize_result(non_withheld_res_obj))
        rep_body_t = dict(rep_body)
        rep_body_t["bundle_sha256"] = new_bundle_sha
        rep_body_t["result_sha256"] = hashlib.sha256(tampered_res.read_bytes()).hexdigest()
        h2_t = hashlib.sha256(canonical_report_bytes(rep_body_t)).hexdigest()
        t1_t = render_t1(rep_body_t, h2_t)
        h1_t = hashlib.sha256(t1_t.encode("utf-8")).hexdigest()
        t0_t = render_t0(rep_body_t, h1_t)
        tampered_rep = rec["proj"] / "tampered_non_withheld.parity.report.json"
        tampered_rep.write_bytes(
            canonical_report_bytes(
                {
                    **rep_body_t,
                    "badge": {"t0": t0_t, "t1": t1_t, "t1_sha256": h1_t, "t2_sha256": h2_t},
                }
            )
        )
        with pytest.raises(Exception):
            verify_parity_report(
                tampered_rep,
                result_path=tampered_res,
                decl_path=direct_decl,
                parity_store=direct_store.root,
                catalog_dir=rec["cat_dir"],
            )

    def test_weights_omitted_by_default_and_included_with_flag(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1, with_weights=True)
        tar_default = tmp_path / "weights_omitted.tar"
        exp_default = export_portable_record(
            rec["report_path"],
            tar_default,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
        )
        assert exp_default["weights_included"] is False
        with tarfile.open(tar_default, "r:") as tf:
            assert not any(n.startswith("weights/") for n in tf.getnames())
            pm = json.loads(tf.extractfile(PORTABLE_MANIFEST_FILENAME).read().decode("utf-8"))
            assert pm["weights"]["metadata"]["artifact_sha256"] == rec["weights_sha"]

        imp_default = import_portable_record(
            tar_default,
            parity_store=tmp_path / "store_no_weights",
            out_dir=tmp_path / "out_no_weights",
        )
        assert imp_default["verified"] is True
        assert imp_default["weights_included"] is False
        assert any("weights" in u for u in imp_default["unrepeatable_checks"])

        tar_with = tmp_path / "weights_included.tar"
        exp_with = export_portable_record(
            rec["report_path"],
            tar_with,
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
            include_weights=True,
        )
        assert exp_with["weights_included"] is True
        with tarfile.open(tar_with, "r:") as tf:
            assert "weights/model.bin" in tf.getnames()

        imp_with = import_portable_record(
            tar_with,
            parity_store=tmp_path / "store_with_weights",
            out_dir=tmp_path / "out_with_weights",
        )
        assert imp_with["verified"] is True
        assert imp_with["weights_included"] is True

    def test_nc_numpy_version_difference_exits_zero_with_env_differs(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1)
        # Re-stamp recorded result/report as if graded under numpy 0.0.1-exporter
        res_obj = json.loads(rec["result_path"].read_text(encoding="utf-8"))
        res_obj["grade_inputs"]["comparison_backend"]["numpy_version"] = "0.0.1-exporter"
        from bathos.parity.grader import serialize_result

        rec["result_path"].write_bytes(serialize_result(res_obj))
        # Build report using a monkeypatched metrics/backend check is unnecessary if we update report directly
        # because build_parity_report checks grade --verify (which passes with environment differs!)
        rep_path, _rep = build_parity_report(
            rec["result_path"],
            decl_path=rec["decl_path"],
            parity_store=rec["store_dir"],
            catalog_dir=rec["cat_dir"],
        )

        out_tar = tmp_path / "env_diff.tar"
        export_portable_record(
            rep_path, out_tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
        )

        clean_cwd = tmp_path / "clean_env_diff"
        clean_cwd.mkdir()
        proc = _run_bth_cli(
            "parity",
            "import",
            str(out_tar),
            "--parity-store",
            str(tmp_path / "imp_store_diff"),
            "--out-dir",
            str(tmp_path / "imp_out_diff"),
            cwd=clean_cwd,
            clean_env=True,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert (
            f"VERIFIED (environment differs: numpy {np.__version__} vs 0.0.1-exporter"
            in proc.stdout
        )

    def test_cli_export_command_end_to_end(self, tmp_path: Path) -> None:
        rec = _make_graded_record(tmp_path, num_cells=1, with_weights=True)
        cli_tar = tmp_path / "cli_export.tar"
        proc = _run_bth_cli(
            "parity",
            "export",
            str(rec["report_path"]),
            "--out",
            str(cli_tar),
            "--parity-store",
            str(rec["store_dir"]),
            "--catalog-dir",
            str(rec["cat_dir"]),
            "--include-weights",
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert "weights_included=True" in proc.stdout
        assert cli_tar.is_file()

    def test_file_pinned_decision_function_export_and_verify(self, tmp_path: Path) -> None:
        proj = tmp_path / "proj"
        store_dir = tmp_path / "exporter_store"
        cat_dir = tmp_path / "exporter_catalog"
        init_catalog(cat_dir)
        head = _init_git_repo(proj, slug="demo-proj")
        pinned = proj / "pinned_decision.py"
        pinned.write_text(
            "import numpy as np\n"
            "def decide(x):\n"
            "    a = np.asarray(x).reshape(-1)\n"
            "    return float(a[0])\n",
            encoding="utf-8",
        )
        sha = hashlib.sha256(pinned.read_bytes()).hexdigest()
        record_id = "portable-dec-v1"
        decl_text = render_test_declaration(record_id, impl_name="aminx")
        decl_data = tomllib.loads(without_declared_frameworks(decl_text))
        decl_data["parity"]["badge_min_tier"] = "toy"
        store = ParityStore(store_dir)
        ours_arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        dump_sha = store.put_bytes(_npz_bytes({"logits": ours_arr}))
        decl_data["reference"] = [
            {
                "id": "sealed-ref",
                "role": "comparator",
                "kind": "sealed_dump",
                "identity": {
                    "dump_sha256": dump_sha,
                    "producer_run_id": "run_prod_sealed",
                    "upstream_commit": TEST_UPSTREAM_COMMIT,
                },
                "licence": "MIT",
            }
        ]
        decl_data["use"][0]["parity_kind"] = "behavioural"
        decl_data["use"][0]["decision_function"] = f"file:pinned_decision.py:decide@{sha}"
        decl_data["use"][0]["threshold"] = 1.0
        decl_data["use"][0]["min_n"] = 1
        decl_data["use"][0]["metric"] = {
            "id": "beh",
            "impl": "bathos.parity.metrics:compare_bitwise",
        }
        decl_data["cell_plan"][0].pop("tolerance_id", None)
        decl_path = proj / "portable-dec.parity.bth.toml"
        decl_path.write_text(_dump_toml_dict(decl_data), encoding="utf-8")
        dec_res = declare_parity_record(decl_path, parity_store=store_dir, repo_root=proj)
        assert store.has(sha)
        env_blob = json.dumps(
            {
                "schema": "bathos.env_blob/1",
                "groups": {
                    "python": {"version": "3.13.0"},
                    "accelerators": {"jax": None, "torch": None},
                    "threads_precision": {},
                    "git": {"status": "ok", "commit": head, "dirty": False},
                },
                "bathos": {"launcher": {"commit": head, "version": "0.19.1"}},
            },
            sort_keys=True,
        ).encode("utf-8")
        env_sha = store.put_bytes(env_blob)
        cid = _cell_id(decl_data)
        in_sha = store.put_bytes(b"input-payload-0")
        write_run(
            Run(
                id="run_ev_0",
                project_slug="demo-proj",
                command="python run_cell_0.py",
                argv=["python", "run_cell_0.py"],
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
                declaration_blob_sha256=dec_res.declaration_sha256,
                env_blob_sha256=env_sha,
                env_completeness="complete",
            ),
            cat_dir,
        )
        store_loaded_files(
            run_id="run_ev_0",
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
        cc_records = matching_both_sides({"logits": ours_arr})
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
            run_id="run_ev_0",
            ours_arrays={"logits": ours_arr},
            reference_dump_sha256=dump_sha,
            input_sha256={"ours": [in_sha], "reference": [in_sha]},
            compared_calls=cc_records,
        )
        seed_passing_nc(store_dir, cat_dir, record_id, str(decl_data["use"][0]["id"]))
        res = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        declared = res.result.get("declared_metrics") or {}
        assert any(
            isinstance(info, dict) and str(info.get("sha256", "")).lower() == sha
            for info in declared.values()
        )
        agreeing = (res.result["cells"][0].get("metric_values") or {}).get("agreeing")
        assert agreeing == 1
        rep_path, _report = build_parity_report(
            res.result_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
        )
        out_tar = tmp_path / "decision.tar"
        export_portable_record(rep_path, out_tar, parity_store=store_dir, catalog_dir=cat_dir)
        with tarfile.open(out_tar, "r:") as tf:
            names = tf.getnames()
        assert any(sha in name for name in names)
        imported = import_portable_record(
            out_tar,
            parity_store=tmp_path / "importer_store",
            out_dir=tmp_path / "imported_record",
        )
        assert imported["verified"] is True
        imported_store = ParityStore(tmp_path / "importer_store")
        assert imported_store.has(sha)
