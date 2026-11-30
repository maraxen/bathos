"""Pin-record copy in the parity store, from a real `run_script` (WP12c; spec 261123 §3.11.2).

The copy must hold the same fields as the run's manifest entry, for a dirty tree and a clean one.
The grader reads the copy. A missing store or a failing store is a recorded status and never fails
or delays the run.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from bathos.catalog import read_runs
from bathos.git_pin import manifest_entry
from bathos.parity import pin_copy
from bathos.parity.pin_copy import PIN_COPY_FIELDS, copy_fields, load_pin_copy, store_pin_copy
from bathos.runner import run_script


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "probe.py").write_text(
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('BTH_RUN_ID', 'MISSING'))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "probe.py")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No inherited parity store or user config: the real ~/.bth and ~/.config stay untouched."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.delenv("BTH_SEED", raising=False)
    return tmp_path


def _run(repo: Path, catalog: Path) -> int:
    return run_script(
        [sys.executable, str(repo / "probe.py")],
        "testproj",
        catalog,
        [],
        [],
        cwd=repo,
        no_sidecar=True,
    )


def _single_run_id(catalog: Path) -> str:
    (run,) = read_runs(catalog)
    return run.id


def test_dirty_tree_copy_matches_the_manifest_entry(isolated_env: Path, monkeypatch) -> None:
    store = isolated_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = _make_repo(isolated_env)
    (repo / "probe.py").write_text(repo.joinpath("probe.py").read_text() + "# dirty\n", encoding="utf-8")
    catalog = isolated_env / "catalog"

    assert _run(repo, catalog) == 0
    run_id = _single_run_id(catalog)

    entry = manifest_entry(run_id, repo)
    assert entry is not None and entry["dirty"] is True
    copied = load_pin_copy(store, run_id)
    assert copied == copy_fields(entry)
    assert copied["dirty"] is True
    assert set(copied) == set(PIN_COPY_FIELDS)


def test_clean_tree_copy_matches_the_manifest_entry(isolated_env: Path, monkeypatch) -> None:
    store = isolated_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = _make_repo(isolated_env)
    catalog = isolated_env / "catalog"

    assert _run(repo, catalog) == 0
    run_id = _single_run_id(catalog)

    entry = manifest_entry(run_id, repo)
    assert entry is not None and entry["dirty"] is False
    copied = load_pin_copy(store, run_id)
    assert copied == copy_fields(entry)
    assert copied["dirty"] is False


def test_child_reads_its_own_run_id(isolated_env: Path, monkeypatch) -> None:
    """A106: the script finds its run id in the environment, and that id has a pin entry."""
    monkeypatch.setenv("BTH_PARITY_STORE", str(isolated_env / "store"))
    repo = _make_repo(isolated_env)
    script = repo / "probe.py"
    out_file = isolated_env / "child_saw.txt"
    script.write_text(
        "import os\n"
        f"open(r'{out_file}', 'w').write(os.environ.get('BTH_RUN_ID', 'MISSING'))\n",
        encoding="utf-8",
    )
    catalog = isolated_env / "catalog"

    assert _run(repo, catalog) == 0
    run_id = _single_run_id(catalog)
    assert out_file.read_text(encoding="utf-8") == run_id
    assert manifest_entry(run_id, repo) is not None


def test_no_parity_store_is_a_recorded_status_and_the_run_completes(
    isolated_env: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    repo = _make_repo(isolated_env)
    catalog = isolated_env / "catalog"
    events: list[tuple[str, dict]] = []

    import bathos.runner as runner_mod

    real_event = runner_mod.event

    def capture(name, **kwargs):
        events.append((name, kwargs))
        return real_event(name, **kwargs)

    monkeypatch.setattr(runner_mod, "event", capture)
    assert _run(repo, catalog) == 0
    statuses = [kw["status"] for name, kw in events if name == "run.pin_copy"]
    assert statuses == [pin_copy.STATUS_NO_STORE]


def test_store_failure_never_fails_the_run(isolated_env: Path, monkeypatch) -> None:
    blocked = isolated_env / "not-a-dir"
    blocked.write_text("a file where the store directory should be", encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", str(blocked))
    repo = _make_repo(isolated_env)
    catalog = isolated_env / "catalog"

    assert _run(repo, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.status == "completed"


def test_store_pin_copy_reports_the_failure_name(isolated_env: Path) -> None:
    blocked = isolated_env / "blocked"
    blocked.write_text("x", encoding="utf-8")
    status = store_pin_copy(
        run_id="run-1",
        pin={"dirty": False},
        cwd=isolated_env,
        environ={"BTH_PARITY_STORE": str(blocked)},
    )
    assert status.startswith("failed:")


def test_unsafe_run_id_is_refused_not_written(isolated_env: Path) -> None:
    status = store_pin_copy(
        run_id="../escape",
        pin={"dirty": False},
        cwd=isolated_env,
        environ={"BTH_PARITY_STORE": str(isolated_env / "store")},
    )
    assert status.startswith("failed:")
    assert not (isolated_env / "escape.json").exists()


def test_load_refuses_a_copy_that_does_not_verify(isolated_env: Path) -> None:
    store = isolated_env / "store"
    status = store_pin_copy(
        run_id="run-2",
        pin={"dirty": True, "snapshot_mode": "full"},
        cwd=isolated_env,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    assert status == pin_copy.STATUS_STORED
    blob = next(p for p in store.rglob("*") if p.is_file() and p.parent.name != "pins" and p.name != "run-2.json")
    blob.write_bytes(b"tampered")
    with pytest.raises(pin_copy.PinCopyError):
        load_pin_copy(store, "run-2")
