"""Tests for the ``manual`` knob extractor and drift integration (WP10b)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors import list_extractors, load_extractor
from bathos.registry.extractors.manual import ManualExtractor
from bathos.registry.extractors.python_ast import DirtyCheckoutError, PinnedCommitMismatchError
from bathos.registry.models import RegistrySnapshot
from bathos.registry.store import save_registry


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_manual_repo(root: Path, *, temp_default: str = "0.8", extra: bool = False) -> tuple[Path, str]:
    repo = root / "cpp_upstream"
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git(["init"], repo)
        _git(["config", "user.email", "test@example.com"], repo)
        _git(["config", "user.name", "Test"], repo)

    lines = [
        'schema_version = "1.0.0"',
        'repo = "cpp_tool"',
        "",
        "[[knobs]]",
        'ref = "cpp_tool__temperature"',
        'type = "float"',
        f'default_repr = "{temp_default}"',
        'source = "src/flags.cpp"',
        "line = 12",
        "resolved = true",
        'help_text = "Sampling temperature"',
    ]
    if extra:
        lines.extend(
            [
                "",
                "[[knobs]]",
                'ref = "cpp_tool__seed"',
                'type = "int"',
                'default_repr = "42"',
                'source = "src/flags.cpp"',
                "line = 18",
                "resolved = true",
            ]
        )
    (repo / "manual_knobs.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(["add", "manual_knobs.toml"], repo)
    _git(["commit", "-m", "manual spec"], repo)
    return repo, _git(["rev-parse", "HEAD"], repo)


def test_manual_extractor_registered_and_sha256_accurate() -> None:
    discovered = list_extractors()
    assert "manual" in discovered
    ext = load_extractor("manual")
    assert isinstance(ext, ManualExtractor)
    expected_sha = hashlib.sha256(
        Path(ManualExtractor.__module__.replace(".", "/") + ".py").read_bytes()
        if False
        else Path(__import__(ManualExtractor.__module__, fromlist=["__file__"]).__file__).read_bytes()
    ).hexdigest()
    assert ext.extractor_sha256() == expected_sha


def test_manual_extractor_toml_json_and_inline_specs(tmp_path: Path) -> None:
    repo, pin = _init_manual_repo(tmp_path)
    ext = ManualExtractor()

    # Default manual_knobs.toml inside checkout
    surf_default = ext.extract(repo, pin, config={"repo": "cpp_tool"})
    assert surf_default.extractor == "manual"
    assert surf_default.commits == {"cpp_tool": pin}
    assert len(surf_default.knobs) == 1
    assert surf_default.knobs[0].is_manual is True
    assert surf_default.knobs[0].ref == "cpp_tool__temperature"
    assert surf_default.knobs[0].default_repr == "0.8"

    # Explicit JSON spec_path with verify_git=False on a non-git dir
    nongit = tmp_path / "nongit"
    nongit.mkdir()
    json_spec = nongit / "knobs.json"
    json_spec.write_text(
        json.dumps(
            {
                "repo": "rust_tool",
                "knobs": [
                    {
                        "ref": "rust_tool__workers",
                        "type": "int",
                        "default_repr": "4",
                        "source": "src/main.rs",
                        "line": 7,
                        "resolved": False,
                        "unresolved_reason": "computed_at_runtime",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    surf_json = ext.extract(
        nongit,
        "1" * 40,
        config={"spec_path": "knobs.json", "verify_git": False},
    )
    assert surf_json.commits == {"rust_tool": "1" * 40}
    assert surf_json.knobs[0].is_manual is True
    assert surf_json.knobs[0].resolved is False
    assert len(surf_json.unresolved) == 1


def test_nc9_manual_extractor_dirty_wrong_commit_and_drift(tmp_path: Path) -> None:
    repo, pin = _init_manual_repo(tmp_path)
    ext = ManualExtractor()

    # Wrong commit fails closed
    with pytest.raises(PinnedCommitMismatchError):
        ext.extract(repo, "0" * 40, config={"repo": "cpp_tool"})

    # Dirty checkout fails closed
    (repo / "manual_knobs.toml").write_text("# dirty\n", encoding="utf-8")
    with pytest.raises(DirtyCheckoutError):
        ext.extract(repo, pin, config={"repo": "cpp_tool"})
    _git(["checkout", "--", "manual_knobs.toml"], repo)

    # Drift pass + hand-edited surface drift(pinned) + upstream_moved
    store_dir = tmp_path / "parity_store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    from bathos.parity.store import ParityStore

    store = ParityStore(store_dir)
    cfg = {"repo": "cpp_tool", "spec_path": "manual_knobs.toml"}
    surf = ext.extract(repo, pin, config=cfg)
    snap = RegistrySnapshot.build(surface=surf, family="cpp_tool")
    save_registry(store, snap, extraction_config=cfg)

    res_pass = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        extractor_name="manual",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_pass.exit_code == 0
    assert res_pass.record.status == "pass"

    # Hand-edited surface on disk triggers drift(pinned) for manual knobs (ignore_manual=False)
    edited_surface = surf.to_dict()
    edited_surface["knobs"][0]["default_repr"] = "999.0"
    edited_path = tmp_path / "edited_surface.json"
    edited_path.write_text(json.dumps(edited_surface), encoding="utf-8")
    res_drift = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        surface_path=edited_path,
        extractor_name="manual",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_drift.exit_code == 1
    assert res_drift.record.status == "drift(pinned)"
    assert res_drift.record.changed_refs == ("cpp_tool__temperature",)

    # Upstream moved detects added manual knob
    repo_head, _head_pin = _init_manual_repo(tmp_path / "moved", temp_default="0.8", extra=True)
    res_moved = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        upstream_checkout=repo_head,
        extractor_name="manual",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res_moved.exit_code == 0
    assert res_moved.record.status == "upstream_moved"
    assert res_moved.record.added_refs == ("cpp_tool__seed",)
    assert len(read_runs(cat_dir)) == 3
