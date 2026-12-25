"""``bth run`` in a fresh HOME, export with outputs, import elsewhere, outputs readable (debt 4363)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

SIDECAR = """[experiment]
hypothesis = "writes its outputs"
[outcomes.pass]
condition = "n = 1"
decision = "keep"
[outcomes.fail]
condition = "n != 1"
decision = "fix"
[result_schema]
n = "int"
"""
SCRIPT = """import json, pathlib
pathlib.Path("out.txt").write_text("hi")
folder = pathlib.Path("outdir/sub")
folder.mkdir(parents=True, exist_ok=True)
(folder / "a.txt").write_text("a")
print(json.dumps({"n": 1}))
"""


def _bth(cwd: Path, home: Path, *args: object, **env: str) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("BTH_", "XDG_"))}
    return subprocess.run(
        [str(Path(sys.executable).parent / "bth"), *map(str, args)],
        cwd=cwd,
        env={**clean, "HOME": str(home), **env},
        capture_output=True,
        text=True,
        timeout=90,
    )


def _ok(proc: subprocess.CompletedProcess[str]) -> str:
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def _elsewhere(tmp_path: Path) -> tuple[Path, Path, str]:
    home, repo = tmp_path / "container_home", tmp_path / "container_repo"
    (repo / "scripts" / "analysis").mkdir(parents=True)
    home.mkdir()
    (repo / ".bth.toml").write_text(f'[project]\nslug = "demo"\nroot = "{repo}"\n')
    (repo / "scripts" / "analysis" / "mk.py").write_text(SCRIPT)
    (repo / "scripts" / "analysis" / "mk.bth.toml").write_text(SIDECAR)
    for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *cmd], cwd=repo, check=True
        )
    out = ["--output-paths", "out.txt", "--output-paths", "outdir"]
    _ok(_bth(repo, home, "run", *out, "--", "python3", "scripts/analysis/mk.py"))
    (fragment,) = (home / ".bth" / "catalog" / "runs" / "demo").glob("run_*.parquet")
    return home, repo, fragment.stem.removeprefix("run_")


def _paper_catalog(repo: Path, home: Path, catalog: Path) -> None:
    migrate = ("migrate", "--to-log", "--no-scheduler")
    catalog.mkdir()
    _bth(repo, home, *migrate, BTH_CATALOG_DIR=str(catalog))
    empty_report = hashlib.sha256(b"").hexdigest()
    _ok(_bth(repo, home, *migrate, "--accept-residual", empty_report, BTH_CATALOG_DIR=str(catalog)))


def test_uncompacted_run_with_a_folder_exports_and_imports_its_outputs(tmp_path: Path) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    tar, paper = tmp_path / "run.tar", tmp_path / "paper"
    export = ("bundle", "export", run_id, "--include-outputs", "--out")
    exported = json.loads(_ok(_bth(repo, home, *export, tar)))
    assert (exported["outputs_count"], exported["omitted_outputs"]) == (2, [])

    _paper_catalog(repo, home, paper)
    into = ("--catalog-dir", paper, "--extract-outputs", tmp_path / "got")
    _ok(_bth(repo, home, "bundle", "import", tar, *into))
    assert (tmp_path / "got" / "out.txt").read_text() == "hi"
    assert (tmp_path / "got" / "outdir" / "sub" / "a.txt").read_text() == "a"


def test_an_output_left_out_is_named_and_refused_unless_accepted(tmp_path: Path) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    (repo / "out.txt").unlink()
    (repo / "outdir" / "link").symlink_to("/etc/hostname")
    tar = tmp_path / "run.tar"
    export = ("bundle", "export", run_id, "--include-outputs", "--out", tar)

    refused = _bth(repo, home, *export)
    assert refused.returncode != 0 and not tar.exists()
    said = refused.stdout + refused.stderr
    assert "out.txt (missing)" in said and "outdir/link (is or passes through a symlink)" in said

    accepted = json.loads(_ok(_bth(repo, home, *export, "--allow-missing-outputs")))
    assert [o["path"] for o in accepted["omitted_outputs"]] == ["out.txt", "outdir/link"]
    with tarfile.open(tar) as archive:
        manifest = json.load(archive.extractfile("manifest.json"))  # type: ignore[arg-type]
    assert manifest["bundle_version"] == 2 and manifest["omitted_outputs"]

    paper = tmp_path / "paper"
    _paper_catalog(repo, home, paper)
    into = ("--catalog-dir", paper, "--extract-outputs", tmp_path / "got")
    imported = json.loads(_ok(_bth(repo, home, "bundle", "import", tar, *into)))
    assert [Path(p).name for p in imported["extracted_outputs"]] == ["a.txt"]
    assert imported["omitted_outputs"] == manifest["omitted_outputs"]


def test_log_mode_run_from_a_subdirectory_exports_its_folder(tmp_path: Path) -> None:
    home, repo, _ = _elsewhere(tmp_path)
    catalog = tmp_path / "container_log"
    _paper_catalog(repo, home, catalog)
    sub = repo / "scripts"
    out = ["--output-paths", "outdir", "--sidecar", "analysis/mk.bth.toml"]
    env = {"BTH_CATALOG_DIR": str(catalog)}
    _ok(_bth(sub, home, "run", *out, "--", "python3", "analysis/mk.py", **env))
    found = json.loads(_ok(_bth(sub, home, "find", **env)))["runs"]
    (run_id,) = [r["id"] for r in found if "analysis/mk.py" in r["command"]]
    tar = tmp_path / "log.tar"
    export = ("bundle", "export", run_id, "--include-outputs", "--out", tar)
    exported = json.loads(_ok(_bth(sub, home, *export, **env)))
    assert (exported["source_mode"], exported["omitted_outputs"]) == ("log", [])
    with tarfile.open(tar) as archive:
        assert "blobs/outputs/scripts/outdir/sub/a.txt" in archive.getnames()
