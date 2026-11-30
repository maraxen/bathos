"""Tests for WP02 (#6832): hash-chained parity ledger, store declaration index,
declare ledger append, and `bth parity audit`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos.catalog import init_catalog
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import (
    BathosErrorCode,
    ParityIndexMismatchError,
    ParityLedgerChainBrokenError,
    ParityLedgerError,
    ParityLedgerImmutableError,
)
from bathos.ledger import AppendOnlyLedger
from bathos.parity import ledger as parity_ledger
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import _count_prior_records_on_pair, grade_parity_record
from bathos.parity.index import (
    DECLARATION_INDEX_SCHEMA_VERSION,
    declaration_index_path,
    pair_identity_key,
    pair_key_str,
    read_declaration_index,
    rebuild_declaration_index,
    verify_declaration_index,
)
from bathos.parity.ledger import (
    append_parity_entry,
    delete_parity_entry,
    fold_latest_parity_entries,
    read_ledger_fragments,
    read_parity_ledger,
    refuse_in_place_mutation,
    supersede_parity_entry,
    update_parity_entry,
    verify_parity_ledger_chain,
)
from bathos.parity.schema import render_declaration_scaffold
from bathos.parity.store import ParityStore
from bathos.runlog.fold_ledgers import fold_parity_ledger
from bathos.runlog.ingest import run_ingest


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _run_bth_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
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


class TestParityLedgerAdoptionAndChain:
    def test_adopts_append_only_ledger(self) -> None:
        assert isinstance(parity_ledger._LEDGER, AppendOnlyLedger)
        assert parity_ledger._LEDGER.table_name == "parity_ledger"
        assert parity_ledger._LEDGER.pk_col == "entry_id"

    def test_append_supersede_fold_and_force_rebuild_durability(self, tmp_path: Path) -> None:
        cat = tmp_path / "catalog"
        init_catalog(cat)

        e1 = append_parity_entry(
            cat,
            entity_type="declaration",
            entity_id="rec-1",
            payload={"version": 1, "atol": 1e-4},
            entry_id="entry-1",
        )
        e2 = append_parity_entry(
            cat,
            entity_type="declaration",
            entity_id="rec-2",
            payload={"version": 1, "atol": 1e-5},
            entry_id="entry-2",
        )
        e3 = supersede_parity_entry(
            cat,
            e1.entry_id,
            payload={"version": 2, "atol": 1e-6},
            entry_id="entry-3",
        )

        assert e1.prev_hash == ""
        assert e2.prev_hash == e1.entry_hash
        assert e3.prev_hash == e2.entry_hash
        assert e3.action == "supersede"
        assert e3.supersedes_entry_id == e1.entry_id

        entries_before = read_parity_ledger(cat)
        assert [r.entry_id for r in entries_before] == ["entry-1", "entry-2", "entry-3"]
        shas_before = [(r.entry_id, r.prev_hash, r.entry_hash) for r in entries_before]

        folded = fold_latest_parity_entries(cat)
        assert set(folded.keys()) == {("declaration", "rec-1"), ("declaration", "rec-2")}
        assert folded[("declaration", "rec-1")].entry_id == "entry-3"
        assert json.loads(folded[("declaration", "rec-1")].payload_json)["version"] == 2
        assert folded[("declaration", "rec-2")].entry_id == "entry-2"

        verify_parity_ledger_chain(cat)

        # Force-rebuild warm DB from cool fragments; count & entry SHAs must remain identical
        compact(cat, force_rebuild=True)
        entries_after = read_parity_ledger(cat)
        assert len(entries_after) == len(entries_before)
        assert [(r.entry_id, r.prev_hash, r.entry_hash) for r in entries_after] == shas_before
        verify_parity_ledger_chain(cat)

    def test_high_water_mark_excludes_later_entries_and_rejects_unknown(self, tmp_path: Path) -> None:
        cat = tmp_path / "catalog"
        init_catalog(cat)

        e1 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-a", payload={"v": 1}, entry_id="hwm-1"
        )
        e2 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-b", payload={"v": 2}, entry_id="hwm-2"
        )
        _e3 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-a", payload={"v": 3}, entry_id="hwm-3"
        )

        at_e2 = read_parity_ledger(cat, high_water_mark=e2.entry_id)
        assert [r.entry_id for r in at_e2] == [e1.entry_id, e2.entry_id]

        folded_at_e2 = fold_latest_parity_entries(cat, high_water_mark=e2.entry_id)
        assert json.loads(folded_at_e2[("declaration", "rec-a")].payload_json)["v"] == 1

        with pytest.raises(ParityLedgerError, match="Unknown parity ledger high-water mark"):
            read_parity_ledger(cat, high_water_mark="nonexistent-mark")

    def test_nc_edited_middle_entry_fails_chain_and_audit_naming_entry(self, tmp_path: Path) -> None:
        cat = tmp_path / "catalog"
        init_catalog(cat)

        append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-1", payload={"v": 1}, entry_id="mid-1"
        )
        e2 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-2", payload={"v": 2}, entry_id="mid-2"
        )
        append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-3", payload={"v": 3}, entry_id="mid-3"
        )

        # Edit middle entry in warm DB
        con = duckdb.connect(str(cat / "bathos.db"))
        try:
            con.execute(
                "UPDATE parity_ledger SET payload_json = ? WHERE entry_id = ?",
                ['{"v":999}', e2.entry_id],
            )
        finally:
            con.close()

        with pytest.raises(ParityLedgerChainBrokenError) as exc_info:
            verify_parity_ledger_chain(cat)
        assert e2.entry_id in str(exc_info.value)
        assert exc_info.value.entry_id == e2.entry_id

        proc = _run_bth_cli("parity", "audit", "--catalog-dir", str(cat), "--json")
        assert proc.returncode != 0
        audit_err = json.loads(proc.stdout)
        assert audit_err["ok"] is False
        assert audit_err["error_code"] == BathosErrorCode.PARITY_LEDGER_CHAIN_BROKEN.value
        assert e2.entry_id in audit_err["error"]

    def test_nc_edited_cool_fragment_fails_chain_verification(self, tmp_path: Path) -> None:
        cat = tmp_path / "catalog"
        init_catalog(cat)

        append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-1", payload={"v": 1}, entry_id="frag-1"
        )
        e2 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-2", payload={"v": 2}, entry_id="frag-2"
        )
        append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-3", payload={"v": 3}, entry_id="frag-3"
        )

        # Tamper with cool fragment for e2 directly
        frag_path = cat / "parity_ledger" / f"parity_ledger_{e2.entry_id}.parquet"
        tampered_tbl = pa.table(
            {
                "entry_id": [e2.entry_id],
                "entity_type": [e2.entity_type],
                "entity_id": [e2.entity_id],
                "action": [e2.action],
                "payload_json": ['{"v":999}'],
                "supersedes_entry_id": pa.array([e2.supersedes_entry_id], type=pa.string()),
                "prev_hash": [e2.prev_hash],
                "entry_hash": [e2.entry_hash],
                "recorded_at": [e2.recorded_at],
            },
            schema=parity_ledger._LEDGER_FRAGMENT_SCHEMA,
        )
        pq.write_table(tampered_tbl, frag_path)

        with pytest.raises(ParityLedgerChainBrokenError) as exc_info:
            verify_parity_ledger_chain(cat)
        assert e2.entry_id in str(exc_info.value)

    def test_nc_in_place_update_or_delete_raises_immutable_error(self, tmp_path: Path) -> None:
        cat = tmp_path / "catalog"
        init_catalog(cat)
        e1 = append_parity_entry(
            cat, entity_type="declaration", entity_id="rec-1", payload={"v": 1}, entry_id="imm-1"
        )

        with pytest.raises(ParityLedgerImmutableError):
            update_parity_entry(cat, e1.entry_id, payload_json='{"v":2}')
        with pytest.raises(ParityLedgerImmutableError):
            delete_parity_entry(cat, e1.entry_id)
        with pytest.raises(ParityLedgerImmutableError):
            refuse_in_place_mutation("update", e1.entry_id)
        with pytest.raises(ParityLedgerImmutableError):
            append_parity_entry(
                cat,
                entity_type="declaration",
                entity_id="rec-1",
                payload={"v": 2},
                entry_id=e1.entry_id,
            )

    def test_log_mode_ingest_and_fold_parity_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.runlog.project_id import assign_project_id, register_main_root

        repo = tmp_path / "log_repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
        (repo / ".bth.toml").write_text('[project]\nslug = "demo-log"\n', encoding="utf-8")
        assign_project_id(repo)
        register_main_root(repo)
        monkeypatch.chdir(repo)

        cat = tmp_path / "catalog"
        cat.mkdir()
        (cat / "cutover.json").write_text('{"attempt":"test"}\n', encoding="utf-8")
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

        e1 = append_parity_entry(
            cat,
            entity_type="declaration",
            entity_id="log-rec-1",
            payload={"v": 1},
            entry_id="log-e1",
            cwd=repo,
        )
        e2 = supersede_parity_entry(
            cat,
            e1.entry_id,
            payload={"v": 2},
            entry_id="log-e2",
            cwd=repo,
        )

        run_ingest(cat)
        entries = read_parity_ledger(cat)
        assert [r.entry_id for r in entries] == [e1.entry_id, e2.entry_id]
        verify_parity_ledger_chain(cat)

        folded_ev = fold_parity_ledger(
            [
                {
                    "v": 1,
                    "eid": "ev-1",
                    "kind": "parity_ledger.recorded",
                    "entity": [e1.entry_id],
                    "ts": e1.recorded_at,
                    "data": {
                        "entry_id": e1.entry_id,
                        "entity_type": e1.entity_type,
                        "entity_id": e1.entity_id,
                        "action": e1.action,
                        "payload_json": e1.payload_json,
                        "supersedes_entry_id": e1.supersedes_entry_id,
                        "prev_hash": e1.prev_hash,
                        "entry_hash": e1.entry_hash,
                        "recorded_at": e1.recorded_at,
                    },
                }
            ]
        )
        assert folded_ev is not None
        assert folded_ev["entry_hash"] == e1.entry_hash

    def test_nc_log_mode_edited_jsonl_middle_entry_fails_chain_and_audit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.runlog.project_id import assign_project_id, register_main_root

        repo = tmp_path / "log_tamper_repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
        (repo / ".bth.toml").write_text('[project]\nslug = "demo-log-tamper"\n', encoding="utf-8")
        assign_project_id(repo)
        register_main_root(repo)
        monkeypatch.chdir(repo)

        cat = tmp_path / "catalog"
        cat.mkdir()
        (cat / "cutover.json").write_text('{"attempt":"test"}\n', encoding="utf-8")
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

        append_parity_entry(
            cat, entity_type="declaration", entity_id="r1", payload={"v": 1}, entry_id="jl-1", cwd=repo
        )
        e2 = append_parity_entry(
            cat, entity_type="declaration", entity_id="r2", payload={"v": 2}, entry_id="jl-2", cwd=repo
        )
        append_parity_entry(
            cat, entity_type="declaration", entity_id="r3", payload={"v": 3}, entry_id="jl-3", cwd=repo
        )
        run_ingest(cat)

        # Edit middle event directly inside .bth/log/*.jsonl after ingest watermark advanced
        log_files = sorted((repo / ".bth" / "log").glob("*.jsonl"))
        assert log_files
        edited = False
        for lf in log_files:
            lines = lf.read_text(encoding="utf-8").splitlines()
            new_lines = []
            for line in lines:
                obj = json.loads(line)
                if obj.get("entity") == [e2.entry_id]:
                    obj["data"]["payload_json"] = '{"v":999}'
                    edited = True
                new_lines.append(json.dumps(obj, sort_keys=True))
            lf.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        assert edited

        # Even after another run_ingest(), verify_parity_ledger_chain and bth parity audit catch it
        run_ingest(cat)
        with pytest.raises(ParityLedgerChainBrokenError) as exc_info:
            verify_parity_ledger_chain(cat)
        assert e2.entry_id in str(exc_info.value)

        proc = _run_bth_cli("parity", "audit", "--catalog-dir", str(cat), "--json", cwd=repo)
        assert proc.returncode != 0
        err = json.loads(proc.stdout)
        assert err["error_code"] == BathosErrorCode.PARITY_LEDGER_CHAIN_BROKEN.value
        assert e2.entry_id in err["error"]

    def test_concurrent_appends_and_uncompacted_or_no_ingest_chaining(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor

        # 1. Concurrent thread appends serialize with linear hash chain & zero DuckDB conflicts
        cat_conc = tmp_path / "cat_conc"
        init_catalog(cat_conc)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    append_parity_entry,
                    cat_conc,
                    entity_type="declaration",
                    entity_id=f"conc-{i}",
                    payload={"i": i},
                    entry_id=f"c-{i}",
                )
                for i in range(6)
            ]
            recs = [f.result() for f in futs]
        assert len(recs) == 6
        verified = verify_parity_ledger_chain(cat_conc)
        assert len(verified) == 6
        assert verified[0].prev_hash == ""
        for idx in range(1, len(verified)):
            assert verified[idx].prev_hash == verified[idx - 1].entry_hash

        # 2. Appending after an uncompacted cool fragment in legacy mode chains cleanly
        cat_uncomp = tmp_path / "cat_uncomp"
        init_catalog(cat_uncomp)
        a1 = append_parity_entry(
            cat_uncomp, entity_type="declaration", entity_id="u1", payload={"v": 1}, entry_id="u-1"
        )
        # Write a cool-only fragment a2 bypassing warm DB
        from bathos.parity.ledger import (
            ParityLedgerRecord,
            compute_parity_entry_hash,
            write_ledger_fragment,
        )

        rec_at_2 = "2099-01-01T00:00:00+00:00"
        h2 = compute_parity_entry_hash(
            entry_id="u-2",
            entity_type="declaration",
            entity_id="u2",
            action="append",
            payload_json='{"v":2}',
            supersedes_entry_id=None,
            prev_hash=a1.entry_hash,
            recorded_at=rec_at_2,
        )
        a2 = ParityLedgerRecord(
            entry_id="u-2",
            entity_type="declaration",
            entity_id="u2",
            action="append",
            payload_json='{"v":2}',
            supersedes_entry_id=None,
            prev_hash=a1.entry_hash,
            entry_hash=h2,
            recorded_at=rec_at_2,
        )
        write_ledger_fragment(a2, cat_uncomp)
        a3 = append_parity_entry(
            cat_uncomp, entity_type="declaration", entity_id="u3", payload={"v": 3}, entry_id="u-3"
        )
        assert a3.prev_hash == a2.entry_hash
        verify_parity_ledger_chain(cat_uncomp)

        # 3. Log mode with BTH_NO_INGEST=1 chains subsequent appends onto un-ingested runlog events
        from bathos.runlog.project_id import assign_project_id, register_main_root

        repo = tmp_path / "no_ingest_repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
        (repo / ".bth.toml").write_text('[project]\nslug = "demo-no-ingest"\n', encoding="utf-8")
        assign_project_id(repo)
        register_main_root(repo)
        monkeypatch.chdir(repo)

        cat_ni = tmp_path / "cat_no_ingest"
        cat_ni.mkdir()
        (cat_ni / "cutover.json").write_text('{"attempt":"test"}\n', encoding="utf-8")
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_ni))
        monkeypatch.setenv("BTH_NO_INGEST", "1")

        l1 = append_parity_entry(
            cat_ni, entity_type="declaration", entity_id="ni-1", payload={"v": 1}, entry_id="ni-e1", cwd=repo
        )
        l2 = append_parity_entry(
            cat_ni, entity_type="declaration", entity_id="ni-2", payload={"v": 2}, entry_id="ni-e2", cwd=repo
        )
        assert l1.prev_hash == ""
        assert l2.prev_hash == l1.entry_hash
        verify_parity_ledger_chain(cat_ni)


class TestStoreDeclarationIndexAndDeclare:
    def _make_repo_and_decl(
        self,
        root: Path,
        record_id: str,
        *,
        atol: str = "1e-4",
    ) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        if not (root / ".git").exists():
            _init_git_repo(root)
        (root / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        raw = render_declaration_scaffold(record_id).replace("atol = 1e-4", f"atol = {atol}")
        decl_path = root / f"{record_id}.parity.bth.toml"
        decl_path.write_text(raw, encoding="utf-8")
        return decl_path

    def test_declare_preserves_ring0_blob_updates_index_and_appends_ledger(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        store_dir = tmp_path / "store"
        # Deliberately do NOT initialize catalog_dir ahead of time
        cat = tmp_path / "uninitialized_catalog"

        decl_path = self._make_repo_and_decl(repo, "wp02-rec-1")
        raw_bytes = decl_path.read_bytes()

        res1 = declare_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat)
        assert res1.ledger_entry_id is not None
        assert res1.blob_path.read_bytes() == raw_bytes
        assert (store_dir / "declarations" / "wp02-rec-1" / "first.json").is_file()
        assert (store_dir / "declarations" / "wp02-rec-1" / f"{res1.declaration_sha256}.json").is_file()

        store = ParityStore(store_dir)
        idx_path = declaration_index_path(store)
        assert idx_path.is_file()
        idx_data = read_declaration_index(store, rebuild_if_missing=False)
        assert idx_data["schema_version"] == DECLARATION_INDEX_SCHEMA_VERSION

        # Second declare with updated tolerance leaves Ring 0 first.json & v1 blob unchanged,
        # appends a second ledger entry, and updates the index
        decl_path_v2 = self._make_repo_and_decl(repo, "wp02-rec-1", atol="1e-2")
        res2 = declare_parity_record(decl_path_v2, parity_store=store_dir, catalog_dir=cat)
        assert res2.ledger_entry_id is not None
        assert res2.ledger_entry_id != res1.ledger_entry_id
        assert res2.first_declaration_sha256 == res1.declaration_sha256
        assert res1.blob_path.read_bytes() == raw_bytes

        entries = read_parity_ledger(cat)
        assert [e.entry_id for e in entries] == [res1.ledger_entry_id, res2.ledger_entry_id]
        verify_parity_ledger_chain(cat)
        verify_declaration_index(store)

        # Cool fragments also recorded even though cat didn't exist initially
        assert len(read_ledger_fragments(cat)) == 2

    def test_nc_index_mismatch_fails_and_deleted_index_auto_rebuilds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        store_dir = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)

        decl1 = self._make_repo_and_decl(repo, "pair-rec-1")
        decl2 = self._make_repo_and_decl(repo, "pair-rec-2")
        declare_parity_record(decl1, parity_store=store_dir, catalog_dir=cat)
        declare_parity_record(decl2, parity_store=store_dir, catalog_dir=cat)

        store = ParityStore(store_dir)
        d1_parsed = tomllib.loads(decl1.read_text(encoding="utf-8"))
        d2_parsed = tomllib.loads(decl2.read_text(encoding="utf-8"))
        assert _count_prior_records_on_pair(store, d1_parsed, "pair-rec-1") == 1
        assert _count_prior_records_on_pair(store, d2_parsed, "pair-rec-2") == 1

        # Prove _count_prior_records_on_pair reads from index.json (spy on scan_declaration_pairs)
        import bathos.parity.index as parity_index_mod

        scan_calls = 0
        orig_scan = parity_index_mod.scan_declaration_pairs

        def _counting_scan(s: ParityStore):
            nonlocal scan_calls
            scan_calls += 1
            return orig_scan(s)

        monkeypatch.setattr(parity_index_mod, "scan_declaration_pairs", _counting_scan)
        assert _count_prior_records_on_pair(store, d1_parsed, "pair-rec-1") == 1
        assert scan_calls == 0

        # Delete index.json -> _count_prior_records_on_pair auto-rebuilds with identical counts
        idx_path = declaration_index_path(store)
        idx_path.unlink()
        assert not idx_path.exists()
        assert _count_prior_records_on_pair(store, d1_parsed, "pair-rec-1") == 1
        assert idx_path.is_file()
        assert scan_calls == 1
        verify_declaration_index(store)

        # Corrupt index count -> verify_declaration_index & `bth parity audit` fail
        pair_k = pair_key_str(pair_identity_key(d1_parsed))
        tampered = json.loads(idx_path.read_text(encoding="utf-8"))
        tampered["pairs"][pair_k].append(
            {"record_id": "phantom-rec", "declaration_sha256": "f" * 64}
        )
        idx_path.write_text(json.dumps(tampered), encoding="utf-8")

        with pytest.raises(ParityIndexMismatchError, match="count mismatch"):
            verify_declaration_index(store)

        proc_fail = _run_bth_cli(
            "parity",
            "audit",
            "--catalog-dir",
            str(cat),
            "--parity-store",
            str(store_dir),
            "--json",
        )
        assert proc_fail.returncode != 0
        err_json = json.loads(proc_fail.stdout)
        assert err_json["ok"] is False
        assert err_json["error_code"] == BathosErrorCode.PARITY_INDEX_MISMATCH.value

        # Rebuild repairs index and audit passes
        rebuild_declaration_index(store)
        proc_ok = _run_bth_cli(
            "parity",
            "audit",
            "--catalog-dir",
            str(cat),
            "--parity-store",
            str(store_dir),
            "--json",
        )
        assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
        ok_json = json.loads(proc_ok.stdout)
        assert ok_json["ok"] is True
        assert ok_json["ledger_entries"] == 2
        assert ok_json["index_verified"] is True

    def test_grade_uses_indexed_prior_records_count(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = tmp_path / "repo"
        store_dir = tmp_path / "store"
        cat = tmp_path / "catalog"
        init_catalog(cat)

        decl1 = self._make_repo_and_decl(repo, "grade-rec-1")
        decl2 = self._make_repo_and_decl(repo, "grade-rec-2")
        declare_parity_record(decl1, parity_store=store_dir, catalog_dir=cat)
        declare_parity_record(decl2, parity_store=store_dir, catalog_dir=cat)

        declaration_index_path(ParityStore(store_dir)).unlink()
        graded = grade_parity_record(
            decl1,
            parity_store=store_dir,
            catalog_dir=cat,
            as_of="2026-11-29T12:00:00Z",
            track_run=False,
        )
        assert graded.result["prior_records_on_pair"] == 1
        assert declaration_index_path(ParityStore(store_dir)).is_file()

        app(
            [
                "parity",
                "audit",
                "--catalog-dir",
                str(cat),
                "--parity-store",
                str(store_dir),
                "--json",
            ],
            exit_on_error=False,
        )
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["ledger_entries"] == 2

    def test_concurrent_declare_preserves_all_index_and_ledger_entries(
        self, tmp_path: Path
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor

        repo = tmp_path / "conc_repo"
        store_dir = tmp_path / "conc_store"
        cat = tmp_path / "conc_cat"
        init_catalog(cat)

        decls = [self._make_repo_and_decl(repo, f"conc-decl-{i}") for i in range(6)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    declare_parity_record,
                    dp,
                    parity_store=store_dir,
                    repo_root=repo,
                    catalog_dir=cat,
                )
                for dp in decls
            ]
            results = [f.result() for f in futs]

        assert len(results) == 6
        store = ParityStore(store_dir)
        idx_data = verify_declaration_index(store)
        total_indexed = sum(len(v) for v in idx_data["pairs"].values())
        assert total_indexed == 6
        verified = verify_parity_ledger_chain(cat)
        assert len(verified) == 6
