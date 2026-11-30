"""Parity ledger base: append, supersede, high-water reads, hash chain (spec 261123 WP02)."""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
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
    update_entry,
    verify_chain,
)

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
    assert _indexed(store, "rec-a", "git@x:impl.git", "1") == scanned  # builds the index first

    idx_path = store / "ledger_index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    key = next(k for k, v in idx["pairs"].items() if "rec-b" in v)
    idx["pairs"][key] = idx["pairs"][key] + ["rec-ghost"]  # over-count, high-water left intact
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    indexed = _indexed(store, "rec-a", "git@x:impl.git", "1")
    assert indexed != scanned  # the check must fail on this store
    assert indexed == scanned + 1


def test_deleted_index_is_rebuilt_with_the_same_counts_and_entries(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _three_record_store(store)
    counts_before = [_indexed(store, r, "git@x:impl.git", "1") for r in ("rec-a", "rec-b")]
    entries_before = sorted(e.entry_hash for e in read_entries(store))

    (store / "ledger_index.json").unlink()
    counts_after = [_indexed(store, r, "git@x:impl.git", "1") for r in ("rec-a", "rec-b")]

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
    assert bad.first_mismatch == "rec-a"
    assert "indexed 2 != scanned 1" in (bad.reason or "")


def test_index_check_refuses_when_a_version_has_no_ledger_entry(tmp_path: Path) -> None:
    from bathos.parity.grader import _count_prior_records_on_pair
    from bathos.parity.ledger import check_index_against_scan

    store = tmp_path / "store"
    _three_record_store(store)
    _declared(store, "rec-old", "git@x:impl.git", "1", ledgered=False)
    verdict = check_index_against_scan(store, _count_prior_records_on_pair)
    assert not verdict.ok
    assert "no ledger entry" in (verdict.reason or "")

