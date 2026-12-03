"""Tests for WP02 parity ledger hardening: audit, backfill, #3693, #3695-#3700."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tomllib
import warnings
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from bathos import mcp_auth
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import BathosErrorCode
from bathos.ledger import AppendOnlyLedger
from bathos.mcp import app as mcp_app
from bathos.mcp import mcp_parity_audit_tool, mcp_parity_ledger_backfill_tool
from bathos.parity import ledger as pl
from bathos.parity.audit import audit_parity_store, backfill_parity_ledger
from bathos.parity.declare import ParityDeclareError
from bathos.parity.grader import _count_prior_records_on_pair, _prior_records_count
from bathos.parity.judgement import append_judgement, judgement_root
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    ParityLedgerError,
    append_declaration_once,
    append_entry,
    append_registration_once,
    indexed_prior_count,
    ledger_coverage_gap,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
    verify_chain,
)
from bathos.parity.store import ParityStore, atomic_write_json
from bathos.runlog.emit import emit_event, unit_of_work
from bathos.runlog.writer import reset_writers_for_test
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _decl_data(repo: str, version: str) -> dict[str, Any]:
    return {
        "implementation": {"repo": repo},
        "reference": [{"kind": "wheel", "identity": {"package": "p", "version": version}}],
    }


def _seed_decl(
    store: Path,
    record_id: str,
    repo: str,
    version: str,
    *,
    ledgered: bool = True,
    declared_at: str | None = None,
) -> str:
    text = (
        f'[parity]\nrecord_id = "{record_id}"\n'
        f'[implementation]\nrepo = "{repo}"\n'
        f'[[reference]]\nkind = "wheel"\nidentity = {{ package = "p", version = "{version}" }}\n'
    ).encode()
    ps = ParityStore(store)
    sha = ps.put_bytes(text)
    decl_dir = store / "declarations" / record_id
    decl_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "record_id": record_id,
        "declaration_sha256": sha,
        "head_commit": "c" * 40,
    }
    if declared_at is not None:
        meta["declared_at"] = declared_at
    atomic_write_json(decl_dir / f"{sha}.json", meta)
    if not (decl_dir / "first.json").is_file():
        atomic_write_json(decl_dir / "first.json", meta)
    if ledgered:
        key = pair_key_string(pair_identity_key(tomllib.loads(text.decode("utf-8"))))
        append_declaration_once(
            store,
            record_id=record_id,
            declaration_sha256=sha,
            pair_key=key,
            payload=meta,
        )
    return sha


def _judgement_dict(jid: str = "jdg_1111000000000001") -> dict[str, Any]:
    return {
        "id": jid,
        "step": "choose_metric",
        "subject": "record:rec-a/use:u1",
        "choice": "max_abs_diff <= 1e-4",
        "rationale": "Exact parity metric bound for test coverage.",
        "alternatives": [{"option": "rtol <= 1e-2", "why_set_aside": "too loose"}],
        "wrong_if": "values diverge beyond 1e-4",
        "actor": {"kind": "agent", "name": "verifier", "dispatch_id": "dsp_0000000000000001"},
        "created_at": "2026-11-30T10:00:00+00:00",
    }


# ---------------------------------------------------------------------------
# #6832 + #3693: bth parity audit & external tail anchoring
# ---------------------------------------------------------------------------


def test_audit_clean_store_and_missing_judgement_ledger(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _seed_decl(store, "rec-a", "git@x:impl.git", "1")
    _seed_decl(store, "rec-b", "git@x:impl.git", "1")
    refresh_index(store, persist=True)

    verdict = audit_parity_store(store)
    assert verdict["ok"] is True
    assert verdict["findings"] == []
    assert verdict["ledger_chain"]["ok"] is True
    assert verdict["ledger_tail"]["entry_id"] == "000000000002"
    assert verdict["judgement_chain"]["ok"] is True
    assert verdict["judgement_tail"] == {"entry_id": None, "entry_hash": None, "entries_checked": 0}
    assert verdict["index_check"]["ok"] is True
    assert verdict["blobs_checked"] == 4  # first.json + <sha>.json for rec-a and rec-b


def test_audit_catches_external_tail_truncation_deleted_ledger_and_hash_mismatch(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _seed_decl(store, "rec-a", "git@x:impl.git", "1")
    _seed_decl(store, "rec-b", "git@x:impl.git", "1")
    refresh_index(store, persist=True)
    append_judgement(store, _judgement_dict("jdg_aaaa000000000001"))
    append_judgement(store, _judgement_dict("jdg_aaaa000000000002"))

    l_entries = read_entries(store)
    j_entries = read_entries(judgement_root(store))
    results_dir = store / "results"
    results_dir.mkdir(parents=True)
    result_anchor = results_dir / "rec-b.result.json"
    result_anchor.write_text(
        json.dumps(
            {
                "record_id": "rec-b",
                "grade_inputs": {
                    "ledger_high_water_mark": l_entries[-1].entry_id,
                    "ledger_high_water_hash": l_entries[-1].entry_hash,
                    "judgement_high_water_mark": j_entries[-1].entry_id,
                    "judgement_high_water_hash": j_entries[-1].entry_hash,
                },
            }
        ),
        encoding="utf-8",
    )

    clean = audit_parity_store(store)
    assert clean["ok"] is True
    assert clean["external_anchors_checked"] == 2

    # 1. Rewritten tail hash (valid chain internally, caught by external anchor)
    tail_entry = l_entries[-1]
    fields = {k: v for k, v in asdict(tail_entry).items() if k != "entry_hash"}
    fields["pair_key"] = '["tampered","wheel","{}"]'
    rewritten = ParityLedgerEntry(**fields, entry_hash=pl.entry_hash_of(fields))
    pl.PARITY_LEDGER.write_fragment(rewritten, store)
    assert verify_chain(store).ok is True

    hash_bad = audit_parity_store(store)
    assert hash_bad["ok"] is False
    assert any(f["code"] == "external_anchor_ledger_hash_mismatch" for f in hash_bad["findings"])

    # 2. Tail truncation (delete tail entry; remaining chain is still valid)
    (store / "ledger" / f"entry_{tail_entry.entry_id}.parquet").unlink()
    assert verify_chain(store).ok is True
    trunc_bad = audit_parity_store(store)
    assert trunc_bad["ok"] is False
    assert any(f["code"] == "external_anchor_ledger_truncated" for f in trunc_bad["findings"])

    # 3. Judgement tail truncation
    (judgement_root(store) / "ledger" / f"entry_{j_entries[-1].entry_id}.parquet").unlink()
    j_trunc = audit_parity_store(store)
    assert j_trunc["ok"] is False
    assert any(f["code"] == "external_anchor_judgement_truncated" for f in j_trunc["findings"])

    # 4. Deleted ledger directory
    shutil.rmtree(store / "ledger")
    deleted_bad = audit_parity_store(store)
    assert deleted_bad["ok"] is False
    assert any(f["code"] == "external_anchor_ledger_missing" for f in deleted_bad["findings"])


def test_audit_catches_registration_anchor_truncation(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _seed_decl(store, "rec-a", "git@x:impl.git", "1")
    _seed_decl(store, "rec-b", "git@x:impl.git", "1")
    refresh_index(store, persist=True)
    l_entries = read_entries(store)
    regs_dir = store / "registrations"
    regs_dir.mkdir(parents=True)
    atomic_write_json(
        regs_dir / "rec-b.json",
        {
            "record_id": "rec-b",
            "ledger_high_water_mark": l_entries[-1].entry_id,
            "ledger_high_water_hash": l_entries[-1].entry_hash,
        },
    )
    assert audit_parity_store(store)["ok"] is True

    (store / "ledger" / f"entry_{l_entries[-1].entry_id}.parquet").unlink()
    trunc = audit_parity_store(store)
    assert trunc["ok"] is False
    assert any(f["code"] == "external_anchor_ledger_truncated" for f in trunc["findings"])


def test_audit_cli_and_mcp_and_subgroup_nesting(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _seed_decl(store, "rec-a", "git@x:impl.git", "1")
    refresh_index(store, persist=True)

    # CLI --help verifies subgroup nesting (`parity audit` and `parity ledger backfill`)
    parity_help = runner.invoke(app, ["parity", "--help"])
    assert parity_help.exit_code == 0, parity_help.output
    assert "audit" in parity_help.output
    assert "ledger" in parity_help.output
    assert "declare" in parity_help.output

    ledger_help = runner.invoke(app, ["parity", "ledger", "--help"])
    assert ledger_help.exit_code == 0, ledger_help.output
    assert "backfill" in ledger_help.output

    # Clean audit via CLI (--json) and MCP
    cli_ok = runner.invoke(app, ["parity", "audit", "--parity-store", str(store), "--json"])
    assert cli_ok.exit_code == 0, cli_ok.output
    cli_json = json.loads(cli_ok.stdout)
    assert cli_json["ok"] is True
    assert cli_json["ledger_tail"]["entry_id"] == "000000000001"

    mcp_ok = asyncio.run(mcp_parity_audit_tool(parity_store=str(store)))
    assert mcp_ok["ok"] is True
    assert mcp_ok["error_code"] is None
    assert mcp_ok["findings"] == []

    # Corrupt blob causes CLI to exit non-zero and MCP to return ok=False with findings
    sha = read_entries(store)[0].declaration_sha256
    ParityStore(store).blob_path(sha).write_bytes(b"not valid toml [")

    cli_fail = runner.invoke(app, ["parity", "audit", "--parity-store", str(store), "--json"])
    assert cli_fail.exit_code != 0

    mcp_fail = asyncio.run(mcp_parity_audit_tool(parity_store=str(store)))
    assert mcp_fail["ok"] is False
    assert mcp_fail["findings"]
    assert any(f["code"] == "declaration_blob_corrupt" for f in mcp_fail["findings"])

    exposed_tools = {t.name for t in asyncio.run(mcp_app.list_tools())}
    assert "parity_audit" in exposed_tools
    assert "parity_ledger_backfill" in exposed_tools


# ---------------------------------------------------------------------------
# #3695: bth parity ledger backfill
# ---------------------------------------------------------------------------


def test_backfill_deterministic_order_supersedes_and_refuses_nonempty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    # Unledgered declarations (pre-WP02 state): rec-z earlier timestamp, rec-a two versions, rec-m mtime fallback
    sha_z = _seed_decl(
        store, "rec-z", "git@x:impl.git", "1", ledgered=False, declared_at="2026-01-01T00:00:00+00:00"
    )
    sha_a1 = _seed_decl(
        store, "rec-a", "git@x:impl.git", "1", ledgered=False, declared_at="2026-02-01T00:00:00+00:00"
    )
    sha_a2 = _seed_decl(
        store, "rec-a", "git@x:impl.git", "2", ledgered=False, declared_at="2026-03-01T00:00:00+00:00"
    )
    sha_m = _seed_decl(store, "rec-m", "git@y:other.git", "1", ledgered=False, declared_at=None)
    # Force mtime of rec-m's metadata far in the future so it orders last deterministically
    m_meta = store / "declarations" / "rec-m" / f"{sha_m}.json"
    future_ts = 2_000_000_000.0
    os.utime(m_meta, (future_ts, future_ts))

    res = backfill_parity_ledger(store)
    assert res.entries_appended == 4
    assert res.records_backfilled == 3
    entries = read_entries(store)
    assert [(e.record_id, e.declaration_sha256) for e in entries] == [
        ("rec-z", sha_z),
        ("rec-a", sha_a1),
        ("rec-a", sha_a2),
        ("rec-m", sha_m),
    ]
    assert entries[1].supersedes == ""
    assert entries[2].supersedes == entries[1].entry_id
    for e in entries:
        assert json.loads(e.payload)["backfilled"] is True

    assert verify_chain(store).ok is True
    assert audit_parity_store(store)["ok"] is True

    # Fail-closed when ANY ledger entries already exist
    with pytest.raises(ParityLedgerError, match="already holds"):
        backfill_parity_ledger(store)

    # CLI + MCP refusal on non-empty ledger and success on fresh store
    cli_refuse = runner.invoke(app, ["parity", "ledger", "backfill", "--parity-store", str(store)])
    assert cli_refuse.exit_code != 0

    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    token = mcp_auth.get_or_create_token()

    mcp_no_tok = asyncio.run(mcp_parity_ledger_backfill_tool(parity_store=str(store)))
    assert mcp_no_tok["ok"] is False
    assert mcp_no_tok["error_code"] == BathosErrorCode.AUTH_ERROR.value

    mcp_refuse = asyncio.run(mcp_parity_ledger_backfill_tool(parity_store=str(store), token=token))
    assert mcp_refuse["ok"] is False
    assert mcp_refuse["error_code"] == BathosErrorCode.CATALOG_ERROR.value

    store2 = tmp_path / "store2"
    _seed_decl(store2, "rec-1", "git@x:impl.git", "1", ledgered=False, declared_at="2026-01-01T00:00:00Z")
    cli_ok = runner.invoke(
        app, ["parity", "ledger", "backfill", "--parity-store", str(store2), "--json"]
    )
    assert cli_ok.exit_code == 0, cli_ok.output
    assert json.loads(cli_ok.stdout)["entries_appended"] == 1

    store3 = tmp_path / "store3"
    _seed_decl(store3, "rec-2", "git@x:impl.git", "1", ledgered=False, declared_at="2026-01-01T00:00:00Z")
    mcp_ok = asyncio.run(mcp_parity_ledger_backfill_tool(parity_store=str(store3), token=token))
    assert mcp_ok["ok"] is True
    assert mcp_ok["entries_appended"] == 1


# ---------------------------------------------------------------------------
# #3700: retry-loop duplicate re-check without advisory flock
# ---------------------------------------------------------------------------


def test_retry_loop_rechecks_duplicates_when_flock_is_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    sha = "d" * 64
    pair = pair_key_string(("git@x:impl.git", "wheel", "{}"))

    @contextmanager
    def _noop_lock(_store_root: Path | str):
        yield

    monkeypatch.setattr(pl, "ledger_lock", _noop_lock)

    # Simulate a racing writer landing the exact same (record_id, declaration_sha256)
    # right before write_fragment, forcing FileExistsError -> retry -> dedupe hit -> None.
    real_write = AppendOnlyLedger.write_fragment
    injected = {"done": False}

    def _race_decl_write(
        self: AppendOnlyLedger[Any],
        entry: ParityLedgerEntry,
        root: Path | str,
        *,
        exclusive: bool = False,
    ) -> None:
        if not injected["done"]:
            injected["done"] = True
            real_write(self, entry, root, exclusive=True)
            raise FileExistsError("simulated concurrent os.link collision")
        real_write(self, entry, root, exclusive=exclusive)

    monkeypatch.setattr(AppendOnlyLedger, "write_fragment", _race_decl_write)
    retries_before = pl.claim_retry_count()
    res = append_declaration_once(
        store,
        record_id="rec-race",
        declaration_sha256=sha,
        pair_key=pair,
        payload={"record_id": "rec-race"},
    )
    assert res is None
    assert pl.claim_retry_count() > retries_before
    assert len(read_entries(store)) == 1

    # Same duplicate-avoidance check for append_registration_once
    injected_reg = {"done": False}
    result_sha = "e" * 64

    def _race_reg_write(
        self: AppendOnlyLedger[Any],
        entry: ParityLedgerEntry,
        root: Path | str,
        *,
        exclusive: bool = False,
    ) -> None:
        if not injected_reg["done"]:
            injected_reg["done"] = True
            real_write(self, entry, root, exclusive=True)
            raise FileExistsError("simulated concurrent registration os.link collision")
        real_write(self, entry, root, exclusive=exclusive)

    monkeypatch.setattr(AppendOnlyLedger, "write_fragment", _race_reg_write)
    res_reg = append_registration_once(
        store,
        record_id="rec-race",
        declaration_sha256=sha,
        result_sha256=result_sha,
        pair_key=pair,
        payload={"record_id": "rec-race", "result_sha256": result_sha},
    )
    assert res_reg is None
    assert len(read_entries(store)) == 2


# ---------------------------------------------------------------------------
# #3696: ledger writes quota check + usage_stats counts ledger/ accurately
# ---------------------------------------------------------------------------


def test_ledger_writes_fire_quota_warning_and_usage_stats_counts_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    store_dir = tmp_path / "store"
    (proj / "pyproject.toml").write_text(
        f'[project]\nname = "quota_demo"\n[tool.bathos.parity]\nstore = "{store_dir}"\nmax_files = 1\nmax_bytes = 200\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(proj)

    # First append fits within max_files=1, second append + refresh_index exceed caps
    with warnings.catch_warnings(record=True) as caught1:
        warnings.simplefilter("always")
        append_entry(
            store_dir,
            kind=KIND_DECLARATION,
            record_id="rec-1",
            declaration_sha256="a" * 64,
            pair_key='["r","wheel","{}"]',
            payload={"record_id": "rec-1"},
        )
    # 0 + 1 <= max_files(1), though est_bytes > max_bytes(200) triggers ResourceWarning
    assert any("max_bytes" in str(w.message) for w in caught1)

    with warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        append_entry(
            store_dir,
            kind=KIND_DECLARATION,
            record_id="rec-2",
            declaration_sha256="b" * 64,
            pair_key='["r","wheel","{}"]',
            payload={"record_id": "rec-2"},
        )
        refresh_index(store_dir, persist=True)

    msgs = [str(w.message) for w in caught2]
    assert any("max_files" in m for m in msgs)
    assert any("max_bytes" in m for m in msgs)

    # Verify ParityStore.usage_stats accurately counts ledger/ fragments + ledger_index.json (excluding .lock)
    ps = ParityStore(store_dir)
    file_count, total_bytes = ps.usage_stats()
    entry_files = list((store_dir / "ledger").glob("entry_*.parquet"))
    idx_file = store_dir / "ledger_index.json"
    expected_bytes = sum(f.stat().st_size for f in entry_files) + idx_file.stat().st_size
    assert file_count == 3  # 2 entry_*.parquet + 1 ledger_index.json (.lock excluded)
    assert total_bytes == expected_bytes


# ---------------------------------------------------------------------------
# #3699: index vs scan agreement on unrelated corrupt blobs
# ---------------------------------------------------------------------------


def test_index_and_scan_agree_when_unrelated_pair_blob_is_corrupt(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _seed_decl(store, "rec-a", "git@x:impl.git", "1")
    sha_b = _seed_decl(store, "rec-b", "git@x:impl.git", "1")
    sha_c = _seed_decl(store, "rec-c", "git@x:impl.git", "2")  # non-matching comparator pair

    # Corrupt rec-c's blob on disk
    ParityStore(store).blob_path(sha_c).write_bytes(b"corrupt unrelated blob")

    decl_a = _decl_data("git@x:impl.git", "1")
    idx_count = indexed_prior_count(store, decl_a, "rec-a")
    scan_count = _count_prior_records_on_pair(ParityStore(store), decl_a, "rec-a")
    prior_count = _prior_records_count(ParityStore(store), decl_a, "rec-a")
    assert idx_count == scan_count == prior_count == 1

    # Audit catches the unrelated corrupt blob
    audit_res = audit_parity_store(store)
    assert audit_res["ok"] is False
    assert any(f["record_id"] == "rec-c" and f["code"] == "declaration_blob_corrupt" for f in audit_res["findings"])

    # Corrupting a matching-pair counted record (rec-b) STILL fails both index and scan
    ParityStore(store).blob_path(sha_b).write_bytes(b"corrupt counted blob")
    with pytest.raises(ParityDeclareError) as via_idx:
        _prior_records_count(ParityStore(store), decl_a, "rec-a")
    with pytest.raises(ParityDeclareError) as via_scan:
        _count_prior_records_on_pair(ParityStore(store), decl_a, "rec-a")
    assert str(via_idx.value) == str(via_scan.value)


# ---------------------------------------------------------------------------
# #3698: cache ledger_coverage_gap in ledger_index.json
# ---------------------------------------------------------------------------


def test_coverage_gap_cache_hit_avoids_reading_all_entries_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    for i in range(5):
        _seed_decl(store, f"rec-{i}", "git@x:impl.git", "1")
    idx = refresh_index(store, persist=True)
    assert "coverage_gap_cache" in idx
    assert idx["coverage_gap_cache"]["tail_entry_id"] == "000000000005"
    assert idx["coverage_gap_cache"]["gaps"] == []

    read_calls: list[Path] = []
    real_read_entry = pl._read_entry_file

    def _counting_read(path: Path) -> ParityLedgerEntry:
        read_calls.append(path)
        return real_read_entry(path)

    full_read_calls = 0
    real_read_entries = pl.read_entries

    def _counting_read_entries(store_root: Path | str, *, up_to: str | None = None) -> list[ParityLedgerEntry]:
        nonlocal full_read_calls
        full_read_calls += 1
        return real_read_entries(store_root, up_to=up_to)

    monkeypatch.setattr(pl, "_read_entry_file", _counting_read)
    monkeypatch.setattr(pl, "read_entries", _counting_read_entries)

    # Cache hit reads ONLY the tail entry (1 parquet file), never calls read_entries
    gaps1 = ledger_coverage_gap(store)
    assert gaps1 == []
    assert full_read_calls == 0
    assert len(read_calls) == 1
    assert read_calls[0].name == "entry_000000000005.parquet"

    # Adding a new unledgered declaration invalidates declarations_dir_digest cleanly
    sha_new = _seed_decl(store, "rec-new", "git@x:impl.git", "1", ledgered=False)
    gaps2 = ledger_coverage_gap(store)
    assert gaps2 == [("rec-new", sha_new)]
    assert full_read_calls == 1


# ---------------------------------------------------------------------------
# #3697: log-mode index.db deletion + bth compact preserves parity ledger
# ---------------------------------------------------------------------------


def test_log_mode_index_db_delete_and_compact_leaves_parity_ledger_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_writers_for_test()
    home = tmp_path / "home"
    (home / ".bth").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BTH_LOG_MODE", "1")

    cat = tmp_path / "catalog"
    cat.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

    proj = tmp_path / "proj"
    (proj / ".bth").mkdir(parents=True, exist_ok=True)
    (proj / ".bth.toml").write_text(
        '[project]\nslug = "demo"\nid = "22222222-3333-4444-5555-666666666666"\n',
        encoding="utf-8",
    )
    (proj / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(proj))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "demo")

    try:
        # Populate log-mode catalog + index.db
        with unit_of_work(cat):
            emit_event(
                kind="run.started",
                entity=["run_log_001"],
                data={
                    "id": "run_log_001",
                    "project_slug": "demo",
                    "command": "python scripts/exp.py",
                    "argv": ["python", "scripts/exp.py"],
                    "git_hash": "a" * 40,
                    "git_branch": "main",
                    "git_dirty": False,
                    "timestamp": "2026-11-30T10:00:00Z",
                    "status": "running",
                },
                cwd=proj,
            )
            emit_event(
                kind="run.finished",
                entity=["run_log_001"],
                data={
                    "id": "run_log_001",
                    "status": "completed",
                    "outcome": "pass",
                    "exit_code": 0,
                    "timestamp": "2026-11-30T10:00:01Z",
                },
                cwd=proj,
            )
        compact(cat)
        index_db = cat / "index.db"
        assert index_db.is_file()

        # Populate parity store with ledger entries alongside the log-mode catalog
        store = tmp_path / "parity_store"
        _seed_decl(store, "rec-a", "git@x:impl.git", "1")
        _seed_decl(store, "rec-b", "git@x:impl.git", "1")
        _seed_decl(store, "rec-c", "git@x:impl.git", "2")
        refresh_index(store, persist=True)

        entries_before = read_entries(store)
        hashes_before = [e.entry_hash for e in entries_before]
        prior_before = _prior_records_count(ParityStore(store), _decl_data("git@x:impl.git", "1"), "rec-a")
        assert len(entries_before) == 3
        assert prior_before == 1

        # Delete index.db and run `bth compact`
        index_db.unlink()
        assert not index_db.exists()
        res = runner.invoke(app, ["compact", "--catalog-dir", str(cat)])
        assert res.exit_code == 0, res.output
        assert index_db.is_file()

        entries_after = read_entries(store)
        assert len(entries_after) == len(entries_before) == 3
        assert [e.entry_hash for e in entries_after] == hashes_before
        assert verify_chain(store).ok is True
        assert (
            _prior_records_count(ParityStore(store), _decl_data("git@x:impl.git", "1"), "rec-a")
            == prior_before
        )
    finally:
        reset_writers_for_test()
