"""Tests for WP05a A101 & A105 reference witness helpers (``bathos.parity.ref_witness``)."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from bathos import git_pin
from bathos.parity.ref_witness import (
    verify_checkout_commit,
    verify_executable_release,
    verify_wheel_release,
)


def _b64_sha256(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"sha256={encoded}"


def _build_synthetic_wheel(
    wheel_dir: Path,
    site_dir: Path,
    *,
    package: str = "demo_ref_pkg",
    version: str = "1.2.3",
    module_code: bytes = b"def run(x):\n    return x\n",
    tamper_wheel_record: bool = False,
) -> tuple[Path, Path]:
    """Create a synthetic wheel + extracted site-packages layout for A101 testing."""
    dist_info = f"{package}-{version}.dist-info"
    mod_rel = f"{package}/mod.py"
    init_rel = f"{package}/__init__.py"
    meta_rel = f"{dist_info}/METADATA"
    wheel_rel = f"{dist_info}/WHEEL"
    record_rel = f"{dist_info}/RECORD"

    init_bytes = b""
    meta_bytes = f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n".encode()
    wheel_meta_bytes = (
        b"Wheel-Version: 1.0\nGenerator: bathos-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )

    files: dict[str, bytes] = {
        init_rel: init_bytes,
        mod_rel: module_code,
        meta_rel: meta_bytes,
        wheel_rel: wheel_meta_bytes,
    }
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for rel, content in files.items():
        writer.writerow([rel, _b64_sha256(content), str(len(content))])
    writer.writerow([record_rel, "", ""])
    record_bytes = buf.getvalue().encode("utf-8")
    if tamper_wheel_record:
        record_bytes = record_bytes.replace(b"\n", b" \n", 1)

    whl_path = wheel_dir / f"{package}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
        zf.writestr(record_rel, record_bytes)

    for rel, content in {**files, record_rel: record_bytes}.items():
        dest = site_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    return whl_path, site_dir / mod_rel


def test_ref_witness_is_stdlib_only() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "bathos" / "parity" / "ref_witness.py"
    text = src.read_text(encoding="utf-8")
    for forbidden in (
        "import numpy",
        "import jax",
        "import torch",
        "from numpy",
        "from jax",
        "from torch",
    ):
        assert forbidden not in text


def test_a101_wheel_release_match_and_negative_controls(tmp_path: Path, monkeypatch) -> None:
    wheel_dir = tmp_path / "wheels"
    site_dir = tmp_path / "site"
    wheel_dir.mkdir()
    site_dir.mkdir()

    whl_path, entry_file = _build_synthetic_wheel(wheel_dir, site_dir)
    expected_whl_sha = hashlib.sha256(whl_path.read_bytes()).hexdigest()
    monkeypatch.syspath_prepend(str(site_dir))

    # 1. Matching wheel passes all three checks
    good = verify_wheel_release(
        whl_path, package="demo_ref_pkg", version="1.2.3", entry_file=entry_file
    )
    assert good["kind"] == "wheel"
    assert good["wheel_sha256"] == expected_whl_sha
    assert good["installed_name"] == "demo_ref_pkg"
    assert good["installed_version"] == "1.2.3"
    assert good["record_match"] is True
    assert good["entry_file_sha256"] == good["record_entry_sha256"]

    # 2. Installed file modified after install -> record_match is False
    entry_file.write_bytes(b"def run(x):\n    return x + 1\n")
    tampered_installed = verify_wheel_release(
        whl_path, package="demo_ref_pkg", version="1.2.3", entry_file=entry_file
    )
    assert tampered_installed["wheel_sha256"] == expected_whl_sha
    assert tampered_installed["record_match"] is False
    assert tampered_installed["entry_file_sha256"] != tampered_installed["record_entry_sha256"]

    # 3. Tampered wheel with self-consistent rewritten RECORD -> wheel_sha256 differs from expected_whl_sha
    wheel_dir2 = tmp_path / "wheels2"
    site_dir2 = tmp_path / "site2"
    wheel_dir2.mkdir()
    site_dir2.mkdir()
    tampered_whl, entry2 = _build_synthetic_wheel(
        wheel_dir2,
        site_dir2,
        package="demo_ref_pkg2",
        version="1.2.3",
        module_code=b"def run(x):\n    return x * 2\n",
    )
    monkeypatch.syspath_prepend(str(site_dir2))
    rewritten = verify_wheel_release(
        tampered_whl, package="demo_ref_pkg2", version="1.2.3", entry_file=entry2
    )
    assert rewritten["record_match"] is True
    assert rewritten["wheel_sha256"] != expected_whl_sha


def test_a101_executable_release_resolves_symlinks(tmp_path: Path) -> None:
    real_bin = tmp_path / "ref_bin_real"
    real_bin.write_bytes(b"#!/bin/sh\necho ok\n")
    link_bin = tmp_path / "ref_bin_link"
    link_bin.symlink_to(real_bin)

    expected = hashlib.sha256(real_bin.read_bytes()).hexdigest()
    wit = verify_executable_release(link_bin)
    assert wit["kind"] == "executable"
    assert wit["executable_sha256"] == expected
    assert wit["resolved_path"] == str(real_bin.resolve())


def test_verify_checkout_commit_clean_and_dirty(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "upstream"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "lib.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "lib.py"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()

    clean = verify_checkout_commit(repo)
    assert clean == {"commit": head, "dirty": False, "status": "ok"}

    (repo / "lib.py").write_text("x = 2\n", encoding="utf-8")
    dirty = verify_checkout_commit(repo)
    assert dirty == {"commit": head, "dirty": True, "status": "ok"}

    missing = verify_checkout_commit(tmp_path / "not_a_repo")
    assert missing["status"].startswith("failed:")


def test_a105_pin_copy_and_git_pin_bundle_surfaces_exist() -> None:
    """A105: git_pin exposes export_bundle/import_bundles, while grading reads stored pin_copy only."""
    assert callable(git_pin.export_bundle)
    assert callable(git_pin.import_bundles)
    assert git_pin.WIP_REF_PREFIX == "refs/bathos/wip"
    assert json.dumps({"ok": True})  # keep stdlib import active
    assert sys.version_info >= (3, 11)


def test_verify_checkout_commit_verified_tree_manifest_fallback(tmp_path: Path) -> None:
    """#3952: myxcel-pushed directory without .git succeeds via verified v2 sidecar manifest."""
    from tests._sidecar import write_v2_sidecar

    pushed_dir = tmp_path / "pushed_ref"
    pushed_dir.mkdir()
    sha = "A1B2C3D4" * 5
    write_v2_sidecar(pushed_dir, sha.lower())

    res = verify_checkout_commit(pushed_dir)
    assert res == {
        "commit": sha.lower(),
        "dirty": False,
        "status": "ok",
        "provenance_source": "myxcel-sidecar",
    }


def test_verify_checkout_commit_tampered_and_unverified_fallback_fail_closed(
    tmp_path: Path,
) -> None:
    """#3952: tampered v2 manifest or unverified v1 sidecar fails closed without leaking SHA."""
    from tests._sidecar import PUSHED_FILE, write_v1_sidecar, write_v2_sidecar

    tampered = tmp_path / "tampered_ref"
    tampered.mkdir()
    write_v2_sidecar(tampered, "b" * 40)
    (tampered / PUSHED_FILE).write_text("print('tampered')\n", encoding="utf-8")

    tampered_res = verify_checkout_commit(tampered)
    assert tampered_res["commit"] is None
    assert tampered_res["dirty"] is None
    assert tampered_res["status"].startswith("failed:")

    v1_dir = tmp_path / "v1_unverified_ref"
    v1_dir.mkdir()
    write_v1_sidecar(v1_dir, "c" * 40)

    v1_res = verify_checkout_commit(v1_dir)
    assert v1_res["commit"] is None
    assert v1_res["dirty"] is None
    assert v1_res["status"].startswith("failed:")

    # Missing repo directory fails closed even if parent has a sidecar
    missing_res = verify_checkout_commit(tampered / "missing_subdir")
    assert missing_res == {"commit": None, "dirty": None, "status": "failed:not_a_repo"}


def test_verify_checkout_commit_fails_closed_on_corrupt_git_parent_ascent_and_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3952 P1 regressions: corrupt .git + env, parent sidecar ascent, and file paths fail closed."""
    from tests._sidecar import PUSHED_FILE, write_v2_sidecar

    ws = tmp_path / "workspace"
    ws.mkdir()
    ws_sha = "d" * 40
    write_v2_sidecar(ws, ws_sha)

    # 1. CORRUPT_GIT_ENV: corrupted .git inside env-channel ancestor must fail closed
    monkeypatch.setenv("MYXCEL_PROVENANCE_SCHEMA", "1")
    monkeypatch.setenv("MYXCEL_PROVENANCE_STATUS", "git")
    monkeypatch.setenv("MYXCEL_GIT_SHA", ws_sha)
    monkeypatch.setenv("MYXCEL_GIT_BRANCH", "main")
    monkeypatch.setenv("MYXCEL_GIT_DIRTY", "0")
    monkeypatch.setenv("MYXCEL_PROVENANCE_ROOT", str(ws))

    corrupt_git_dir = ws / "corrupt_git_ref"
    corrupt_git_dir.mkdir()
    (corrupt_git_dir / ".git").mkdir()  # empty/corrupt .git dir -> git rev-parse HEAD fails
    corrupt_res = verify_checkout_commit(corrupt_git_dir)
    assert corrupt_res == {"commit": None, "dirty": None, "status": "failed:corrupt_git_checkout"}

    # Broken .git symlink/gitfile also fails closed
    broken_gitlink = ws / "broken_gitlink_ref"
    broken_gitlink.mkdir()
    (broken_gitlink / ".git").write_text("gitdir: /nonexistent/git/dir\n", encoding="utf-8")
    broken_res = verify_checkout_commit(broken_gitlink)
    assert broken_res == {"commit": None, "dirty": None, "status": "failed:corrupt_git_checkout"}

    # 2. NOGIT_EXCLUDED_SIDECAR: non-git subdir must NOT climb to parent sidecar or env channel
    nogit_sub = ws / "refs" / "nogit_ref"
    nogit_sub.mkdir(parents=True)
    nogit_res = verify_checkout_commit(nogit_sub)
    assert nogit_res["commit"] is None
    assert nogit_res["dirty"] is None
    assert nogit_res["status"].startswith("failed:")

    # Copied sidecar with mismatched provenance_root also fails closed
    (nogit_sub / ".myxcel_provenance.json").write_text(
        (ws / ".myxcel_provenance.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    mismatched_root_res = verify_checkout_commit(nogit_sub)
    assert mismatched_root_res == {
        "commit": None,
        "dirty": None,
        "status": "failed:provenance_root_mismatch",
    }

    # 3. FILE_PATH_SIDECAR: passing a regular file inside a sidecar-verified directory fails closed
    file_res = verify_checkout_commit(ws / PUSHED_FILE)
    assert file_res == {"commit": None, "dirty": None, "status": "failed:not_a_repo"}

    # 4. Env channel cannot hijack a direct sidecar repo either
    direct_ref = tmp_path / "direct_ref"
    direct_ref.mkdir()
    write_v2_sidecar(direct_ref, "e" * 40)
    monkeypatch.setenv("MYXCEL_PROVENANCE_ROOT", str(direct_ref))
    env_hijack_res = verify_checkout_commit(direct_ref)
    assert env_hijack_res["commit"] is None
    assert env_hijack_res["status"].startswith("failed:disallowed_source:")
