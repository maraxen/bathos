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
import sysconfig
from pathlib import Path
from typing import Any

import pytest

from bathos.catalog import read_runs
from bathos.cli_cyclopts import app
from bathos.parity.exit_shim import load_loaded_files, store_loaded_files
from bathos.parity.store import ParityStore
from tests import test_parity_report as rpt
from tests._cyclopts_runner import CyclopticRunner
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
NO_RECORD_CAVEAT = "implementation commit confirmed without a loaded-files record"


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
    script_in_impl: bool = False,
    launch_from_worktree: bool = False,
    layout: str = "src",
    sys_path_edit: bool = False,
    record: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """Run a harness script against an installed implementation; return (run fields, heads)."""
    impl = tmp_path / "impl"
    harness = tmp_path / "harness"
    (impl / "src" / "aminx").mkdir(parents=True)
    (harness / "scripts" / "analysis").mkdir(parents=True)
    _init_git_repo(impl)
    _init_git_repo(harness)
    (impl / "src" / "aminx" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    owner = impl if script_in_impl else harness
    script = owner / "scripts" / "analysis" / "measure.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    body = "import aminx\nprint(aminx.VALUE)\n"
    if sys_path_edit:
        vendored = tmp_path / "edited" / "aminx"
        vendored.mkdir(parents=True)
        (vendored / "__init__.py").write_text("VALUE = 3\n", encoding="utf-8")
        body = f"import sys\nsys.path.insert(0, {str(vendored.parent)!r})\n" + body
    script.write_text(body, encoding="utf-8")
    (impl / ".gitignore").write_text("build/\n*.so\n*.pyd\n/wt/\n__pycache__/\n", encoding="utf-8")
    (harness / ".bth.toml").write_text('[project]\nslug = "harness"\nroot = "."\n', encoding="utf-8")
    (impl / ".bth.toml").write_text('[project]\nslug = "impl"\nroot = "."\n', encoding="utf-8")
    impl_head = _commit_all(impl)
    harness_head = _commit_all(harness)
    if dirty:
        (impl / "src" / "aminx" / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")

    import_from = impl / "src"
    if layout == "nested_worktree":
        subprocess.run(
            ["git", "worktree", "add", "-q", "--detach", str(impl / "wt")],
            cwd=impl,
            check=True,
            capture_output=True,
        )
        import_from = impl / "wt" / "src"
    elif layout == "ignored_build":
        import_from = impl / "build" / "lib"
        (import_from / "aminx").mkdir(parents=True)
        (import_from / "aminx" / "__init__.py").write_text("VALUE = 4\n", encoding="utf-8")
    elif layout == "ignored_extension":
        suffix = sysconfig.get_config_var("EXT_SUFFIX")
        (impl / "src" / "aminx" / f"_core{suffix}").write_bytes(b"built from other sources")
    cwd = impl if from_impl or script_in_impl else harness
    if launch_from_worktree:
        cwd = tmp_path / "impl-wt"
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "other", str(cwd)],
            cwd=impl,
            check=True,
            capture_output=True,
        )
        (cwd / "note.txt").write_text("other branch\n", encoding="utf-8")
        _commit_all(cwd)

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
        (site / "_aminx.pth").write_text(f"{import_from}\n", encoding="utf-8")
        (info / "direct_url.json").write_text(
            f'{{"url": "{impl.as_uri()}", "dir_info": {{"editable": true}}}}', encoding="utf-8"
        )
    else:
        (site / "aminx").mkdir()
        (site / "aminx" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "BTH_PARITY_STORE")}
    catalog = tmp_path / "run-catalog"
    env["BTH_CATALOG_DIR"] = str(catalog)
    if record:
        env["BTH_PARITY_STORE"] = str(tmp_path / "run-store")
    if shadow:
        other = tmp_path / "vendored" / "aminx"
        other.mkdir(parents=True)
        (other / "__init__.py").write_text("VALUE = 3\n", encoding="utf-8")
        env["PYTHONPATH"] = str(other.parent)
    proc = subprocess.run(
        [sys.executable, "-m", "bathos.cli_cyclopts", "run", "--", str(python), str(script)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    (run,) = read_runs(catalog)
    fields = {name: getattr(run, name) for name in RUN_FIELDS}
    if record:
        # With a parity store the env blob is kept there, not inline: carry it over as well.
        if not fields["env_blob_inline"]:
            fields["env_blob_inline"] = (
                ParityStore(tmp_path / "run-store").get_bytes(fields["env_blob_sha256"]).decode()
            )
        merged = load_loaded_files(tmp_path / "run-store", run.id)
        assert any(m["module"] == "aminx" for m in merged["modules"]), merged
        fields["loaded_modules"] = merged["modules"]
    return fields, impl_head, harness_head


def _graded_from(tmp_path: Path, mp: pytest.MonkeyPatch, fields: dict[str, Any]) -> Any:
    """Grade *fields* with the run's own loaded modules, or with no loaded-files list at all.

    The shared grading fixture stores a made-up module list for its run; that list is replaced.
    """
    record = tmp_path / "record"
    record.mkdir()
    fields = dict(fields)
    modules = fields.pop("loaded_modules", None)
    seed = rpt.keyed_both_sides

    def _keyed(store: Path, run_id: str, *args: Any, **kwargs: Any) -> Any:
        out = seed(store, run_id, *args, **kwargs)
        merged = load_loaded_files(store, run_id)
        merged["modules"] = modules or []
        merged["coverage"] = "exit_hook_only" if modules else "none"
        target = {"BTH_PARITY_STORE": str(store)}
        assert store_loaded_files(run_id=run_id, merged=merged, cwd=store, environ=target) == "stored"
        return out

    mp.setattr(rpt, "keyed_both_sides", _keyed)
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
    [
        {"editable": False},
        {"dist": "aminx-tools"},
        {"shadow": True},
        {"layout": "nested_worktree"},
        {"layout": "ignored_build"},
        {"layout": "ignored_extension"},
        {"layout": "ignored_extension", "script_in_impl": True},
        {"sys_path_edit": True, "record": True},
    ],
    ids=[
        "wheel",
        "other-package-name",
        "copy-on-pythonpath",
        "nested-worktree",
        "ignored-build-folder",
        "ignored-extension",
        "ignored-extension-in-repo",
        "sys-path-edit-in-script",
    ],
)
def test_unconfirmed_checkout_says_run_script_checkout(tmp_path, seeds, how) -> None:
    fields, _, _ = _real_run(tmp_path, **how)
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    # the run's own commit is that of the checkout holding its script
    assert (block["commit"], block["commit_source"]) == (fields["git_hash"], "run_script_checkout")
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


@pytest.mark.parametrize(
    "script_in_impl", [False, True], ids=["script-elsewhere", "script-in-port"]
)
def test_an_ignored_compiled_library_is_unconfirmed_with_a_store(
    tmp_path, seeds, script_in_impl
) -> None:
    """A library opened with ctypes is never in the loaded-files record."""
    fields, _, _ = _real_run(
        tmp_path, layout="ignored_extension", record=True, script_in_impl=script_in_impl
    )
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert block["commit_source"] == "run_script_checkout"
    assert NOT_CONFIRMED in report["badge"]["t1"]
    decl, _, store, cat = paths
    said = CyclopticRunner().invoke(
        app,
        ["parity", "grade", str(decl), "--parity-store", str(store), "--catalog-dir", str(cat),
         "--out", str(tmp_path / "cli-result.json"), "--no-track"],
    )
    assert said.exit_code == 0, said.output
    assert "compiled library git does not track" in said.stderr
    assert "Commit that file, rerun and regrade" in said.stderr
    from bathos.parity.grader import implementation_commit_notes

    (note,) = implementation_commit_notes(result)
    assert "compiled library git does not track: src/aminx/_core" in note
    assert "rerun" in note


@pytest.mark.parametrize(
    ("reason", "remedy"),
    [
        ("module aminx is not imported from this checkout's own files", "import the package from"),
        ("the check failed: TimeoutExpired: git", "Rerun with the current bathos"),
    ],
)
def test_the_remedy_for_an_unconfirmed_commit_fits_the_reason(reason, remedy) -> None:
    from bathos.parity.grader import implementation_commit_notes

    entry = {
        "run_id": "r1",
        "cited_by_counted_cell": True,
        "implementation_checkout": {"imported": False, "reason": reason},
    }
    (note,) = implementation_commit_notes({"evidence_runs": [entry]})
    assert remedy in note
    assert "Commit that file" not in note


@pytest.mark.parametrize("name", ["_core.so", "libx.so.1.2", "x.dylib", "x.dll", "x.pyd"])
def test_every_kind_of_untracked_library_is_listed_past_the_name_limit(
    tmp_path, monkeypatch, name
) -> None:
    repo = tmp_path / "impl"
    package = repo / "aminx"
    package.mkdir(parents=True)
    _init_git_repo(repo)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (repo / ".gitignore").write_text("*.so*\n*.dylib\n*.dll\n*.pyd\ngen_*.py\n", encoding="utf-8")
    _commit_all(repo)
    for index in range(30):
        (package / f"gen_{index:02d}.py").write_text("", encoding="utf-8")
    (package / name).write_bytes(b"x")
    # the probe is a script that runs on import: load its functions without the call at the end
    probe_path = Path(__file__).parents[1] / "src" / "bathos" / "envcap_probe.py"
    monkeypatch.setenv("BTH_PROBE_OUT", str(tmp_path / "probe.json"))
    probe: dict = {"__name__": "probe_under_test"}
    exec(compile(probe_path.read_text("utf-8").removesuffix("main()\n"), "probe", "exec"), probe)
    out: dict = {"modules": {}, "untracked": [], "native": []}
    probe["_scan_location"]("aminx", package.resolve(), str(repo.resolve()), out)
    assert out["native"] == [f"aminx/{name}"]


@pytest.mark.parametrize(
    "how",
    [{"script_in_impl": True}, {"from_impl": True}, {"launch_from_worktree": True}],
    ids=["port-run-from-its-own-checkout", "launched-inside-port", "launched-from-port-worktree"],
)
@pytest.mark.parametrize("record", [True, False], ids=["record", "no-record"])
def test_port_checkout_is_named_wherever_the_run_starts(tmp_path, seeds, how, record) -> None:
    """The commit is the imported checkout's, with the script inside it or the launch folder in it."""
    fields, impl_head, _ = _real_run(tmp_path, record=record, **how)
    _, result, report, paths = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["status"], block["commit"], block["commit_source"]) == (
        "observed",
        impl_head,
        "implementation_checkout",
    )
    assert block["import_check"] == ("loaded_files" if record else "static")
    assert "run-script checkout" not in report["badge"]["t1"]
    assert (NO_RECORD_CAVEAT in report["badge"]["t1"]) is (not record)
    _verify_both(paths)


def test_dirty_port_run_from_its_own_checkout_is_said(tmp_path, seeds) -> None:
    fields, impl_head, _ = _real_run(tmp_path, script_in_impl=True, dirty=True)
    _, result, _, _ = _graded_from(tmp_path, seeds, fields)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["status"], block["commit"]) == ("dirty", impl_head)
