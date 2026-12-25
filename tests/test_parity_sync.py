"""Tests for Debt #3951: `bth parity sync <remote>` and `sync_parity_store`."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bathos.cli_cyclopts import app
from bathos.config import ProjectConfig
from bathos.errors import ParityStoreError
from bathos.parity.ledger import KIND_DECLARATION, append_entry
from bathos.parity.store import ParityBundleIntegrityError, ParityStore
from bathos.parity.sync import (
    collect_evidence_referenced_blobs,
    is_remote_store_in_repo,
    sync_parity_store,
)


def _mock_popen_from_remote(*, preserve_symlinks: bool = False):
    """Simulate rsync over SSH between local paths and remote directory."""
    recorded_cmds: list[list[str]] = []

    def _popen(cmd, **_kwargs):
        recorded_cmds.append(list(cmd))
        sep = cmd.index("--")
        src, dst = cmd[sep + 1], cmd[sep + 2]
        files_from = next((a.split("=", 1)[1] for a in cmd if a.startswith("--files-from=")), None)

        def _local_path(spec: str) -> Path:
            if ":" in spec and not spec.startswith("/"):
                _, rpath = spec.split(":", 1)
                parts = shlex.split(rpath)
                unquoted = parts[0] if parts else rpath
                return Path(unquoted.rstrip("/"))
            return Path(spec.rstrip("/"))

        src_dir = _local_path(src)
        dst_dir = _local_path(dst)
        dst_dir.mkdir(parents=True, exist_ok=True)
        xfr = 0

        if files_from is not None:
            for rel in Path(files_from).read_text(encoding="utf-8").splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                sfile = src_dir / rel
                dfile = dst_dir / rel
                if preserve_symlinks and os.path.islink(sfile):
                    dfile.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(os.readlink(sfile), dfile)
                    xfr += 1
                elif sfile.is_file():
                    dfile.parent.mkdir(parents=True, exist_ok=True)
                    if not dfile.exists():
                        shutil.copy2(sfile, dfile)
                        xfr += 1
        elif src_dir.is_dir():
            for dirpath, _dirnames, filenames in os.walk(src_dir, followlinks=False):
                cur = Path(dirpath)
                for fname in filenames:
                    sfile = cur / fname
                    rel = sfile.relative_to(src_dir)
                    dfile = dst_dir / rel
                    dfile.parent.mkdir(parents=True, exist_ok=True)
                    if preserve_symlinks and os.path.islink(sfile):
                        os.symlink(os.readlink(sfile), dfile)
                        xfr += 1
                    elif sfile.is_file() and not sfile.is_symlink() and not dfile.exists():
                        shutil.copy2(sfile, dfile)
                        xfr += 1

        proc = MagicMock()
        proc.returncode = 0
        proc.wait.return_value = 0
        proc.poll.return_value = 0
        proc.stderr = StringIO(f"   100 100% 1.00MB/s 0:00:00 (xfr#{xfr}, to-chk=0/1)\n")
        proc.stdout = StringIO("")
        return proc

    return _popen, recorded_cmds


def _make_project_config(tmp_path: Path, remote_store: str | None = None) -> ProjectConfig:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    rem_cfg: dict[str, str] = {"host": "engaging", "remote_root": "~/projects/demo"}
    if remote_store is not None:
        rem_cfg["parity_store"] = remote_store
    return ProjectConfig(slug="demo", root=repo, remotes={"engaging": rem_cfg})


def test_sync_parity_store_pushes_metadata_and_pulls_evidence_and_blobs(tmp_path: Path) -> None:
    local_root = tmp_path / "local_parity_store"
    remote_root = tmp_path / "remote_parity_store"
    local_store = ParityStore(local_root)
    remote_store = ParityStore(remote_root)

    # Local declarations, ledger, judgements
    (local_root / "declarations" / "rec_1").mkdir(parents=True)
    (local_root / "declarations" / "rec_1" / "first.json").write_text('{"declaration_sha256": "a"}\n', encoding="utf-8")
    for chain_root in (local_root, local_root / "judgements"):
        append_entry(
            chain_root,
            kind=KIND_DECLARATION,
            record_id="rec_1",
            declaration_sha256=local_store.put_bytes(b"declaration"),
            pair_key="p",
            payload={},
        )

    # Remote evidence manifest + referenced CAS blobs (and an unreferenced blob that should NOT be pulled)
    ours_sha = remote_store.put_bytes(b"ours npz bytes")
    ref_sha = remote_store.put_bytes(b"ref npz bytes")
    env_sha = remote_store.put_bytes(b"env blob bytes")
    manifest_body = {
        "schema_version": "cell_evidence.v1",
        "record_id": "rec_1",
        "cell_id": "cell_a",
        "run_id": "run_1",
        "ours_bundle_sha256": ours_sha,
        "reference_bundle_sha256": ref_sha,
        "ref_env_blob_sha256": env_sha,
        "input_sha256": {"ours": [], "reference": []},
    }
    manifest_sha = remote_store.put_bytes(
        (json.dumps(manifest_body, sort_keys=True) + "\n").encode("utf-8")
    )
    unreferenced_sha = remote_store.put_bytes(b"unrelated blob")

    ev_idx = remote_root / "evidence" / "rec_1" / "run_1" / "cell_a.json"
    ev_idx.parent.mkdir(parents=True)
    ev_idx.write_text(json.dumps({"manifest_sha256": manifest_sha, **manifest_body}), encoding="utf-8")

    # Pre-populate env_sha locally to verify existing blobs aren't re-transferred
    local_store.put_bytes(b"env blob bytes")

    cfg = _make_project_config(tmp_path, remote_store=str(remote_root))
    popen_fn, cmds = _mock_popen_from_remote()

    with (
        patch("bathos.parity.sync._ensure_remote_dirs") as mock_mkdir,
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        res = sync_parity_store(
            "engaging",
            config=cfg,
            parity_store=local_root,
        )

    assert mock_mkdir.called
    assert set(res.pushed_dirs) == {"declarations", "ledger", "judgements"}
    assert res.pulled_evidence is True
    assert set(res.pulled_blobs) == {ours_sha, ref_sha, manifest_sha}
    assert res.missing_blobs == ()

    # Verify pushed files landed in remote_store
    assert (remote_root / "declarations" / "rec_1" / "first.json").is_file()
    assert (remote_root / "ledger" / "entry_000000000001.parquet").is_file()
    assert (remote_root / "judgements" / "ledger" / "entry_000000000001.parquet").is_file()

    # Verify evidence + referenced blobs arrived locally, unreferenced did not
    assert (local_root / "evidence" / "rec_1" / "run_1" / "cell_a.json").is_file()
    assert local_store.get_bytes(ours_sha) == b"ours npz bytes"
    assert local_store.get_bytes(ref_sha) == b"ref npz bytes"
    assert local_store.get_bytes(manifest_sha)
    assert not local_store.has(unreferenced_sha)

    # Verify rsync safety flags (no -az/-l symlinks; explicit --no-links)
    for cmd in cmds:
        assert cmd[0] == "rsync"
        assert "-rlptgz" in cmd
        assert "--no-links" in cmd
        assert "-az" not in cmd
        assert "--ignore-existing" in cmd
        assert any("BatchMode=yes" in str(a) for a in cmd)


def test_sync_parity_store_sends_the_import_list_first(tmp_path: Path) -> None:
    local_root, remote_root = tmp_path / "local_store", tmp_path / "remote_store"
    for sub in ("import_provenance", "declarations"):
        (local_root / sub).mkdir(parents=True)
    (local_root / "import_provenance" / "a.json").write_text('{"members": {}}', encoding="utf-8")
    cfg = _make_project_config(tmp_path, remote_store=str(remote_root))
    popen_fn, _ = _mock_popen_from_remote()

    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        res = sync_parity_store("engaging", config=cfg, parity_store=local_root)

    assert res.pushed_dirs == ("import_provenance", "declarations")
    assert (remote_root / "import_provenance" / "a.json").is_file()


def test_sync_parity_store_probes_remote_store_over_ssh_when_unspecified(tmp_path: Path) -> None:
    local_root = tmp_path / "local_store"
    remote_root = tmp_path / "remote_store"
    local_root.mkdir()
    remote_root.mkdir()
    cfg = _make_project_config(tmp_path, remote_store=None)
    popen_fn, _ = _mock_popen_from_remote()

    with (
        patch("bathos.parity.sync.subprocess.run") as mock_ssh,
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        mock_ssh.side_effect = [
            subprocess.CompletedProcess(["ssh"], 0, stdout=json.dumps({"path": str(remote_root)}), stderr=""),
            subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr=""),
        ]
        res = sync_parity_store("engaging", config=cfg, parity_store=local_root)

    assert res.remote_store == str(remote_root)
    assert res.skipped_push_dirs == ("declarations", "ledger", "judgements")


def test_sync_parity_store_negative_controls(tmp_path: Path) -> None:
    cfg = _make_project_config(tmp_path, remote_store="~/parity-store")
    repo_store = cfg.root / ".parity"

    # 1. Local in-repo store refused
    with pytest.raises(ParityStoreError):
        sync_parity_store("engaging", config=cfg, parity_store=repo_store)

    # 2. Remote in-repo store refused
    out_store = tmp_path / "out_store"
    out_store.mkdir()
    with pytest.raises(ParityStoreError, match="in-repo remote parity store"):
        sync_parity_store(
            "engaging",
            config=cfg,
            parity_store=out_store,
            remote_store="~/projects/demo/.parity",
        )
    assert is_remote_store_in_repo(".parity", "~/projects/demo") is True
    assert is_remote_store_in_repo("~/projects/demo/.parity", "~/projects/demo") is True
    assert is_remote_store_in_repo("~/parity-store", "~/projects/demo") is False

    # 3. Unknown remote fails
    with pytest.raises(ValueError, match="not in config"):
        sync_parity_store("unknown", config=cfg, parity_store=out_store)

    # 4. Corrupt pulled blob fails integrity verification AND does NOT poison local_store
    remote_root = tmp_path / "remote_bad"
    remote_store = ParityStore(remote_root)
    good_sha = hashlib.sha256(b"expected").hexdigest()
    bad_blob = remote_store.blob_path(good_sha)
    bad_blob.parent.mkdir(parents=True)
    bad_blob.write_bytes(b"tampered!")
    ev = remote_root / "evidence" / "rec" / "run1" / "cell1.json"
    ev.parent.mkdir(parents=True)
    ev.write_text(json.dumps({"ours_bundle_sha256": good_sha}), encoding="utf-8")

    popen_fn, _ = _mock_popen_from_remote()
    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
        pytest.raises(ParityBundleIntegrityError, match="blob corruption"),
    ):
        sync_parity_store("engaging", config=cfg, parity_store=out_store, remote_store=str(remote_root))

    # Neither the corrupt blob nor the uncommitted evidence manifest may be persisted locally
    local_out_store = ParityStore(out_store)
    assert not local_out_store.has(good_sha)
    assert not (out_store / "evidence" / "rec" / "run1" / "cell1.json").exists()

    # After repairing the remote blob, retrying sync succeeds cleanly
    bad_blob.write_bytes(b"expected")
    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        retry_res = sync_parity_store(
            "engaging", config=cfg, parity_store=out_store, remote_store=str(remote_root)
        )
    assert retry_res.ok is True
    assert local_out_store.get_bytes(good_sha) == b"expected"
    assert (out_store / "evidence" / "rec" / "run1" / "cell1.json").is_file()

    # 5. Remote symlink in evidence/ or blob staging is refused before commit
    sym_store = tmp_path / "sym_out_store"
    sym_store.mkdir()
    sym_remote = tmp_path / "remote_symlink"
    (sym_remote / "evidence" / "rec" / "run1").mkdir(parents=True)
    secret_target = tmp_path / "secret.json"
    secret_target.write_text('{"secret": true}\n', encoding="utf-8")
    (sym_remote / "evidence" / "rec" / "run1" / "leak.json").symlink_to(secret_target)
    sym_popen, _ = _mock_popen_from_remote(preserve_symlinks=True)
    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (sym_popen(c), MagicMock(is_set=lambda: False))),
        pytest.raises(ParityBundleIntegrityError, match="Refusing symlink"),
    ):
        sync_parity_store("engaging", config=cfg, parity_store=sym_store, remote_store=str(sym_remote))
    assert not (sym_store / "evidence" / "rec" / "run1" / "leak.json").exists()

    # 6. Missing required CAS blob sets ok=False and records missing_required_blobs
    miss_store = tmp_path / "miss_out_store"
    miss_store.mkdir()
    miss_remote = tmp_path / "remote_missing_blob"
    missing_sha = "f" * 64
    miss_ev = miss_remote / "evidence" / "rec" / "run1" / "c.json"
    miss_ev.parent.mkdir(parents=True)
    miss_ev.write_text(json.dumps({"ours_bundle_sha256": missing_sha}), encoding="utf-8")
    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        miss_res = sync_parity_store(
            "engaging", config=cfg, parity_store=miss_store, remote_store=str(miss_remote)
        )
    assert miss_res.ok is False
    assert miss_res.missing_required_blobs == (missing_sha,)


def test_sync_quotes_remote_paths_with_spaces_and_tilde(tmp_path: Path) -> None:
    from bathos.cluster_catalog import _quote_remote_dest

    assert _quote_remote_dest("~") == "${HOME}"
    assert _quote_remote_dest("~/my store/evidence/") == "${HOME}/'my store/evidence/'"
    assert _quote_remote_dest("/scratch/my store") == "'/scratch/my store'"

    local_root = tmp_path / "local_store"
    remote_root = tmp_path / "remote store with spaces"
    local_root.mkdir()
    remote_root.mkdir()
    cfg = _make_project_config(tmp_path, remote_store=str(remote_root))
    popen_fn, cmds = _mock_popen_from_remote()

    with (
        patch("bathos.parity.sync._ensure_remote_dirs"),
        patch("bathos.parity.sync._popen_rsync_watchdog", side_effect=lambda c: (popen_fn(c), MagicMock(is_set=lambda: False))),
    ):
        res = sync_parity_store("engaging", config=cfg, parity_store=local_root)

    assert res.ok is True
    assert any(f"engaging:{shlex.quote(str(remote_root) + '/evidence/')}" in c for c in cmds)


def test_collect_evidence_referenced_blobs_ignores_non_cas_digests(tmp_path: Path) -> None:
    ev_root = tmp_path / "evidence" / "rec1" / "run1"
    ev_root.mkdir(parents=True)
    ours_sha = "a" * 64
    arr_digest = "b" * 64
    w_sha = "c" * 64
    (ev_root / "c1.json").write_text(
        json.dumps(
            {
                "ours_bundle_sha256": ours_sha,
                "ours_arrays": {"x": {"canonical_digest": arr_digest, "dtype": "float32", "shape": [2]}},
                "witnesses": {"ours": {"env_blob_sha256": w_sha}},
            }
        ),
        encoding="utf-8",
    )
    req, all_shas = collect_evidence_referenced_blobs(tmp_path / "evidence")
    assert req == {ours_sha}
    assert all_shas == {ours_sha, w_sha}
    assert arr_digest not in all_shas


def test_cli_parity_sync_dry_run_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".bth.toml").write_text(
        '[project]\nslug = "demo"\nroot = "' + str(repo) + '"\n'
        '[remotes.engaging]\nhost = "engaging"\nremote_root = "~/projects/demo"\nparity_store = "~/parity-store"\n',
        encoding="utf-8",
    )
    local_store = tmp_path / "local_parity"
    (local_store / "declarations").mkdir(parents=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_PARITY_STORE", str(local_store))

    app(["parity", "sync", "engaging", "--dry-run", "--json"], exit_on_error=False)
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["remote"] == "engaging"
    assert out["remote_store"] == "~/parity-store"
    assert out["pushed_dirs"] == ["declarations"]
