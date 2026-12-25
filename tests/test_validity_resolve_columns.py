"""resolve_validity leaves `output_metadata` out of its runs query for speed; a defect
predicate that names it must still see the value."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from bathos.catalog import init_catalog
from bathos.compact import compact
from bathos.validity import resolve_validity
from tests.test_validity_p1 import _create_sample_run, _make_git_repo


def _setup(tmp_path: Path, condition: str):
    repo = _make_git_repo(tmp_path / "repo")
    lock = repo / "uv.lock"
    lock.write_text('version = 1\nrequires-python = ">=3.13"\n\n[[package]]\nname = "aminx"\nversion = "0.1.0a15"\n')
    subprocess.run(["git", "add", "uv.lock"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "lock"], cwd=repo, check=True)
    c_hash = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    inst = repo / ".bth" / "instruments"
    inst.mkdir(parents=True)
    (inst / "aminx.toml").write_text(
        'schema_version = "1.0.0"\npackage = "aminx"\necosystem = "PyPI"\n\n'
        '[[entries]]\nid = "AMINX-1"\nrevision = 1\nkind = "defect"\nseverity = "void"\n'
        "hide_inferred = false\n"
        'ranges = [ { type = "ECOSYSTEM", events = [{ introduced = "0.1.0a0" }, { fixed = "0.1.0a23" }] } ]\n\n'
        f'[entries.predicate]\ncondition = "{condition}"\ndescription = "d"\n'
    )
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    return repo, cat_dir, c_hash, hashlib.sha256(lock.read_bytes()).hexdigest()


def test_predicate_naming_output_metadata_still_sees_the_value(tmp_path):
    repo, cat_dir, c_hash, lock_sha = _setup(tmp_path, "output_metadata = '[]'")
    run_id = "00000000-0000-0000-0000-0000000000a1"
    _create_sample_run(cat_dir, run_id, git_hash=c_hash, dependency_lock_sha256=lock_sha)
    compact(cat_dir)
    v = resolve_validity([run_id], cat_dir, workspace_root=repo)[run_id]
    # The run stores output_metadata as '[]', so the predicate matches it.
    # Without the extra fetch the field reads as missing and a void defect becomes suspect.
    assert v.state == "void"
    assert v.defect_id == "AMINX-1"
