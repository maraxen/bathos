"""``bth run`` in a fresh HOME, export with outputs, import elsewhere, outputs readable (debt 4363)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos import run_bundle
from bathos.cli_cyclopts import app
from bathos.config import ProjectConfig
from bathos.errors import RunBundleInvalidError
from bathos.output_tiers import reference
from bathos.query import list_runs
from bathos.sync import selective_pull_runs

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
    _forget_the_listing(home, run_id)  # with one, a link made after the run has merely appeared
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


def _run_ids(home: Path) -> set[str]:
    fragments = (home / ".bth" / "catalog" / "runs" / "demo").glob("run_*.parquet")
    return {f.stem.removeprefix("run_") for f in fragments}


def _run(repo: Path, home: Path, *outputs: str) -> tuple[str, int]:
    before = _run_ids(home)
    declared = [a for p in outputs for a in ("--output-paths", p)]
    proc = _bth(repo, home, "run", *declared, "--", "python3", "scripts/analysis/mk.py")
    (run_id,) = _run_ids(home) - before
    return run_id, proc.returncode


def _export(repo: Path, home: Path, run_id: str, tar: Path, *more: str):
    return _bth(repo, home, "bundle", "export", run_id, *more, "--out", tar)


def _manifest(tar: Path) -> dict:
    with tarfile.open(tar) as archive:
        return json.load(archive.extractfile("manifest.json"))  # type: ignore[arg-type]


def _without_run_end_record(home: Path, run_id: str) -> None:
    """Make the fragment look like one an older bathos wrote: no hashes from the run's end."""
    fragment = home / ".bth" / "catalog" / "runs" / "demo" / f"run_{run_id}.parquet"
    table = pq.read_table(fragment)
    column = table.schema.get_field_index("output_metadata")
    pq.write_table(table.set_column(column, "output_metadata", pa.array(["[]"])), fragment)


@pytest.mark.parametrize("locked", ["outdir/sub", "outdir/sub/a.txt"])
@pytest.mark.parametrize("mode", [0o000, 0o444])
def test_an_unreadable_folder_or_file_is_named_and_refused(
    tmp_path: Path, locked: str, mode: int
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    home, repo, run_id = _elsewhere(tmp_path)
    target = repo / locked
    if target.is_file() and mode == 0o444:
        pytest.skip("a 0444 file is readable")
    tar = tmp_path / "run.tar"
    target.chmod(mode)
    try:
        refused = _export(repo, home, run_id, tar, "--include-outputs")
    finally:
        target.chmod(0o755)
    said = refused.stdout + refused.stderr
    assert refused.returncode != 0 and not tar.exists(), said
    assert "outdir/sub" in said and "not readable" in said


@pytest.mark.parametrize("compacted", [False, True])
def test_a_file_another_run_overwrote_is_not_shipped_as_this_runs_output(
    tmp_path: Path, compacted: bool
) -> None:
    home, repo, first = _elsewhere(tmp_path)
    script = repo / "scripts" / "analysis" / "mk.py"
    script.write_text(SCRIPT.replace('write_text("hi")', 'write_text("SECOND")'))
    second, code = _run(repo, home, "out.txt", "outdir")
    assert code == 0
    if compacted:
        _ok(_bth(repo, home, "compact"))
    tar = tmp_path / "first.tar"

    refused = _export(repo, home, first, tar, "--include-outputs")
    said = refused.stdout + refused.stderr
    assert refused.returncode != 0 and not tar.exists(), said
    assert "out.txt (changed after the run" in said
    _ok(_export(repo, home, second, tar, "--include-outputs"))


def test_a_hand_edit_after_the_run_is_seen(tmp_path: Path) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    (repo / "out.txt").write_text("edited")
    refused = _export(repo, home, run_id, tmp_path / "run.tar", "--include-outputs")
    assert "out.txt (changed after the run" in refused.stdout + refused.stderr


def test_an_old_run_is_judged_by_times_and_later_runs(tmp_path: Path) -> None:
    home, repo, first = _elsewhere(tmp_path)
    _without_run_end_record(home, first)
    tar = tmp_path / "run.tar"
    _ok(_export(repo, home, first, tar, "--include-outputs"))
    manifest = _manifest(tar)
    assert manifest["outputs"] == []  # nothing claims to date from the run's end
    assert {o["hashed_at"] for o in manifest["extra_outputs"]} == {"export"}

    later = time.time() + 7200
    os.utime(repo / "outdir" / "sub" / "a.txt", (later, later))
    tar.unlink()
    refused = _export(repo, home, first, tar, "--include-outputs")
    said = refused.stdout + refused.stderr
    assert "outdir/sub/a.txt (changed after the run" in said and not tar.exists(), said

    second, _ = _run(repo, home, "out.txt")
    refused = _export(repo, home, first, tar, "--include-outputs")
    assert "out.txt (changed after the run" in refused.stdout + refused.stderr
    assert second[:8] in refused.stdout + refused.stderr


@pytest.mark.parametrize("change", ["overwrite", "compact_between", "compact_first", "old_run"])
def test_importing_the_same_run_again_works(tmp_path: Path, change: str) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    if change == "old_run":
        _without_run_end_record(home, run_id)
    paper = tmp_path / "paper"
    _paper_catalog(repo, home, paper)
    one, two = tmp_path / "one.tar", tmp_path / "two.tar"
    imp = ("bundle", "import")
    into = ("--catalog-dir", paper)

    if change == "compact_first":
        _ok(_bth(repo, home, "compact"))
    _ok(_export(repo, home, run_id, one))
    _ok(_bth(repo, home, *imp, one, *into))
    if change in ("overwrite", "old_run"):
        (repo / "out.txt").write_text("changed")
    if change in ("compact_between", "old_run"):
        _ok(_bth(repo, home, "compact"))
    if change == "compact_first":
        _without_run_end_record(home, run_id)
    _ok(_export(repo, home, run_id, two))
    again = json.loads(_ok(_bth(repo, home, *imp, two, *into)))
    assert again["status"] == "already_present", again
    _ok(_bth(repo, home, "compact", BTH_CATALOG_DIR=str(paper)))
    _ok(_bth(repo, home, *imp, one, *into))


FAILING = "raise SystemExit(1)\n"


def test_a_failed_run_that_never_wrote_its_output_is_exported(tmp_path: Path) -> None:
    home, repo, _ = _elsewhere(tmp_path)
    (repo / "scripts" / "analysis" / "mk.py").write_text(FAILING)
    (repo / "out.txt").unlink()
    run_id, code = _run(repo, home, "out.txt")
    assert code != 0
    tar = tmp_path / "run.tar"
    exported = json.loads(_ok(_export(repo, home, run_id, tar, "--include-outputs")))
    assert [(o["path"], o["reason"][:22]) for o in exported["omitted_outputs"]] == [
        ("out.txt", "not written by the run")
    ]


def test_a_failed_run_does_not_ship_an_older_file_as_its_output(tmp_path: Path) -> None:
    home, repo, _ = _elsewhere(tmp_path)
    (repo / "scripts" / "analysis" / "mk.py").write_text(FAILING)
    earlier = time.time() - 7200
    os.utime(repo / "out.txt", (earlier, earlier))
    run_id, _ = _run(repo, home, "out.txt")
    tar = tmp_path / "run.tar"
    exported = json.loads(_ok(_export(repo, home, run_id, tar, "--include-outputs")))
    assert exported["omitted_outputs"][0]["reason"].startswith("not written by the run")
    assert exported["outputs_count"] == 0


@pytest.mark.parametrize("how", ["gone", "unreadable"])
def test_a_failed_run_that_did_write_its_output_still_refuses(tmp_path: Path, how: str) -> None:
    if how == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads everything")
    home, repo, _ = _elsewhere(tmp_path)
    script = repo / "scripts" / "analysis" / "mk.py"
    script.write_text(SCRIPT + FAILING)
    run_id, code = _run(repo, home, "out.txt")
    assert code != 0
    if how == "gone":
        (repo / "out.txt").unlink()
    else:
        (repo / "out.txt").chmod(0)
    refused = _export(repo, home, run_id, tmp_path / "run.tar", "--include-outputs")
    (repo / "out.txt").exists() and (repo / "out.txt").chmod(0o644)
    assert refused.returncode != 0, refused.stdout


def _fake_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    repo: Path,
    *,
    broken_import: str = "",
) -> tuple[Path, Path]:
    """This machine as the importer; ``ssh`` and ``pull_path`` reach the other HOME."""
    tools = tmp_path / "tools"
    tools.mkdir()
    ssh = tools / "ssh"
    ssh.write_text(
        "#!/bin/bash\n"
        "while [[ $1 == -* ]]; do [[ $1 == -o ]] && shift 2 || shift; done\nshift\n"
        f'export HOME={home}\ncd {repo}\nexec bash -c "$*"\n'
    )
    ssh.chmod(0o755)
    bin_dir = Path(sys.executable).parent
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{bin_dir}{os.pathsep}{os.environ['PATH']}")
    paper_home, paper = tmp_path / "paper_home", tmp_path / "paper"
    paper_home.mkdir()
    _paper_catalog(repo, paper_home, paper)
    monkeypatch.setenv("HOME", str(paper_home))
    monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)

    def fetch(_host: str, remote: str, local: str) -> None:
        source = Path(remote.replace("~", str(home), 1))
        if source.is_dir():
            shutil.copytree(source, local, dirs_exist_ok=True)
        else:
            shutil.copy(source, local)
        if broken_import == "import":
            (Path(local) / "0000.bthbundle").write_bytes(b"not a bundle")

    monkeypatch.setattr("bathos.cluster.pull_path", fetch)
    return paper_home, paper


def _bad_run_leaving_times(home: Path, repo: Path, *outputs: str) -> str:
    """A later run of the same script rewrites the folder; put its times back."""
    kept = repo / "outdir" / "sub" / "a.txt"
    before = kept.stat()
    run_id, _ = _run(repo, home, *outputs)
    os.utime(kept, ns=(before.st_atime_ns, before.st_mtime_ns))
    return run_id


def test_one_bad_run_does_not_stop_a_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, repo, good = _elsewhere(tmp_path)
    bad = _bad_run_leaving_times(home, repo, "out.txt", "never.txt")
    _paper_home, paper = _fake_remote(tmp_path, monkeypatch, home, repo)
    config = ProjectConfig(
        slug="demo", root=repo, remotes={"box": {"host": "box", "remote_root": "x"}}
    )
    result = selective_pull_runs("box", config, paper, run_ids=[bad, good], include_outputs=True)
    assert result["ok"] is False and result["imported_count"] == 1, result["error"]
    assert [f["run_id"] for f in result["failed"]] == [bad]
    assert bad in result["error"] and "never.txt" in result["error"]


def test_export_refuses_what_import_would_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    _forget_the_listing(home, run_id)  # or the files added below are only "appeared"
    (repo / "outdir" / "back\\slash").write_text("x")
    tar = tmp_path / "run.tar"
    refused = _export(repo, home, run_id, tar, "--include-outputs")
    said = refused.stdout + refused.stderr
    assert refused.returncode != 0 and not tar.exists(), said
    assert "back\\slash" in said and "cannot go in a bundle" in said
    (repo / "outdir" / "back\\slash").unlink()

    latin = repo / "outdir" / os.fsdecode(b"bad\xff")
    latin.write_text("x")
    refused = _export(repo, home, run_id, tar, "--include-outputs")
    said = refused.stdout + refused.stderr
    assert refused.returncode != 0 and "bad\\udcff" in said and "cannot go in a bundle" in said, (
        said
    )
    latin.unlink()

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    catalog = home / ".bth" / "catalog"
    for limit, value in (("MAX_MANIFEST_BYTES", 100), ("MAX_MEMBER_COUNT", 2)):
        with monkeypatch.context() as patch:
            patch.setattr(run_bundle, limit, value)
            with pytest.raises(RunBundleInvalidError, match="import would refuse"):
                run_bundle.export_run_bundle(run_id, tar, include_outputs=True, catalog_dir=catalog)
        assert not tar.exists()


def test_an_adopted_file_newer_than_the_run_is_still_shipped(tmp_path: Path) -> None:
    home, repo, _ = _elsewhere(tmp_path)
    catalog = tmp_path / "log"
    _paper_catalog(repo, home, catalog)
    env = {"BTH_CATALOG_DIR": str(catalog)}
    _ok(_bth(repo, home, "run", "--", "python3", "scripts/analysis/mk.py", **env))
    found = json.loads(_ok(_bth(repo, home, "find", **env)))["runs"]
    run_id = max(found, key=lambda r: r["timestamp"])["id"]
    (repo / "cells").mkdir()
    (repo / "cells" / "c.txt").write_text("resumed")
    later = time.time() + 7200
    os.utime(repo / "cells" / "c.txt", (later, later))
    _ok(
        _bth(repo, home, "outputs", "adopt", run_id, "--root", "cells", "--reason", "resume", **env)
    )
    tar = tmp_path / "run.tar"
    export = ("bundle", "export", run_id, "--include-outputs", "--out", tar)
    exported = json.loads(_ok(_bth(repo, home, *export, **env)))
    assert exported["omitted_outputs"] == []
    with tarfile.open(tar) as archive:
        assert "blobs/outputs/cells/c.txt" in archive.getnames()


def test_nothing_past_the_size_limit_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    _forget_the_listing(home, run_id)
    for name in "bcd":
        (repo / "outdir" / "sub" / f"{name}.txt").write_text("x" * 100)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    read: list[str] = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: (read.append(p.name), real(p))[1])
    with pytest.raises(RunBundleInvalidError, match="max_output_bytes"):
        run_bundle.export_run_bundle(
            run_id,
            tmp_path / "run.tar",
            include_outputs=True,
            max_output_bytes=50,
            catalog_dir=home / ".bth" / "catalog",
        )
    assert not {"b.txt", "c.txt", "d.txt"} & set(read), read


@pytest.mark.parametrize("compacted", [False, True])
def test_a_legacy_run_from_a_subdirectory_exports_its_file(tmp_path: Path, compacted: bool) -> None:
    home, repo, _ = _elsewhere(tmp_path)
    sub = repo / "scripts"
    before = _run_ids(home)
    out = ["--output-paths", "out.txt", "--sidecar", "analysis/mk.bth.toml"]
    _ok(_bth(sub, home, "run", *out, "--", "python3", "analysis/mk.py"))
    (run_id,) = _run_ids(home) - before
    if compacted:
        _ok(_bth(sub, home, "compact"))
    exported = json.loads(
        _ok(_export(sub, home, run_id, tmp_path / "run.tar", "--include-outputs"))
    )
    assert (exported["omitted_outputs"], exported["outputs_count"]) == ([], 1)


def test_the_run_end_hash_decides_after_a_migration_too(tmp_path: Path) -> None:
    home, repo, run_id = _elsewhere(tmp_path)
    (repo / "out.txt").write_text("edited")
    _ok(_bth(repo, home, "compact"))
    _paper_catalog(repo, home, home / ".bth" / "catalog") if False else None
    migrate = ("migrate", "--to-log", "--no-scheduler")
    first = _bth(repo, home, *migrate)
    if first.returncode != 0:
        (report,) = set(re.findall(r"\b[0-9a-f]{64}\b", first.stdout + first.stderr))
        _ok(_bth(repo, home, *migrate, "--accept-residual", report))
    refused = _export(repo, home, run_id, tmp_path / "run.tar", "--include-outputs")
    said = refused.stdout + refused.stderr
    assert "out.txt (changed after the run: its SHA-256 is not the one hashed" in said, said


@pytest.mark.parametrize("broken", ["export", "import"])
def test_bth_sync_pull_exits_non_zero_and_keeps_the_good_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    home, repo, good = _elsewhere(tmp_path)
    second = ["out.txt", "never.txt"] if broken == "export" else ["out.txt"]
    bad = _bad_run_leaving_times(home, repo, *second)
    with (repo / ".bth.toml").open("a") as fh:
        fh.write('[remotes.box]\nhost = "box"\nremote_root = "x"\n')
    paper_home, paper = _fake_remote(tmp_path, monkeypatch, home, repo, broken_import=broken)
    code = 0
    try:
        app(
            ["sync", "box", "--pull", "--with-outputs", "--run", bad, "--run", good]
            + ["--catalog-dir", str(paper), "--project-root", str(repo)]
        )
    except SystemExit as exc:
        code = int(exc.code or 0)
    said = capsys.readouterr()
    assert code != 0, said.out + said.err
    assert bad in said.out + said.err
    found = json.loads(_ok(_bth(repo, paper_home, "find", BTH_CATALOG_DIR=str(paper))))["runs"]
    assert [r["id"] for r in found] == [good]


def test_a_new_drift_baseline_keeps_what_the_run_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.checker import rebaseline_run_outputs
    from bathos.query import get_run

    home, repo, run_id = _elsewhere(tmp_path)
    _ok(_bth(repo, home, "compact"))
    (repo / "out.txt").write_text("edited")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    catalog = home / ".bth" / "catalog"
    run = get_run(run_id, catalog)
    assert run is not None
    rebaseline_run_outputs(catalog, run, cwd=repo)
    refused = _export(repo, home, run_id, tmp_path / "run.tar", "--include-outputs")
    assert "out.txt (changed after the run" in refused.stdout + refused.stderr


def _tasks(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    """Three short tasks, one after another, each writing its own file into ``results``."""
    home, repo, _ = _elsewhere(tmp_path)
    (repo / "scripts" / "analysis" / "task.py").write_text(
        "import pathlib, sys\nd = pathlib.Path('results')\nd.mkdir(exist_ok=True)\n"
        "(d / f'task_{sys.argv[1]}.txt').write_text(sys.argv[1])\nprint('{\"n\": 1}')\n"
    )
    ids = []
    for i in "012":
        before = _run_ids(home)
        sidecar = ["--sidecar", "scripts/analysis/mk.bth.toml"]
        command = ["--", "python3", "scripts/analysis/task.py", i]
        _ok(_bth(repo, home, "run", "--output-paths", "results", *sidecar, *command))
        (run_id,) = _run_ids(home) - before
        ids.append(run_id)
    return home, repo, ids


def _forget_the_listing(home: Path, run_id: str) -> None:
    """Make the record what a version without folder listings stored."""
    (path,) = (home / ".bth" / "catalog" / "runs").rglob(f"run_{run_id}.parquet")
    table = pq.read_table(path)
    column = table.schema.get_field_index("output_metadata")
    empty = pa.array(["[]"], type=table.schema.field(column).type)
    pq.write_table(table.set_column(column, table.schema.field(column), empty), path)


def _said(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


@pytest.mark.parametrize("compacted", [False, True])
def test_each_task_exports_its_own_file_from_a_shared_folder(
    tmp_path: Path, compacted: bool
) -> None:
    home, repo, ids = _tasks(tmp_path)
    if compacted:
        _ok(_bth(repo, home, "compact"))
    for i, run_id in enumerate(ids):
        tar = tmp_path / f"{i}.tar"
        exported = json.loads(_ok(_export(repo, home, run_id, tar, "--include-outputs")))
        carried = sorted(o["relpath"] for o in _manifest(tar)["extra_outputs"])
        assert carried == [f"results/task_{n}.txt" for n in range(i + 1)], exported
        later = sorted(o["path"] for o in exported["omitted_outputs"])
        assert later == [f"results/task_{n}.txt" for n in range(i + 1, 3)]
        assert all("appeared after the run" in o["reason"] for o in exported["omitted_outputs"])


@pytest.mark.parametrize("change", ["rewritten", "deleted", "linked"])
def test_a_listed_file_that_changed_still_refuses(tmp_path: Path, change: str) -> None:
    home, repo, ids = _tasks(tmp_path)
    own = repo / "results" / "task_0.txt"
    if change == "rewritten":
        own.write_text("another length")
    else:
        own.unlink()
    if change == "linked":
        own.symlink_to("task_1.txt")
    refused = _export(repo, home, ids[0], tmp_path / "0.tar", "--include-outputs")
    assert refused.returncode != 0
    assert "1 output(s)" in _said(refused), _said(refused)
    assert "results/task_0.txt (" in _said(refused)


def test_without_a_listing_the_flag_keeps_the_unchanged_files(tmp_path: Path) -> None:
    home, repo, ids = _tasks(tmp_path)
    _forget_the_listing(home, ids[1])
    newest = repo / "results" / "task_2.txt"
    refused = _export(repo, home, ids[1], tmp_path / "1.tar", "--include-outputs")
    said = _said(refused)
    assert refused.returncode != 0 and "results/task_2.txt (" in said, said
    assert "task_0.txt (" not in said and "task_1.txt (" not in said, said
    assert "--allow-missing-outputs" in said and "every other file" in said
    assert "outputs adopt" not in said  # there is no such step in a legacy catalog
    tar = tmp_path / "flag.tar"
    _ok(_export(repo, home, ids[1], tar, "--include-outputs", "--allow-missing-outputs"))
    carried = sorted(o["relpath"] for o in _manifest(tar)["extra_outputs"])
    assert carried == ["results/task_0.txt", "results/task_1.txt"], newest


def test_a_folder_too_large_to_list_says_so(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "d"
    folder.mkdir()
    for i in range(3):
        (folder / str(i)).write_text("x")
    monkeypatch.setattr(reference, "FOLDER_LISTING_LIMIT", 2)
    (entry,) = reference.run_end_payload(["d"], [], fs_root=tmp_path, cwd=tmp_path)[
        "output_metadata"
    ]
    assert entry.get("listing") is None and entry["listing_incomplete"] is True


def test_in_a_log_catalog_the_refusal_names_adopt_and_adopt_works(tmp_path: Path) -> None:
    home, repo, ids = _tasks(tmp_path)
    catalog = tmp_path / "paper_catalog"
    _paper_catalog(repo, home, catalog)
    env = {"BTH_CATALOG_DIR": str(catalog)}
    run = ["run", "--output-paths", "results", "--sidecar", "scripts/analysis/mk.bth.toml"]
    _ok(_bth(repo, home, *run, "--", "python3", "scripts/analysis/task.py", "3", **env))
    run_id = max(list_runs(catalog, project="demo"), key=lambda r: r.timestamp).id
    (repo / "results" / "task_3.txt").write_text("another length")
    export = ["bundle", "export", run_id, "--include-outputs", "--out", tmp_path / "3.tar"]
    said = _said(_bth(repo, home, *export, **env))
    assert f"bth outputs adopt {run_id} --root <path>" in said, said
    adopt = ["outputs", "adopt", run_id, "--root", "results/task_3.txt", "--reason", "mine"]
    _ok(_bth(repo, home, *adopt, **env))
    _ok(_bth(repo, home, *export, **env))


def test_a_rewrite_half_a_second_later_is_a_change(tmp_path: Path) -> None:
    home, repo, ids = _tasks(tmp_path)
    own = repo / "results" / "task_0.txt"
    was = own.stat()
    own.write_text("9")  # the same size as before
    os.utime(own, ns=(was.st_atime_ns, was.st_mtime_ns + 500_000_000))
    refused = _export(repo, home, ids[0], tmp_path / "0.tar", "--include-outputs")
    assert refused.returncode != 0 and "results/task_0.txt (changed" in _said(refused)
    # A copy that keeps microseconds is not a change either.
    own.write_text("0")
    os.utime(own, ns=(was.st_atime_ns, was.st_mtime_ns // 1000 * 1000))
    _ok(_export(repo, home, ids[0], tmp_path / "us.tar", "--include-outputs"))
    # Whole seconds are what some archives keep: that alone is not a change.
    own.write_text("0")
    os.utime(own, ns=(was.st_atime_ns, was.st_mtime_ns // 10**9 * 10**9))
    _ok(_export(repo, home, ids[0], tmp_path / "1.tar", "--include-outputs"))


def test_outputs_list_does_not_print_the_folder_listing(tmp_path: Path) -> None:
    home, repo, ids = _tasks(tmp_path)
    _ok(_bth(repo, home, "compact"))
    said = _ok(_bth(repo, home, "outputs", "list", ids[1]))
    assert "results" in said and "listing" not in said, said
