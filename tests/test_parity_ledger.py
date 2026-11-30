"""Parity ledger base: append, supersede, high-water reads, hash chain (spec 261123 WP02)."""

from __future__ import annotations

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
    from bathos.compact import compact

    store = tmp_path / "store"
    _decl(store, "rec-1", SHA_A)
    _decl(store, "rec-2", SHA_B)
    before = sorted(e.entry_hash for e in read_entries(store))

    catalog = tmp_path / "catalog"
    catalog.mkdir()
    compact(catalog, force_rebuild=True)

    assert sorted(e.entry_hash for e in read_entries(store)) == before
    assert verify_chain(store).ok

