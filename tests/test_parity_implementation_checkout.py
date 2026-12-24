"""C1: the commit a report names is the implementation's own, or it says it was not confirmed.

Each case is a real ``bth run`` of a script in one git repository (the harness) under an interpreter
that has the implementation, a second git repository, installed. The git, environment and editable
checkout facts that run records are then graded, reported and verified.
"""

# ruff: noqa: F811 - `seeds` is an imported fixture, requested by parameter name
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bathos.catalog import read_runs
from tests.test_parity_implementation_revision import _graded, _verify_both, seeds  # noqa: F401
from tests.test_parity_report import _init_git_repo

RUN_FIELDS = (
    "git_hash",
    "git_dirty",
    "git_provenance_source",
    "env_blob_inline",
    "env_blob_sha256",
)
NOT_CONFIRMED = "implementation commit not confirmed: run-script checkout"


def _commit_all(repo: Path) -> str:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-qm", "code"], cwd=repo, check=True, capture_output=True
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _real_run(
    tmp_path: Path,
    *,
    dist: str = "aminx",
    editable: bool = True,
    dirty: bool = False,
    from_impl: bool = False,
    shadow: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """Run a harness script against an installed implementation; return (run fields, heads)."""
    impl = tmp_path / "impl"
    harness = tmp_path / "harness"
    (impl / "src" / "aminx").mkdir(parents=True)
    (harness / "scripts" / "analysis").mkdir(parents=True)
    _init_git_repo(impl)
    _init_git_repo(harness)
    (impl / "src" / "aminx" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    script = harness / "scripts" / "analysis" / "measure.py"
    script.write_text("import aminx\nprint(aminx.VALUE)\n", encoding="utf-8")
    (harness / ".bth.toml").write_text('[project]\nslug = "harness"\nroot = "."\n', encoding="utf-8")
    (impl / ".bth.toml").write_text('[project]\nslug = "impl"\nroot = "."\n', encoding="utf-8")
    impl_head = _commit_all(impl)
    harness_head = _commit_all(harness)
    if dirty:
        (impl / "src" / "aminx" / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")

    venv = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True
    )
    python = venv / "bin" / "python"
    site = next(venv.glob("lib/python*/site-packages"))
    info = site / f"{dist.replace('-', '_')}-0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: {dist}\nVersion: 0.1\n", encoding="utf-8")
    (info / "top_level.txt").write_text("aminx\n", encoding="utf-8")
    if editable:
        (site / "_aminx.pth").write_text(f"{impl / 'src'}\n", encoding="utf-8")
        (info / "direct_url.json").write_text(
            f'{{"url": "{impl.as_uri()}", "dir_info": {{"editable": true}}}}', encoding="utf-8"
        )
    else:
        (site / "aminx").mkdir()
        (site / "aminx" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "BTH_PARITY_STORE")}
    catalog = tmp_path / "run-catalog"
    env["BTH_CATALOG_DIR"] = str(catalog)
    if shadow:
        other = tmp_path / "vendored" / "aminx"
        other.mkdir(parents=True)
        (other / "__init__.py").write_text("VALUE = 3\n", encoding="utf-8")
        env["PYTHONPATH"] = str(other.parent)
    proc = subprocess.run(
        [sys.executable, "-m", "bathos.cli_cyclopts", "run", "--", str(python), str(script)],
        cwd=impl if from_impl else harness,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    (run,) = read_runs(catalog)
    return {name: getattr(run, name) for name in RUN_FIELDS}, impl_head, harness_head


def _graded_from(tmp_path: Path, mp: pytest.MonkeyPatch, fields: dict[str, Any]) -> Any:
    record = tmp_path / "record"
    record.mkdir()
    return _graded(record, mp, **fields)


def test_editable_checkout_is_named(tmp_path, seeds) -> None:
    fields, impl_head, harness_head = _real_run(tmp_path)
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["status"], block["commit"], block["commit_source"]) == (
        "observed",
        impl_head,
        "implementation_checkout",
    )
    assert fields["git_hash"] == harness_head
    for level in ("t0", "t1"):
        assert f"aminx@{impl_head[:12]} vs " in report["badge"][level]
        assert "run-script checkout" not in report["badge"][level]
    _verify_both(paths)


def test_dirty_implementation_shows_with_a_clean_harness(tmp_path, seeds) -> None:
    fields, impl_head, _ = _real_run(tmp_path, dirty=True)
    assert fields["git_dirty"] is False
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["status"], block["commit"]) == ("dirty", impl_head)
    assert "implementation code had uncommitted changes" in report["badge"]["t1"]
    assert "risk flags (" in report["badge"]["t0"]
    _verify_both(paths)


@pytest.mark.parametrize(
    "how",
    [{"from_impl": True}, {"editable": False}, {"dist": "aminx-tools"}, {"shadow": True}],
    ids=["run-inside-implementation", "wheel", "other-package-name", "copy-on-pythonpath"],
)
def test_unconfirmed_checkout_says_run_script_checkout(tmp_path, seeds, how) -> None:
    fields, _, harness_head = _real_run(tmp_path, **how)
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["commit"], block["commit_source"]) == (harness_head, "run_script_checkout")
    assert "run-script checkout" in report["badge"]["t0"].split(" · ")
    assert NOT_CONFIRMED in report["badge"]["t1"]
    _verify_both(paths)


def test_unconfirmed_is_said_when_declared_equals_measured(tmp_path, seeds) -> None:
    """Harness and declaration in one repository, implementation not in the record."""
    declared, result, report, paths = _graded(tmp_path, seeds, git_hash="HEAD")
    assert result["grade_inputs"]["implementation_revision"]["commit"] == declared
    assert "run-script checkout" in report["badge"]["t0"].split(" · ")
    assert NOT_CONFIRMED in report["badge"]["t1"]
    assert "risk flags (" in report["badge"]["t0"]
    assert "declared at " not in report["badge"]["t1"]
    _verify_both(paths)


def test_dirty_unconfirmed_checkout_still_shows_dirty(tmp_path, seeds) -> None:
    """A second copy on the path, and the installed checkout is dirty."""
    fields, _, _ = _real_run(tmp_path, dirty=True, shadow=True)
    _, result, report, _ = _graded_from(tmp_path, seeds, fields)
    assert result["grade_inputs"]["implementation_revision"]["status"] == "dirty"
    assert "implementation code had uncommitted changes" in report["badge"]["t1"]
    assert NOT_CONFIRMED in report["badge"]["t1"]


def test_run_records_the_script_and_working_folder_repositories(tmp_path) -> None:
    import json

    fields, impl_head, harness_head = _real_run(tmp_path, from_impl=True)
    checkouts = json.loads(fields["env_blob_inline"])["checkouts"]
    assert checkouts["script"]["commit"] == harness_head
    assert checkouts["script"]["git_root"] == str((tmp_path / "harness").resolve())
    assert checkouts["working_dir"]["commit"] == impl_head
    assert checkouts["working_dir"]["git_root"] == str((tmp_path / "impl").resolve())
