"""Sync regressions that only show up against a real ``rsync`` process.

The other sync tests replace ``rsync`` with a mock that prints progress on stderr. Real
``rsync --info=progress2`` prints it on stdout, so those mocks could not see that an undrained
stdout pipe blocks the transfer. Here only ``ssh`` is replaced, by a script that runs the remote
command on this machine.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import time
from pathlib import Path

import pytest

from bathos.config import ProjectConfig
from bathos.errors import ParityStoreError
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    append_entry,
    read_entries,
    verify_chain,
)
from bathos.parity.store import ParityBundleIntegrityError, ParityStore
from bathos.parity.sync import ParitySyncResult, sync_parity_store
from bathos.sync import SyncResult, sync_catalog

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")

# Enough files for rsync's per-file progress output to overflow a 64 KiB pipe.
MANY_FILES = 1500

_FAKE_SSH = """#!/bin/bash
while [[ $1 == -* ]]; do [[ $1 == -o || $1 == -l ]] && shift 2 || shift; done
shift
[[ $1 == -- ]] && shift
exec bash -c "$*"
"""


@pytest.fixture(autouse=True)
def local_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(_FAKE_SSH, encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")
    # A regression must fail the test in seconds, not after the production limit.
    monkeypatch.setattr("bathos.sync._SYNC_TIMEOUT_S", 20)


def _config(tmp_path: Path, **remote: str) -> ProjectConfig:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    return ProjectConfig(slug="demo", root=repo, remotes={"box": {"host": "box", **remote}})


# --- catalog sync ----------------------------------------------------------


def _pull_catalog(tmp_path: Path, n_files: int) -> tuple[SyncResult, Path]:
    remote = tmp_path / "remote"
    src = remote / ".bth" / "catalog" / "runs" / "demo"
    src.mkdir(parents=True)
    for i in range(n_files):
        (src / f"run_{i:06d}.parquet").write_bytes(b"x")
    catalog = tmp_path / "fresh-catalog"
    result = sync_catalog("box", _config(tmp_path, remote_root=str(remote)), catalog, pull=True)
    return result, catalog / "runs" / "demo"


def test_first_pull_into_a_fresh_catalog_succeeds(tmp_path: Path) -> None:
    result, landed = _pull_catalog(tmp_path, 3)
    assert len(list(landed.iterdir())) == 3
    assert result.transferred == 3


def test_catalog_pull_of_many_files_completes_and_counts_them(tmp_path: Path) -> None:
    result, landed = _pull_catalog(tmp_path, MANY_FILES)
    assert len(list(landed.iterdir())) == MANY_FILES
    assert result.transferred == MANY_FILES


def test_timeout_returns_even_when_a_child_keeps_the_pipes_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killing rsync leaves its ssh child alive, still holding rsync's stdout and stderr."""
    rsync = tmp_path / "bin" / "rsync"
    rsync.write_text("#!/bin/bash\nsleep 25 &\nsleep 25\n", encoding="utf-8")
    rsync.chmod(0o755)
    monkeypatch.setattr("bathos.sync._SYNC_TIMEOUT_S", 1)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        _pull_catalog(tmp_path, 1)
    assert time.monotonic() - t0 < 15


def test_undecodable_rsync_output_does_not_hide_the_error(tmp_path: Path) -> None:
    rsync = tmp_path / "bin" / "rsync"
    rsync.write_text(
        "#!/bin/bash\nprintf 'bad name \\xff\\n' >&2\n"
        "head -c 300000 /dev/zero | tr '\\0' 'x' | fold -w 100 >&2\n"
        "echo 'disk quota exceeded' >&2\nexit 11\n",
        encoding="utf-8",
    )
    rsync.chmod(0o755)
    with pytest.raises(RuntimeError, match="disk quota exceeded"):
        _pull_catalog(tmp_path, 1)


def test_file_count_comes_from_the_summary_when_progress_has_none(tmp_path: Path) -> None:
    """Some rsync versions print no per-file counter in their progress output."""
    rsync = tmp_path / "bin" / "rsync"
    rsync.write_text(
        "#!/bin/bash\necho '  1,500 100%    1.00MB/s    0:00:00'\n"
        '[[ " $* " == *" --stats "* ]] && echo "Number of regular files transferred: 1,500"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    rsync.chmod(0o755)
    result, _ = _pull_catalog(tmp_path, 1)
    assert result.transferred == 1500


@pytest.mark.parametrize("pull", [True, False])
def test_a_file_cut_off_by_the_timeout_is_completed_by_the_next_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pull: bool
) -> None:
    remote, catalog = tmp_path / "remote", tmp_path / "catalog"
    ends = [catalog / "runs" / "demo", remote / ".bth" / "catalog" / "runs" / "demo"]
    src, dst = reversed(ends) if pull else ends
    src.mkdir(parents=True)
    content = random.Random(0).randbytes(8_000_000)
    (src / "run_big.parquet").write_bytes(content)
    config = _config(tmp_path, remote_root=str(remote))

    slow = tmp_path / "bin" / "rsync"
    slow.write_text(
        f'#!/bin/bash\n[[ $1 == --server ]] || set -- --bwlimit=1000 "$@"\n'
        f'exec {shutil.which("rsync")} "$@"\n',
        encoding="utf-8",
    )
    slow.chmod(0o755)
    monkeypatch.setattr("bathos.sync._SYNC_TIMEOUT_S", 2)
    with pytest.raises(RuntimeError, match="timed out"):
        sync_catalog("box", config, catalog, pull=pull)
    time.sleep(1)  # the surviving rsync process saves what it has
    slow.unlink()
    monkeypatch.setattr("bathos.sync._SYNC_TIMEOUT_S", 20)

    sync_catalog("box", config, catalog, pull=pull)
    assert (dst / "run_big.parquet").read_bytes() == content


# --- parity sync -----------------------------------------------------------


@pytest.fixture
def stores(tmp_path: Path) -> tuple[ParityStore, ParityStore]:
    ours, theirs = ParityStore(tmp_path / "ours"), ParityStore(tmp_path / "theirs")
    ours.root.mkdir()
    theirs.root.mkdir()
    return ours, theirs


def _sync(tmp_path: Path, ours: ParityStore, theirs: ParityStore) -> ParitySyncResult:
    cfg = _config(tmp_path, remote_root="~/elsewhere", parity_store=str(theirs.root))
    return sync_parity_store("box", config=cfg, parity_store=ours.root)


def _declare(store: ParityStore, record_id: str, *, chain: str = "") -> ParityLedgerEntry:
    sha = store.put_bytes(f'record_id = "{record_id}"\n'.encode())
    entry = append_entry(
        store.root / chain,
        kind=KIND_DECLARATION,
        record_id=record_id,
        declaration_sha256=sha,
        pair_key="p",
        payload={},
    )
    assert entry is not None
    return entry


def _records(store: ParityStore) -> list[str]:
    return [e.record_id for e in read_entries(store.root)]


def test_parity_pull_of_many_evidence_files_completes(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    for i in range(MANY_FILES):
        cell = theirs.root / "evidence" / "rec" / f"run{i}" / "cell.json"
        cell.parent.mkdir(parents=True)
        cell.write_text("{}", encoding="utf-8")
    result = _sync(tmp_path, ours, theirs)
    assert result.ok
    assert result.transferred_files == MANY_FILES
    assert len(list((ours.root / "evidence").rglob("cell.json"))) == MANY_FILES


def test_failed_parity_rsync_reports_what_rsync_said(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    rsync = tmp_path / "bin" / "rsync"
    rsync.write_text("#!/bin/bash\necho 'disk quota exceeded' >&2\nexit 11\n", encoding="utf-8")
    rsync.chmod(0o755)
    with pytest.raises(RuntimeError, match="disk quota exceeded"):
        _sync(tmp_path, *stores)


def test_parity_push_sends_the_declaration_blobs_its_entries_name(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    entry = _declare(ours, "rec")
    unrelated = ours.put_bytes(b"not named by any entry")
    assert _sync(tmp_path, ours, theirs).ok
    assert theirs.get_bytes(entry.declaration_sha256) == b'record_id = "rec"\n'
    assert not theirs.has(unrelated)


def test_parity_push_keeps_the_modes_of_a_shared_remote_store(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    first = _declare(ours, "rec")
    assert _sync(tmp_path, ours, theirs).ok
    blob = theirs.blob_path(first.declaration_sha256)
    entries = theirs.root / "ledger"
    folders = [theirs.root, *(d for d in blob.parents if theirs.root in d.parents), entries]
    for folder in folders:
        folder.chmod(0o2775)

    _declare(ours, "rec_2")
    (ours.root / "ledger").chmod(0o700)
    assert _sync(tmp_path, ours, theirs).ok

    assert {d: oct(d.stat().st_mode & 0o7777) for d in folders} == dict.fromkeys(folders, "0o2775")
    umask = os.umask(0)
    os.umask(umask)
    for path in [blob, *(p for p in entries.iterdir() if p.is_file())]:
        assert path.stat().st_mode & 0o777 == 0o666 & ~umask, "readable as any new file there is"


def test_parity_push_sends_blobs_before_the_ledger(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    entry = _declare(ours, "rec")
    real = shutil.which("rsync")
    rsync = tmp_path / "bin" / "rsync"
    rsync.write_text(
        '#!/bin/bash\n[[ "${@: -1}" == box:*/ledger/ ]] && { echo "link down" >&2; exit 12; }\n'
        f'exec {real} "$@"\n',
        encoding="utf-8",
    )
    rsync.chmod(0o755)
    with pytest.raises(RuntimeError, match="link down"):
        _sync(tmp_path, ours, theirs)
    assert theirs.has(entry.declaration_sha256)


def test_parity_sync_is_not_ok_when_a_declaration_blob_is_missing_here(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    entry = _declare(ours, "rec")
    ours.blob_path(entry.declaration_sha256).unlink()
    result = _sync(tmp_path, ours, theirs)
    assert not result.ok
    assert result.missing_required_blobs == (entry.declaration_sha256,)


@pytest.mark.parametrize("chain", ["", "judgements"])
def test_parity_sync_refuses_diverged_chains_and_pushes_nothing(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore], chain: str
) -> None:
    ours, theirs = stores
    _declare(ours, "shared", chain=chain)
    assert _sync(tmp_path, ours, theirs).ok
    _declare(ours, "ours_2", chain=chain)
    _declare(ours, "ours_3", chain=chain)
    _declare(theirs, "theirs_2", chain=chain)
    before = {p.relative_to(theirs.root) for p in theirs.root.rglob("*") if p.is_file()}

    with pytest.raises(ParityStoreError, match="000000000002") as err:
        _sync(tmp_path, ours, theirs)

    assert type(err.value).__name__ == "ParityLedgerForkError"
    after = {p.relative_to(theirs.root) for p in theirs.root.rglob("*") if p.is_file()}
    assert after == before
    assert verify_chain(theirs.root / chain).ok


def test_parity_sync_extends_a_remote_chain_that_is_behind(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    _declare(ours, "one")
    _sync(tmp_path, ours, theirs)
    _declare(ours, "two")
    result = _sync(tmp_path, ours, theirs)
    assert result.ok
    assert result.remote_ahead == {}
    assert _records(theirs) == ["one", "two"]
    assert verify_chain(theirs.root).ok


def test_parity_sync_reports_a_remote_chain_that_is_ahead(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    _declare(ours, "one")
    _sync(tmp_path, ours, theirs)
    _declare(theirs, "two")
    result = _sync(tmp_path, ours, theirs)
    assert result.remote_ahead == {"ledger": 1}
    assert json.loads(json.dumps(result.to_dict()))["remote_ahead"] == {"ledger": 1}
    assert _records(ours) == ["one"]


@pytest.mark.parametrize("broken", ["ours", "theirs"])
def test_parity_sync_refuses_a_chain_with_a_missing_entry(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore], broken: str
) -> None:
    ours, theirs = stores
    _declare(ours, "one")
    _sync(tmp_path, ours, theirs)
    for name in ("two", "three"):
        _declare(ours if broken == "ours" else theirs, name)
    store = ours if broken == "ours" else theirs
    (store.root / "ledger" / "entry_000000000002.parquet").unlink()
    before = sorted(p.name for p in (theirs.root / "ledger").iterdir())

    with pytest.raises(ParityStoreError, match="broken") as err:
        _sync(tmp_path, ours, theirs)

    assert type(err.value).__name__ == "ParityStoreError", "a gap is not a fork"
    assert sorted(p.name for p in (theirs.root / "ledger").iterdir()) == before


def test_parity_sync_refuses_an_unreadable_remote_entry(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    _declare(ours, "one")
    _sync(tmp_path, ours, theirs)
    (theirs.root / "ledger" / "entry_000000000001.parquet").write_bytes(b"truncated")
    with pytest.raises(ParityStoreError, match="unreadable"):
        _sync(tmp_path, ours, theirs)


def test_cli_warns_when_the_remote_chain_is_ahead(
    tmp_path: Path,
    stores: tuple[ParityStore, ParityStore],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bathos.cli_cyclopts import app

    ours, theirs = stores
    _declare(theirs, "only_there")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "demo"\nroot = "{repo}"\n[remotes.box]\nhost = "box"\n'
        f'remote_root = "~/elsewhere"\nparity_store = "{theirs.root}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_PARITY_STORE", str(ours.root))
    app(["parity", "sync", "box"], exit_on_error=False, result_action="return_value")
    assert "1 ledger entry on box is not in the local store" in capsys.readouterr().err




def test_parity_pull_brings_run_receipts_and_never_rewrites_one(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    ours, theirs = stores
    env = theirs.put_bytes(b"env of a parity-run run")
    receipt = theirs.root / "standalone_runs" / "rec" / "run_a.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"runs": [{"id": "run_a", "env_blob_sha256": env}]}), "utf-8")

    assert _sync(tmp_path, ours, theirs).ok
    pulled = ours.root / "standalone_runs" / "rec" / "run_a.json"
    assert pulled.read_bytes() == receipt.read_bytes()
    assert ours.get_bytes(env) == b"env of a parity-run run"

    receipt.write_text(json.dumps({"runs": [{"id": "run_a"}]}), "utf-8")
    before = pulled.read_bytes()
    with pytest.raises(ParityBundleIntegrityError, match="differs between"):
        _sync(tmp_path, ours, theirs)
    assert pulled.read_bytes() == before


def test_a_rewritten_single_receipt_on_the_remote_does_not_block_the_pull(
    tmp_path: Path, stores: tuple[ParityStore, ParityStore]
) -> None:
    """A remote on 0.24.0 rewrites ``<record>.json`` on every ingest."""
    ours, theirs = stores
    single = theirs.root / "standalone_runs" / "rec.json"
    single.parent.mkdir(parents=True)
    for run_id in ("run_a", "run_b", "run_b"):
        single.write_text(json.dumps({"runs": [{"id": run_id}]}), "utf-8")
        assert _sync(tmp_path, ours, theirs).ok
    pulled = sorted(p.name for p in (ours.root / "standalone_runs" / "rec").glob("*.json"))
    assert pulled == ["run_a.json", "run_b.json"]
