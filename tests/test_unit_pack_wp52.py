"""Tests for WP52 seam: UnitPackReader delegation to cisternal_core.pack, alynxr_cd8e5a9, and schema sync."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import zstandard

from bathos.output_tiers.adopt import hash_outputs
from bathos.output_tiers.archive import build_archive, verify_archive
from bathos.output_tiers.cold import cold_outputs
from bathos.output_tiers.reference import OutputTierError, ReferenceEntry
from bathos.output_tiers.unit_pack_reader import (
    DEFAULT_UNIT_PACK_READER,
    CisternalUnitPackReader,
    InterimUnitPackReader,
    digest_of_unit_members,
    get_unit_pack_backend_info,
)
from tests._fake_myxcel import FakeMyxcel
from tests.test_output_tiers_adopt import RID, World

FIXTURE_ALYNXR = Path(__file__).resolve().parent / "fixtures" / "alynxr_cd8e5a9"
BATHOS_SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "src" / "bathos" / "schemas"
WORKTREE_SRC = str(Path(__file__).resolve().parent.parent / "src")


def _alynxr_content_digest(unit_dir: Path) -> str:
    idx = json.loads((unit_dir / "members.idx.json").read_text(encoding="utf-8"))
    shas = {rel: meta["sha256"] for rel, meta in idx["members"].items()}
    return digest_of_unit_members(shas)


def test_alynxr_cd8e5a9_fixture_reads_via_unit_pack_reader_and_bth_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real alynxr_cd8e5a9 packed unit verifies without unpacking and archives cleanly through bth cold."""
    assert FIXTURE_ALYNXR.is_dir(), f"Missing fixture at {FIXTURE_ALYNXR}"
    w = World(tmp_path)
    unit_rel = "outputs/units/alynxr_cd8e5a9"
    unit_dir = w.root / unit_rel
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    digest = _alynxr_content_digest(unit_dir)

    assert DEFAULT_UNIT_PACK_READER.is_unit_dir(w.root, unit_rel) is True
    info = DEFAULT_UNIT_PACK_READER.read_unit(w.root, unit_rel, digest)
    assert info.storage_schema == "alynxr.unit_pack/1"
    assert info.n_members == 3
    assert info.content_digest == digest

    w.started(RID, declared=True)
    w.run_end(
        [
            {
                "path": str(unit_dir),
                "status": "present",
                "size_bytes": None,
                "mtime_unix": 1.0,
                "sha256": digest,
                "relpath": unit_rel,
                "phase": "run_end",
            }
        ],
        run_id=RID,
    )
    w.finished(RID)
    w.ingest()

    monkeypatch.setenv("BTH_COLD_PROFILE", "coldprof")
    cfg = tmp_path / "myxcel-cfg"
    cfg.mkdir()
    (cfg / "coldprof.toml").write_text('host = "coldhost"\ncold_root = "/cold"\n', encoding="utf-8")
    monkeypatch.setattr("bathos.output_tiers.config.myxcel_config_dir", lambda: cfg)
    fake = FakeMyxcel(tmp_path / "remote")

    def _forbid_decompress(*_args, **_kwargs):
        raise AssertionError("ZstdDecompressor must not run during packed unit verification/cold")

    monkeypatch.setattr(zstandard, "ZstdDecompressor", _forbid_decompress)

    hashed = hash_outputs(w.catalog, RID[:8], worktree_root=str(w.root))
    assert hashed["all_match"] is True
    assert hashed["files"][0]["status"] == "match"

    stg = tmp_path / "stg"
    stg.mkdir()
    ref = {
        unit_rel: ReferenceEntry(
            unit_rel, digest, None, "run_end", "e-alynxr", str(w.root), str(unit_dir)
        )
    }
    built = build_archive(RID, "proj", ref, w.root, stg)
    assert [m["relpath"] for m in built.manifest["files"]] == [
        f"{unit_rel}/alynxr_unit.json",
        f"{unit_rel}/members.idx.json",
        f"{unit_rel}/members.tar.zst",
    ]
    assert built.manifest["units"][0]["storage_schema"] == "alynxr.unit_pack/1"

    cold = cold_outputs(
        w.catalog, RID[:8], dry_run=False, runner=fake, config_dir=cfg, worktree_root=str(w.root)
    )
    assert cold["ok"] is True
    assert cold["dry_run"] is False

    # Verify the uploaded tar.zst using real zstd (restore monkeypatch first)
    monkeypatch.undo()
    remote_files = list((tmp_path / "remote").rglob("*.tar.zst"))
    remote_manifests = list((tmp_path / "remote").rglob("*.manifest.json"))
    assert len(remote_files) == 1 and len(remote_manifests) == 1
    assert verify_archive(remote_files[0], remote_manifests[0]).ok


def test_nc_alynxr_cd8e5a9_tampering_and_incomplete_stamp_refused(tmp_path: Path) -> None:
    unit_rel = "u"
    unit_dir = tmp_path / unit_rel
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    digest = _alynxr_content_digest(unit_dir)

    # 1. Incomplete stamp (complete = False) refused
    stamp = json.loads((unit_dir / "alynxr_unit.json").read_text(encoding="utf-8"))
    stamp["complete"] = False
    (unit_dir / "alynxr_unit.json").write_text(json.dumps(stamp), encoding="utf-8")
    with pytest.raises(OutputTierError) as ei:
        DEFAULT_UNIT_PACK_READER.read_unit(tmp_path, unit_rel, digest)
    assert ei.value.error_code == "outputs_drifted"

    # 2. Tampered record_sha256 refused
    shutil.rmtree(unit_dir)
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    stamp = json.loads((unit_dir / "alynxr_unit.json").read_text(encoding="utf-8"))
    stamp["record_sha256"] = "0" * 64
    (unit_dir / "alynxr_unit.json").write_text(json.dumps(stamp), encoding="utf-8")
    with pytest.raises(OutputTierError) as ei2:
        DEFAULT_UNIT_PACK_READER.read_unit(tmp_path, unit_rel, digest)
    assert ei2.value.error_code == "outputs_drifted"

    # 3. Symlinked members.idx.json refused as symlink_in_outputs
    shutil.rmtree(unit_dir)
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    target = tmp_path / "outside.json"
    target.write_bytes((unit_dir / "members.idx.json").read_bytes())
    (unit_dir / "members.idx.json").unlink()
    (unit_dir / "members.idx.json").symlink_to(target)
    with pytest.raises(OutputTierError) as ei3:
        DEFAULT_UNIT_PACK_READER.read_unit(tmp_path, unit_rel, digest)
    assert ei3.value.error_code == "symlink_in_outputs"


def test_cisternal_unit_pack_reader_delegation_and_offline_fallback(tmp_path: Path) -> None:
    assert InterimUnitPackReader is CisternalUnitPackReader
    try:
        import cisternal_core.pack  # noqa: F401
    except ImportError:
        pytest.skip("cisternal_core not on PYTHONPATH")
    assert get_unit_pack_backend_info()["provider"] == "cisternal-core"

    # Test offline fallback in a subprocess with cisternal_core blocked
    unit_dir = tmp_path / "alynxr_cd8e5a9"
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    digest = _alynxr_content_digest(unit_dir)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.modules['cisternal_core'] = None\n"
        "sys.modules['cisternal_core.pack'] = None\n"
        "from bathos.output_tiers.unit_pack_reader import (\n"
        "    DEFAULT_UNIT_PACK_READER, get_unit_pack_backend_info\n"
        ")\n"
        "assert get_unit_pack_backend_info()['provider'] == 'bathos-fallback'\n"
        f"info = DEFAULT_UNIT_PACK_READER.read_unit(Path({str(tmp_path)!r}), 'alynxr_cd8e5a9', {digest!r})\n"
        "assert info.n_members == 3\n"
        "print('PACK_FALLBACK_OK')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = WORKTREE_SRC
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "PACK_FALLBACK_OK" in proc.stdout


def test_schemas_byte_for_byte_sync_with_cisternal_core() -> None:
    """Verify src/bathos/schemas/*.v1.json match cisternal_core.schemas byte-for-byte."""
    try:
        from cisternal_core import schemas as cisternal_schemas
    except ImportError:
        pytest.skip("cisternal_core not on PYTHONPATH")

    bathos_files = sorted(p.name for p in BATHOS_SCHEMAS_DIR.glob("*.v1.json"))
    assert bathos_files == sorted(cisternal_schemas.SCHEMA_NAMES)
    for name in bathos_files:
        bathos_bytes = (BATHOS_SCHEMAS_DIR / name).read_bytes()
        cisternal_bytes = cisternal_schemas.read_schema_bytes(name)
        assert bathos_bytes == cisternal_bytes, (
            f"Schema drift detected for {name} between bathos and cisternal_core.schemas"
        )


@pytest.mark.parametrize("mode", ["corrupt", "missing", "symlink"])
def test_nc_pack_blob_corruption_missing_and_symlink_refused_and_never_certified_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """P1 #6: Corrupted, missing, or symlinked members.tar.zst is detected by read_unit & hash_outputs."""
    from tests.test_output_tiers_xtrax_unit import _make_xtrax_unit

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    # A. alynxr.fold_unit/1 (alynxr_unit.json) path
    w = World(tmp_path / f"alynxr_{mode}")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(w.catalog))
    unit_rel = "outputs/units/alynxr_cd8e5a9"
    unit_dir = w.root / unit_rel
    shutil.copytree(FIXTURE_ALYNXR, unit_dir)
    digest = _alynxr_content_digest(unit_dir)
    w.started(RID, declared=True)
    w.run_end(
        [
            {
                "path": str(unit_dir),
                "status": "present",
                "size_bytes": None,
                "mtime_unix": 1.0,
                "sha256": digest,
                "relpath": unit_rel,
                "phase": "run_end",
            }
        ],
        run_id=RID,
    )
    w.finished(RID)
    w.ingest()

    pack_file = unit_dir / "members.tar.zst"
    if mode == "corrupt":
        raw = bytearray(pack_file.read_bytes())
        raw[0] ^= 0xFF
        pack_file.write_bytes(bytes(raw))
        want_code = "outputs_drifted"
    elif mode == "missing":
        pack_file.unlink()
        want_code = "outputs_drifted"
    else:
        outside = tmp_path / f"outside_{mode}.tar.zst"
        outside.write_bytes(pack_file.read_bytes())
        pack_file.unlink()
        pack_file.symlink_to(outside)
        want_code = "symlink_in_outputs"

    with pytest.raises(OutputTierError) as ei:
        DEFAULT_UNIT_PACK_READER.read_unit(w.root, unit_rel, digest)
    assert ei.value.error_code == want_code

    hashed = hash_outputs(w.catalog, RID[:8], worktree_root=str(w.root))
    assert hashed["all_match"] is False
    assert hashed["files"][0]["status"] == "drift"

    # B. xtrax.unit/1 (unit.json) path: corrupted, missing & symlinked pack detected
    unit_dir_x = tmp_path / f"xtrax_{mode}" / "u"
    digest_x, _rec = _make_xtrax_unit(unit_dir_x, {"a.txt": b"hello"})
    pack_x = unit_dir_x / "members.tar.zst"
    if mode == "corrupt":
        pack_x.write_bytes(b"corrupted")
        want_x = "outputs_drifted"
    elif mode == "missing":
        pack_x.unlink()
        want_x = "outputs_drifted"
    else:
        outside_x = tmp_path / "outside_x.tar.zst"
        outside_x.write_bytes(pack_x.read_bytes())
        pack_x.unlink()
        pack_x.symlink_to(outside_x)
        want_x = "symlink_in_outputs"
    with pytest.raises(OutputTierError) as ei_x:
        DEFAULT_UNIT_PACK_READER.read_unit(tmp_path / f"xtrax_{mode}", "u", digest_x)
    assert ei_x.value.error_code == want_x
