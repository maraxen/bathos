"""Tests for registry drift checks and both Required NCs (WP10a)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

from bathos.catalog import init_catalog, read_runs
from bathos.parity.store import ParityStore
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors.python_ast import PythonAstConfig, PythonAstExtractor
from bathos.registry.models import KnobEntry, ReferenceSurface, RegistrySnapshot
from bathos.registry.store import list_drift_records, save_registry


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_upstream(root: Path, *, temp_default: float = 0.2, extra_flag: bool = False) -> tuple[Path, str]:
    repo = root / "upstream"
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git(["init"], repo)
        _git(["config", "user.email", "test@example.com"], repo)
        _git(["config", "user.name", "Test"], repo)

    lines = [
        "import argparse",
        "def build():",
        "    p = argparse.ArgumentParser()",
        f"    p.add_argument('--temperature', type=float, default={temp_default})",
        "    p.add_argument('--seed', type=int, default=0)",
    ]
    if extra_flag:
        lines.append("    p.add_argument('--new-knob', action='store_true')")
    lines.append("    return p")
    (repo / "cli.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(["add", "cli.py"], repo)
    _git(["commit", "-m", "commit"], repo)
    return repo, _git(["rev-parse", "HEAD"], repo)


def _setup_registry(
    tmp_path: Path,
    repo: Path,
    pin: str,
    *,
    mutate_surface_fn=None,
) -> tuple[ParityStore, Path, RegistrySnapshot, PythonAstConfig]:
    store = ParityStore(tmp_path / "parity_store")
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    cfg = PythonAstConfig(repo="demo", extract_argparse=True)
    surface = PythonAstExtractor().extract(repo, pin, config=cfg.to_dict())
    if mutate_surface_fn is not None:
        surface = mutate_surface_fn(surface)
    snap = RegistrySnapshot.build(surface=surface, family="demo")
    save_registry(store, snap, extraction_config=cfg.to_dict())
    return store, cat_dir, snap, cfg


def test_drift_pass_writes_immutable_record_and_tracked_run(tmp_path: Path) -> None:
    repo, pin = _init_upstream(tmp_path)
    store, cat_dir, snap, _cfg = _setup_registry(tmp_path, repo, pin)

    res = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res.exit_code == 0
    assert res.record.status == "pass"
    assert res.record.status_detail == "pass"
    assert res.record_path.is_file()
    assert list_drift_records(store, registry_id=snap.registry_id) == [res.record]

    runs = read_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].id == res.bth_run_id
    assert runs[0].exit_code == 0
    assert runs[0].outcome == "pass"
    assert "registry_drift" in runs[0].tags


def test_nc_hand_edited_committed_surface_emits_drift_pinned(tmp_path: Path) -> None:
    repo, pin = _init_upstream(tmp_path)

    # Case A: committed snapshot itself was hand-edited before saving
    def _hand_edit(surface: ReferenceSurface) -> ReferenceSurface:
        edited = []
        for k in surface.knobs:
            if k.ref == "demo_cli__temperature":
                edited.append(replace(k, default_repr="999.0"))
            else:
                edited.append(k)
        return ReferenceSurface(
            commits=surface.commits,
            extractor=surface.extractor,
            extractor_sha256=surface.extractor_sha256,
            knobs=tuple(edited),
        )

    store, cat_dir, snap, _cfg = _setup_registry(tmp_path, repo, pin, mutate_surface_fn=_hand_edit)
    res_a = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_a.exit_code == 1
    assert res_a.record.status == "drift(pinned)"
    assert res_a.record.status_detail == "drift(pinned)"
    assert res_a.record.n_changed == 1
    assert res_a.record.changed_refs == ("demo_cli__temperature",)

    runs = read_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].exit_code == 1
    assert runs[0].outcome == "fail"

    # Case B: clean snapshot in CAS + hand-edited committed reference_surface.json on disk
    store_b, cat_b, snap_b, _ = _setup_registry(tmp_path / "b", repo, pin)
    surface_file = tmp_path / "reference_surface.json"
    edited_b = _hand_edit(snap_b.surface)
    surface_file.write_text(json.dumps(edited_b.to_dict()), encoding="utf-8")

    res_b = run_registry_drift(
        snap_b.registry_id,
        checkout=repo,
        surface_path=surface_file,
        parity_store=store_b.root,
        catalog_dir=cat_b,
    )
    assert res_b.exit_code == 1
    assert res_b.record.status == "drift(pinned)"
    assert res_b.record.changed_refs == ("demo_cli__temperature",)


def test_nc_absent_checkout_records_not_run_tracked_run_nonzero_exit(tmp_path: Path) -> None:
    repo, pin = _init_upstream(tmp_path)
    store, cat_dir, snap, _cfg = _setup_registry(tmp_path, repo, pin)

    res = run_registry_drift(
        snap.registry_id,
        checkout=tmp_path / "does_not_exist",
        parity_store=store.root,
        catalog_dir=cat_dir,
        environ={},
    )
    assert res.exit_code == 1
    assert res.record.status == "not_run"
    assert res.record.status_detail == "not_run(checkout_absent)"
    assert res.record.reason == "checkout_absent"
    assert res.record_path.is_file()

    runs = read_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].id == res.bth_run_id
    assert runs[0].exit_code == 1
    assert runs[0].outcome == "fail"


def test_dirty_and_head_mismatch_fail_closed_as_not_run(tmp_path: Path) -> None:
    repo, pin = _init_upstream(tmp_path)
    store, cat_dir, snap, _cfg = _setup_registry(tmp_path, repo, pin)

    # Dirty checkout
    (repo / "cli.py").write_text("# dirty\n", encoding="utf-8")
    res_dirty = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_dirty.exit_code == 1
    assert res_dirty.record.status == "not_run"
    assert res_dirty.record.status_detail == "not_run(dirty_checkout)"

    # Clean checkout at newer commit without check_upstream_head -> head_mismatch
    _git(["checkout", "--", "cli.py"], repo)
    _init_upstream(tmp_path, temp_default=0.5, extra_flag=True)
    res_head = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_head.exit_code == 1
    assert res_head.record.status == "not_run"
    assert res_head.record.status_detail == "not_run(head_mismatch)"


def test_upstream_moved_reports_added_removed_changed_counts(tmp_path: Path) -> None:
    repo_pinned, pin = _init_upstream(tmp_path / "pinned", temp_default=0.2, extra_flag=False)
    store, cat_dir, snap, _cfg = _setup_registry(tmp_path, repo_pinned, pin)

    # Create upstream checkout at a moved HEAD: remove --seed, change --temperature, add --new-knob
    repo_head = tmp_path / "upstream_head"
    repo_head.mkdir()
    _git(["init"], repo_head)
    _git(["config", "user.email", "test@example.com"], repo_head)
    _git(["config", "user.name", "Test"], repo_head)
    (repo_head / "cli.py").write_text(
        """import argparse
def build():
    p = argparse.ArgumentParser()
    p.add_argument('--temperature', type=float, default=0.7)
    p.add_argument('--new-knob', action='store_true')
    return p
""",
        encoding="utf-8",
    )
    _git(["add", "cli.py"], repo_head)
    _git(["commit", "-m", "moved upstream"], repo_head)

    res = run_registry_drift(
        snap.registry_id,
        checkout=repo_pinned,
        upstream_checkout=repo_head,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res.exit_code == 0
    assert res.record.status == "upstream_moved"
    assert res.record.n_added == 1
    assert res.record.n_removed == 1
    assert res.record.n_changed == 1
    assert res.record.status_detail == "upstream_moved(n_added=1, n_removed=1, n_changed=1)"
    assert res.record.added_refs == ("demo_cli__new_knob",)
    assert res.record.removed_refs == ("demo_cli__seed",)
    assert res.record.changed_refs == ("demo_cli__temperature",)
    assert isinstance(KnobEntry, type)
