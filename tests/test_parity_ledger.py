"""Parity ledger base: append, supersede, high-water reads, hash chain (spec 261123 WP02)."""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from dataclasses import asdict
from pathlib import Path

import pytest

from bathos.parity import ledger as pl
from bathos.parity.ledger import (
    GENESIS_HASH,
    KIND_DECLARATION,
    ParityLedgerTamperedError,
    append_entry,
    delete_entry,
    high_water_mark,
    latest_per_record,
    read_entries,
    refresh_index,
    update_entry,
    verify_chain,
)
from bathos.parity.store import ParityStore

SHA_A = "a" * 64
SHA_B = "b" * 64
PAIR = '["git@example:impl.git","wheel","{}"]'


def _decl(store: Path, record_id: str, sha: str, supersedes: str = "") -> pl.ParityLedgerEntry:
    return append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id=record_id,
        declaration_sha256=sha,
        pair_key=PAIR,
        payload={"record_id": record_id, "declaration_sha256": sha, "head_commit": "c" * 40},
        supersedes=supersedes,
    )


def _entry_file(store: Path, entry_id: str) -> Path:
    return store / "ledger" / f"entry_{entry_id}.parquet"


def _declared(store: Path, record_id: str, repo: str, identity_version: str, *, ledgered: bool = True) -> str:
    """Write a declaration version the way ``declare`` lays it out, optionally with its ledger entry.

    Uses the real blob store and the real metadata layout, so the Ring 0 scan can read it.
    """
    from bathos.parity.ledger import pair_identity_key, pair_key_string
    from bathos.parity.store import ParityStore, atomic_write_json

    text = (
        f'[parity]\nrecord_id = "{record_id}"\n'
        f'[implementation]\nrepo = "{repo}"\n'
        f'[[reference]]\nkind = "wheel"\nidentity = {{ package = "p", version = "{identity_version}" }}\n'
    ).encode()
    ps = ParityStore(store)
    sha = ps.put_bytes(text)
    decl_dir = store / "declarations" / record_id
    decl_dir.mkdir(parents=True, exist_ok=True)
    meta = {"record_id": record_id, "declaration_sha256": sha, "head_commit": "c" * 40}
    atomic_write_json(decl_dir / f"{sha}.json", meta)
    if not (decl_dir / "first.json").is_file():
        atomic_write_json(decl_dir / "first.json", meta)
    if ledgered:
        key = pair_key_string(pair_identity_key(tomllib.loads(text.decode())))
        append_entry(
            store,
            kind=KIND_DECLARATION,
            record_id=record_id,
            declaration_sha256=sha,
            pair_key=key,
            payload=meta,
        )
    return sha


def _decl_data(repo: str, identity_version: str) -> dict:
    return {
        "implementation": {"repo": repo},
        "reference": [{"kind": "wheel", "identity": {"package": "p", "version": identity_version}}],
    }


def _scan(store: Path, record_id: str, repo: str, identity_version: str) -> int:
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.store import ParityStore

    return _count_prior_records_on_pair(ParityStore(store), _decl_data(repo, identity_version), record_id)


def _indexed(store: Path, record_id: str, repo: str, identity_version: str) -> int | None:
    from bathos.parity.ledger import indexed_prior_count

    return indexed_prior_count(store, _decl_data(repo, identity_version), record_id)


def _git_repo(repo: Path) -> None:
    """A throwaway git repo with one commit, so ``declare`` can capture HEAD."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "init"], cwd=repo, check=True, env=env)


def test_declare_before_and_after_package_blob_unchanged_and_second_run_appends(tmp_path: Path) -> None:
    from bathos.parity.declare import declare_parity_record
    from bathos.parity.schema import render_declaration_scaffold
    from bathos.parity.store import ParityStore, atomic_write_json

    repo = tmp_path / "repo"
    _git_repo(repo)
    store = tmp_path / "store"
    decl = repo / "demo.parity.bth.toml"
    raw_v1 = render_declaration_scaffold("demo-record-v1").encode("utf-8")
    decl.write_bytes(raw_v1)

    # State left by the pre-WP02 declare: blob, version metadata and first.json, no ledger.
    ps = ParityStore(store)
    sha = ps.put_bytes(raw_v1)
    blob = ps.blob_path(sha)
    before_blob = blob.read_bytes()
    decl_dir = store / "declarations" / "demo-record-v1"
    meta = {
        "record_id": "demo-record-v1",
        "declaration_sha256": sha,
        "head_commit": "unused",
        "declared_at": "2026-11-29T00:00:00+00:00",
        "source_path": str(decl.resolve()),
    }
    atomic_write_json(decl_dir / f"{sha}.json", meta)
    atomic_write_json(decl_dir / "first.json", meta)
    assert read_entries(store) == []

    # The first run after the package appends exactly one entry; blob bytes are unchanged.
    res1 = declare_parity_record(decl, parity_store=store)
    assert res1.declaration_sha256 == sha
    assert blob.read_bytes() == before_blob == raw_v1
    entries = read_entries(store)
    assert [(e.record_id, e.declaration_sha256, e.supersedes) for e in entries] == [("demo-record-v1", sha, "")]
    assert verify_chain(store).ok

    # Re-declaring identical bytes is not a new version: no second entry.
    declare_parity_record(decl, parity_store=store)
    assert len(read_entries(store)) == 1

    # An edited declaration is a new version and supersedes the first entry.
    raw_v2 = raw_v1.replace(b"atol = 1e-4", b"atol = 1e-2")
    assert raw_v2 != raw_v1
    decl.write_bytes(raw_v2)
    res2 = declare_parity_record(decl, parity_store=store)
    assert res2.declaration_sha256 != sha
    entries = read_entries(store)
    assert len(entries) == 2
    assert entries[1].supersedes == entries[0].entry_id
    assert latest_per_record(entries)["demo-record-v1"].declaration_sha256 == res2.declaration_sha256
    assert verify_chain(store).ok
    assert ps.blob_path(sha).read_bytes() == raw_v1  # the first blob is untouched by the second declare


def _three_record_store(store: Path) -> None:
    _declared(store, "rec-a", "git@x:impl.git", "1")
    _declared(store, "rec-b", "git@x:impl.git", "1")
    _declared(store, "rec-c", "git@x:impl.git", "2")  # same repo, different comparator identity
    _declared(store, "rec-d", "git@y:other.git", "1")  # different repo, same identity


def test_index_count_equals_scan_count_on_the_same_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    assert _scan(store, "rec-a", "git@x:impl.git", "1") == 1  # rec-b shares the pair
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == _scan(store, "rec-a", "git@x:impl.git", "1")
    assert _indexed(store, "rec-c", "git@x:impl.git", "2") == _scan(store, "rec-c", "git@x:impl.git", "2") == 0
    assert _indexed(store, "rec-d", "git@y:other.git", "1") == _scan(store, "rec-d", "git@y:other.git", "1") == 0


def test_tampered_index_count_fails_the_comparison(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    scanned = _scan(store, "rec-a", "git@x:impl.git", "1")
    refresh_index(store, persist=True)  # the index exists on disk before it is tampered with
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == scanned

    idx_path = store / "ledger_index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    key = next(k for k, v in idx["pairs"].items() if "rec-b" in v)
    idx["pairs"][key] = idx["pairs"][key] + ["rec-ghost"]  # over-count, high-water left intact
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    # Grading never reads the persisted pairs, so the published count stays the true one.
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == scanned
    # The audit check reads the file against the ledger as of its mark, and fails on it.
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.ledger import check_index_against_scan

    bad = check_index_against_scan(store, _count_prior_records_on_pair)
    assert not bad.ok
    assert "ledger_index.json" in (bad.reason or "")


def test_grading_ignores_a_persisted_pair_removed_by_hand(tmp_path: Path) -> None:
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.ledger import check_index_against_scan

    store = tmp_path / "store"
    _three_record_store(store)
    scanned = _scan(store, "rec-a", "git@x:impl.git", "1")  # 1: rec-b
    refresh_index(store, persist=True)
    idx_path = store / "ledger_index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    key = next(k for k, v in idx["pairs"].items() if "rec-b" in v)
    idx["pairs"][key] = [r for r in idx["pairs"][key] if r != "rec-b"]  # hide a retrospective record
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == scanned == 1
    bad = check_index_against_scan(store, _count_prior_records_on_pair)
    assert not bad.ok
    assert "ledger_index.json" in (bad.reason or "")


def test_deleted_index_is_rebuilt_with_the_same_counts_and_entries(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    counts_before = [_indexed(store, r, "git@x:impl.git", "1") for r in ("rec-a", "rec-b")]
    entries_before = sorted(e.entry_hash for e in read_entries(store))

    refresh_index(store, persist=True)
    (store / "ledger_index.json").unlink()
    counts_after = [_indexed(store, r, "git@x:impl.git", "1") for r in ("rec-a", "rec-b")]
    refresh_index(store, persist=True)  # the rebuild is persisted by declare or audit, never by grading

    assert (store / "ledger_index.json").is_file()
    assert counts_after == counts_before == [1, 1]
    assert sorted(e.entry_hash for e in read_entries(store)) == entries_before
    assert verify_chain(store).ok


def test_index_extends_from_the_high_water_mark_after_new_appends(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == 1
    _declared(store, "rec-e", "git@x:impl.git", "1")
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == 2
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == _scan(store, "rec-a", "git@x:impl.git", "1") == 2


def test_first_json_alone_with_no_ledger_entry_makes_index_decline(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    orphan = store / "declarations" / "rec-orphan"
    orphan.mkdir(parents=True)
    (orphan / "first.json").write_text(json.dumps({"declaration_sha256": "e" * 64}), encoding="utf-8")
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") is None
    # A corrupt first.json is also a gap, so the scan gets to raise on it.
    (orphan / "first.json").write_text("{corrupt", encoding="utf-8")
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") is None


def test_undeclared_version_on_disk_makes_index_decline_and_grader_fall_back_to_scan(tmp_path: Path) -> None:
    from bathos.parity.grader import _prior_records_count
    from bathos.parity.store import ParityStore

    store = tmp_path / "store"
    _three_record_store(store)
    # A version written without a ledger entry, as pre-WP02 declare did.
    _declared(store, "rec-old", "git@x:impl.git", "1", ledgered=False)

    assert _indexed(store, "rec-a", "git@x:impl.git", "1") is None
    fallback = _prior_records_count(ParityStore(store), _decl_data("git@x:impl.git", "1"), "rec-a")
    assert fallback == _scan(store, "rec-a", "git@x:impl.git", "1") == 2  # rec-b and rec-old


def test_acceptance_fixture_appends_supersedes_and_survives_reread(tmp_path: Path) -> None:
    store = tmp_path / "store"
    first = _decl(store, "rec-1", SHA_A)
    second = _decl(store, "rec-1", SHA_B, supersedes=first.entry_id)

    assert first.entry_id == "000000000001"
    assert second.entry_id == "000000000002"
    assert second.supersedes == first.entry_id
    assert first.prev_hash == GENESIS_HASH
    assert second.prev_hash == first.entry_hash

    # Fold-latest sees the superseding version.
    assert latest_per_record(read_entries(store))["rec-1"].declaration_sha256 == SHA_B

    # Survives a rebuild: a fresh read (no in-memory state) returns the same entries.
    before = [(e.entry_id, e.entry_hash) for e in read_entries(store)]
    after = [(e.entry_id, e.entry_hash) for e in read_entries(store)]
    assert before == after == [(first.entry_id, first.entry_hash), (second.entry_id, second.entry_hash)]
    assert verify_chain(store).ok


def test_read_at_high_water_mark_excludes_later_entries(tmp_path: Path) -> None:
    store = tmp_path / "store"
    e1 = _decl(store, "rec-1", SHA_A)
    e2 = _decl(store, "rec-2", SHA_A)
    mark = high_water_mark(store)
    assert mark == e2.entry_id

    e3 = _decl(store, "rec-3", SHA_B)

    visible = read_entries(store, up_to=mark)
    assert [e.entry_id for e in visible] == [e1.entry_id, e2.entry_id]
    assert e3.entry_id not in {e.entry_id for e in visible}
    assert high_water_mark(store) == e3.entry_id


def test_in_place_update_and_delete_raise(tmp_path: Path) -> None:
    store = tmp_path / "store"
    e1 = _decl(store, "rec-1", SHA_A)
    with pytest.raises(ParityLedgerTamperedError):
        update_entry(store, e1.entry_id, declaration_sha256=SHA_B)
    with pytest.raises(ParityLedgerTamperedError):
        delete_entry(store, e1.entry_id)
    # Nothing changed on disk.
    assert [e.entry_hash for e in read_entries(store)] == [e1.entry_hash]
    assert verify_chain(store).ok


def test_exclusive_write_refuses_to_overwrite_but_default_write_is_unchanged(tmp_path: Path) -> None:
    store = tmp_path / "store"
    e1 = _decl(store, "rec-1", SHA_A)
    twin = pl.ParityLedgerEntry(**{**e1.__dict__, "declaration_sha256": SHA_B})
    with pytest.raises(FileExistsError):
        pl.PARITY_LEDGER.write_fragment(twin, store, exclusive=True)
    assert read_entries(store)[0].declaration_sha256 == SHA_A

    # The base default is the landed behaviour and still replaces silently (the gap this package closes
    # for parity entries). It is left as-is so the three existing ledgers see no change.
    pl.PARITY_LEDGER.write_fragment(twin, store)
    assert read_entries(store)[0].declaration_sha256 == SHA_B


def test_edited_middle_entry_fails_chain_at_that_entry(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    e2 = _decl(store, "rec-2", SHA_A)
    _decl(store, "rec-3", SHA_A)
    assert verify_chain(store).ok

    # Rewrite the middle entry's content while keeping its (now wrong) hash, as an edit would.
    edited = pl.ParityLedgerEntry(**{**e2.__dict__, "declaration_sha256": SHA_B})
    pl.PARITY_LEDGER.write_fragment(edited, store)

    verdict = verify_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == e2.entry_id
    assert "entry_hash" in (verdict.reason or "")


def test_deleted_middle_entry_is_a_gap_at_the_missing_id(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    e2 = _decl(store, "rec-2", SHA_A)
    _decl(store, "rec-3", SHA_A)
    _entry_file(store, e2.entry_id).unlink()

    verdict = verify_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == e2.entry_id
    # Pin the gap branch itself: without it the same id is reported as an unreadable entry.
    assert "missing entry" in (verdict.reason or "")
    assert e2.entry_id in (verdict.reason or "")


def test_store_ledger_is_untouched_by_catalog_force_rebuild(tmp_path: Path) -> None:
    """The ledger sits in the parity store, outside any catalog, so a warm-cache rebuild cannot touch it."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact

    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    _decl(store, "rec-2", SHA_B)
    before = sorted(e.entry_hash for e in read_entries(store))

    catalog = tmp_path / "catalog"
    init_catalog(catalog)
    compact(catalog)  # builds the warm bathos.db that force_rebuild will back up and replace
    warm = catalog / "bathos.db"
    assert warm.is_file(), "precondition: a warm bathos.db exists before the forced rebuild"
    compact(catalog, force_rebuild=True)
    # The rebuild really happened: the previous warm DB was backed up before deletion.
    assert list(catalog.glob("bathos.db.bak-*")), "force_rebuild did not back up bathos.db"

    assert sorted(e.entry_hash for e in read_entries(store)) == before
    assert verify_chain(store).ok


def test_concurrent_appends_for_the_same_id_never_fork_the_chain(tmp_path: Path) -> None:
    import threading

    store = tmp_path / "store"
    errors: list[BaseException] = []

    def _worker(n: int) -> None:
        try:
            for i in range(5):
                _decl(store, f"rec-{n}-{i}", SHA_A)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    entries = read_entries(store)
    assert len(entries) == 40
    assert len({e.entry_id for e in entries}) == 40
    assert verify_chain(store).ok


def test_index_check_passes_on_untampered_store_and_fails_on_tampered(tmp_path: Path) -> None:
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.ledger import check_index_against_scan

    store = tmp_path / "store"
    _three_record_store(store)
    ok = check_index_against_scan(store, _count_prior_records_on_pair)
    assert ok.ok and ok.records_checked == 4 and ok.first_mismatch is None

    idx_path = store / "ledger_index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    key = next(k for k, v in idx["pairs"].items() if "rec-b" in v)
    idx["pairs"][key] = idx["pairs"][key] + ["rec-ghost"]
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    bad = check_index_against_scan(store, _count_prior_records_on_pair)
    assert not bad.ok
    assert "ledger_index.json" in (bad.reason or "")  # the file no longer matches the ledger


def test_index_check_refuses_when_a_version_has_no_ledger_entry(tmp_path: Path) -> None:
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.ledger import check_index_against_scan

    store = tmp_path / "store"
    _three_record_store(store)
    _declared(store, "rec-old", "git@x:impl.git", "1", ledgered=False)
    verdict = check_index_against_scan(store, _count_prior_records_on_pair)
    assert not verdict.ok
    assert "no ledger entry" in (verdict.reason or "")


# ---------------------------------------------------------------------------
# Review round 2 (coordinator, 261123): read-only grading, real concurrency,
# edit detection, blob agreement, mark identity, declare payload, stray files.
# ---------------------------------------------------------------------------


def _set_tree_mode(root: Path, dir_mode: int, file_mode: int) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, dir_mode)
        for name in filenames:
            os.chmod(Path(dirpath) / name, file_mode)
        del dirnames


def test_grading_path_is_read_only_and_returns_the_same_count(tmp_path: Path) -> None:
    from bathos.parity.grader import _prior_records_count

    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions, so the read-only check would not bite")
    store = tmp_path / "store"
    _three_record_store(store)
    refresh_index(store, persist=True)
    _declared(store, "rec-e", "git@x:impl.git", "1")  # now the persisted index is stale
    index_before = (store / "ledger_index.json").read_bytes()
    expected = _scan(store, "rec-a", "git@x:impl.git", "1")  # 2: rec-b and rec-e
    try:
        _set_tree_mode(store, 0o555, 0o444)
        count = _prior_records_count(ParityStore(store), _decl_data("git@x:impl.git", "1"), "rec-a")
    finally:
        _set_tree_mode(store, 0o755, 0o644)
    assert count == expected == 2
    assert (store / "ledger_index.json").read_bytes() == index_before  # grading wrote nothing


def _declare_worker(decl_path: str, store: str, barrier: object) -> None:
    from bathos.parity.declare import declare_parity_record

    barrier.wait(timeout=60)  # type: ignore[attr-defined]
    declare_parity_record(Path(decl_path), parity_store=Path(store))


def _run_declares_concurrently(decls: list[Path], store: Path) -> list[int]:
    import multiprocessing as mp

    # spawn, not fork: the parent holds pyarrow threads, and forking a threaded process can deadlock.
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(len(decls))
    procs = [
        ctx.Process(target=_declare_worker, args=(str(d), str(store), barrier)) for d in decls
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=300)
    return [p.exitcode if p.exitcode is not None else -1 for p in procs]


def test_two_processes_declaring_the_same_bytes_append_one_entry(tmp_path: Path) -> None:
    from bathos.parity.schema import render_declaration_scaffold

    repo = tmp_path / "repo"
    _git_repo(repo)
    decl = repo / "demo.parity.bth.toml"
    decl.write_text(render_declaration_scaffold("demo-record-v1"), encoding="utf-8")
    store = tmp_path / "store"

    codes = _run_declares_concurrently([decl, decl], store)

    assert codes == [0, 0]
    entries = read_entries(store)
    assert len(entries) == 1
    assert verify_chain(store).ok


def test_two_processes_declaring_two_versions_make_a_linear_supersedes_chain(tmp_path: Path) -> None:
    from bathos.parity.schema import render_declaration_scaffold

    repo = tmp_path / "repo"
    _git_repo(repo)
    raw_v1 = render_declaration_scaffold("demo-record-v1")
    raw_v2 = raw_v1.replace("atol = 1e-4", "atol = 1e-2")
    assert raw_v1 != raw_v2
    a = repo / "a.parity.bth.toml"
    b = repo / "b.parity.bth.toml"
    a.write_text(raw_v1, encoding="utf-8")
    b.write_text(raw_v2, encoding="utf-8")
    store = tmp_path / "store"

    codes = _run_declares_concurrently([a, b], store)

    assert codes == [0, 0]
    entries = read_entries(store)
    assert len(entries) == 2
    first, second = entries
    assert first.supersedes == ""
    assert second.supersedes == first.entry_id  # the lock made the second read the first
    assert {first.declaration_sha256, second.declaration_sha256} == {
        ParityStore(store).put_bytes(raw_v1.encode()),
        ParityStore(store).put_bytes(raw_v2.encode()),
    }
    assert verify_chain(store).ok


def test_edit_with_recomputed_hash_is_caught_at_the_successor_and_named(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    e2 = _decl(store, "rec-2", SHA_A)
    e3 = _decl(store, "rec-3", SHA_A)

    fields = {k: v for k, v in asdict(e2).items() if k != "entry_hash"}
    fields["declaration_sha256"] = SHA_B  # the editor changes content and recomputes its own hash
    edited = pl.ParityLedgerEntry(**fields, entry_hash=pl.entry_hash_of(fields))
    pl.PARITY_LEDGER.write_fragment(edited, store)

    verdict = verify_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == e3.entry_id  # its own hash is fine; the link to e2 is not
    assert "prev_hash" in (verdict.reason or "")
    assert e2.entry_id in (verdict.reason or "")  # the verdict names the predecessor it expected


def test_reordered_entry_fails_the_previous_hash_branch_directly(tmp_path: Path) -> None:
    store = tmp_path / "store"
    e1 = _decl(store, "rec-1", SHA_A)
    _decl(store, "rec-2", SHA_A)
    e3 = _decl(store, "rec-3", SHA_A)

    # e3 is moved to sit directly after e1: its content and its own hash are internally consistent,
    # but its prev_hash names the entry it was moved away from.
    fields = {k: v for k, v in asdict(e3).items() if k != "entry_hash"}
    fields["prev_hash"] = e1.entry_hash
    moved = pl.ParityLedgerEntry(**fields, entry_hash=pl.entry_hash_of(fields))
    pl.PARITY_LEDGER.write_fragment(moved, store)

    verdict = verify_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == e3.entry_id
    assert "prev_hash" in (verdict.reason or "")


def test_file_holding_another_entry_id_is_named_by_the_chain_check(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    e2 = _decl(store, "rec-2", SHA_A)
    e3 = _decl(store, "rec-3", SHA_A)
    f2 = _entry_file(store, e2.entry_id)
    f3 = _entry_file(store, e3.entry_id)
    b2, b3 = f2.read_bytes(), f3.read_bytes()
    f2.write_bytes(b3)  # entry_000000000002.parquet now holds entry 3's bytes
    f3.write_bytes(b2)

    verdict = verify_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == e2.entry_id
    assert e3.entry_id in (verdict.reason or "")


def test_corrupt_blob_of_a_ledgered_record_raises_in_index_and_scan_alike(tmp_path: Path) -> None:
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.grader import _count_prior_records_on_pair, _prior_records_count

    store = tmp_path / "store"
    _three_record_store(store)
    rec_b_entry = next(e for e in read_entries(store) if e.record_id == "rec-b")
    ParityStore(store).blob_path(rec_b_entry.declaration_sha256).write_bytes(b"not a declaration")

    decl = _decl_data("git@x:impl.git", "1")
    with pytest.raises(ParityDeclareError) as via_index:
        _prior_records_count(ParityStore(store), decl, "rec-a")
    with pytest.raises(ParityDeclareError) as via_scan:
        _count_prior_records_on_pair(ParityStore(store), decl, "rec-a")
    # One message, byte for byte, naming the metadata file the scan reaches first for rec-b.
    assert str(via_index.value) == str(via_scan.value)
    assert f"referenced by {store / 'declarations' / 'rec-b' / 'first.json'}" in str(via_index.value)


def test_index_with_a_reused_tail_id_is_not_trusted(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    refresh_index(store, persist=True)  # mark is entry 4 (rec-d)
    # The tail is lost as if the process died before the append: entry and metadata both gone.
    _entry_file(store, "000000000004").unlink()
    import shutil

    shutil.rmtree(store / "declarations" / "rec-d")
    _declared(store, "rec-e", "git@x:impl.git", "1")  # reuses id 4 with a different hash
    assert high_water_mark(store) == "000000000004"

    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == 2  # rec-b and rec-e, not the stale 1
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == _scan(store, "rec-a", "git@x:impl.git", "1")


def test_declare_records_the_on_disk_metadata_when_the_version_is_already_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as _dt

    from bathos.parity import declare as declare_mod
    from bathos.parity.declare import declare_parity_record
    from bathos.parity.schema import render_declaration_scaffold

    # Injected clock with two distinct fixed stamps: the second declare must not be what is recorded.
    first_stamp = _dt.datetime(2026, 1, 1, tzinfo=_dt.UTC)
    second_stamp = _dt.datetime(2030, 1, 1, tzinfo=_dt.UTC)
    stamps = iter([first_stamp, second_stamp])

    class _Clock:
        @staticmethod
        def now(_tz: object = None) -> _dt.datetime:
            return next(stamps)

    monkeypatch.setattr(declare_mod, "datetime", _Clock)

    repo = tmp_path / "repo"
    _git_repo(repo)
    store = tmp_path / "store"
    decl = repo / "demo.parity.bth.toml"
    decl.write_text(render_declaration_scaffold("demo-record-v1"), encoding="utf-8")
    first = declare_parity_record(decl, parity_store=store)
    on_disk = json.loads((store / "declarations" / "demo-record-v1" / f"{first.declaration_sha256}.json").read_text())

    # Pre-WP02 state: metadata exists, no ledger entry. A later declare must record what is on disk.
    for entry_file in (store / "ledger").glob("entry_*.parquet"):
        entry_file.unlink()
    declare_parity_record(decl, parity_store=store)

    (entry,) = read_entries(store)
    assert on_disk["declared_at"] == first_stamp.isoformat()
    assert json.loads(entry.payload)["declared_at"] == first_stamp.isoformat()
    assert json.loads(entry.payload)["declared_at"] != second_stamp.isoformat()


def test_stray_file_in_the_ledger_directory_gives_a_clear_error(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    (store / "ledger" / "entry_oops.parquet").write_bytes(b"x")

    with pytest.raises(pl.ParityLedgerError, match="stray file"):
        read_entries(store)


def test_concurrent_appends_collide_on_one_id_and_retry_without_forking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    store = tmp_path / "store"
    n = 8
    barrier = threading.Barrier(n)
    gate = threading.local()
    real_tail = pl.high_water_mark

    def gated_tail(root: Path | str) -> str | None:
        tail = real_tail(root)
        if not getattr(gate, "passed", False):
            gate.passed = True
            barrier.wait(timeout=30)  # every thread reads the same stale tail before any write
        return tail

    monkeypatch.setattr(pl, "high_water_mark", gated_tail)
    retries_before = pl.claim_retry_count()
    errors: list[BaseException] = []

    def _worker(i: int) -> None:
        try:
            _decl(store, f"rec-{i}", SHA_A)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    monkeypatch.setattr(pl, "high_water_mark", real_tail)

    assert not errors, errors
    assert pl.claim_retry_count() - retries_before >= n - 1, "the id-claim retry branch never ran"
    entries = read_entries(store)
    assert len(entries) == n
    assert len({e.entry_id for e in entries}) == n
    assert verify_chain(store).ok


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(lambda: pl.ParityLedgerError("stray file in the ledger"), id="ledger-error"),
        pytest.param(lambda: OSError(38, "flock not supported on this filesystem"), id="oserror"),
    ],
)
def test_declare_cli_turns_ledger_and_os_failures_into_an_error_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: object
) -> None:
    from bathos.cli_cyclopts import app
    from bathos.parity import declare as declare_mod
    from bathos.parity.schema import render_declaration_scaffold

    repo = tmp_path / "repo"
    _git_repo(repo)
    decl = repo / "demo.parity.bth.toml"
    decl.write_text(render_declaration_scaffold("demo-record-v1"), encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", str(tmp_path / "store"))

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise failure()  # type: ignore[operator]

    monkeypatch.setattr(declare_mod, "append_declaration_once", _fail)
    with pytest.raises(SystemExit) as info:
        app(["parity", "declare", str(decl), "--json"], exit_on_error=False)
    assert info.value.code == 1  # the same error path as the other parity declare errors

