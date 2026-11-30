"""Pin-record copy in the parity store, from a real `run_script` (WP12c; spec 261123 §3.11.2).

The copy holds the eight pin fields. They are asserted against literal values for a dirty tree and a
clean one, and cross-checked against the manifest entry that pin_run wrote (a separate source). A
missing store or a failing store is a recorded status and never fails or delays the run.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

import bathos.runner as runner_mod
from bathos.catalog import read_runs
from bathos.git_pin import manifest_entry
from bathos.parity import pin_copy
from bathos.parity.pin_copy import PIN_COPY_FIELDS, PinCopyError, load_pin_copy, store_pin_copy
from bathos.runner import run_script

EIGHT_FIELDS = (
    "dirty",
    "snapshot_mode",
    "wip_commit",
    "wip_ref_ok",
    "run_ref_ok",
    "skipped_paths",
    "ignored_declared_paths",
    "unpinned_reason",
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "probe.py").write_text("import sys\nsys.stdout.write('ok')\n", encoding="utf-8")
    _git(repo, "add", "probe.py")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.delenv("BTH_SEED", raising=False)
    return tmp_path


def _run(repo: Path, catalog: Path) -> int:
    return run_script(
        [sys.executable, str(repo / "probe.py")], "testproj", catalog, [], [], cwd=repo, no_sidecar=True
    )


def _run_id(catalog: Path) -> str:
    (run,) = read_runs(catalog)
    return run.id


def test_dirty_tree_copy_has_the_literal_pin_values(isolated: Path, monkeypatch) -> None:
    store = isolated / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = _make_repo(isolated)
    (repo / "probe.py").write_text((repo / "probe.py").read_text() + "# dirty\n", encoding="utf-8")
    catalog = isolated / "catalog"

    assert _run(repo, catalog) == 0
    run_id = _run_id(catalog)

    copied = load_pin_copy(store, run_id)
    assert tuple(copied) == EIGHT_FIELDS == PIN_COPY_FIELDS
    assert copied["dirty"] is True
    assert copied["snapshot_mode"] == "full"
    assert re.fullmatch(r"[0-9a-f]{40}", copied["wip_commit"])
    assert copied["wip_ref_ok"] is True
    assert copied["run_ref_ok"] is True
    assert copied["skipped_paths"] == []
    assert copied["ignored_declared_paths"] == []
    assert copied["unpinned_reason"] == ""

    # Cross-check against the manifest entry pin_run wrote: a separate source, so not circular.
    entry = manifest_entry(run_id, repo)
    assert entry is not None
    for name in EIGHT_FIELDS:
        assert copied[name] == entry[name], name


def test_clean_tree_copy_has_the_literal_pin_values(isolated: Path, monkeypatch) -> None:
    store = isolated / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = _make_repo(isolated)
    catalog = isolated / "catalog"

    assert _run(repo, catalog) == 0
    run_id = _run_id(catalog)

    copied = load_pin_copy(store, run_id)
    assert copied["dirty"] is False
    assert copied["snapshot_mode"] == "none"
    assert copied["wip_commit"] == ""
    assert copied["wip_ref_ok"] is False
    assert copied["run_ref_ok"] is True
    assert copied["unpinned_reason"] == ""
    entry = manifest_entry(run_id, repo)
    assert entry is not None
    for name in EIGHT_FIELDS:
        assert copied[name] == entry[name], name


def test_child_reads_its_own_run_id_and_it_has_a_pin_entry(isolated: Path, monkeypatch) -> None:
    """A106: the script finds its run id in BTH_CHILD_RUN_ID, and that id has a pin entry."""
    monkeypatch.setenv("BTH_PARITY_STORE", str(isolated / "store"))
    repo = _make_repo(isolated)
    out_file = isolated / "child_saw.txt"
    (repo / "probe.py").write_text(
        "import os\n"
        f"open(r'{out_file}', 'w').write(os.environ.get('BTH_CHILD_RUN_ID', 'MISSING'))\n",
        encoding="utf-8",
    )
    catalog = isolated / "catalog"
    assert _run(repo, catalog) == 0
    run_id = _run_id(catalog)
    assert out_file.read_text(encoding="utf-8") == run_id
    assert manifest_entry(run_id, repo) is not None


def test_no_parity_store_is_a_recorded_status_and_the_run_completes(isolated: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    repo = _make_repo(isolated)
    events: list[tuple[str, dict]] = []
    real_event = runner_mod.event

    def capture(name, **kwargs):
        events.append((name, kwargs))
        return real_event(name, **kwargs)

    monkeypatch.setattr(runner_mod, "event", capture)
    assert _run(repo, isolated / "catalog") == 0
    assert [kw["status"] for name, kw in events if name == "run.pin_copy"] == [pin_copy.STATUS_NO_STORE]


def test_store_failure_never_fails_the_run(isolated: Path, monkeypatch) -> None:
    blocked = isolated / "not-a-dir"
    blocked.write_text("a file where the store directory should be", encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", str(blocked))
    repo = _make_repo(isolated)
    catalog = isolated / "catalog"
    assert _run(repo, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.status == "completed"


def test_failed_copy_is_stored_as_a_status_a_reader_can_find(isolated: Path) -> None:
    store = isolated / "store"
    store.mkdir()
    (store / "pins").mkdir()
    (store / "pins" / "run-9.json").write_text(
        '{"schema": "bathos.pin_copy/1", "run_id": "run-9", "status": "failed:OSError", "pin_sha256": null}',
        encoding="utf-8",
    )
    with pytest.raises(PinCopyError, match="was not stored"):
        load_pin_copy(store, "run-9")


@pytest.mark.parametrize(
    "body",
    [
        "[1, 2]",
        "not json",
        '{"schema": "bathos.pin_copy/1", "run_id": "other", "status": "stored", "pin_sha256": "x"}',
    ],
)
def test_malformed_index_raises_pin_copy_error_not_a_raw_error(isolated: Path, body: str) -> None:
    store = isolated / "store"
    (store / "pins").mkdir(parents=True)
    (store / "pins" / "run-8.json").write_text(body, encoding="utf-8")
    with pytest.raises(PinCopyError):
        load_pin_copy(store, "run-8")


def test_tampered_copy_blob_is_refused(isolated: Path) -> None:
    store = isolated / "store"
    fields = {name: None for name in EIGHT_FIELDS}
    fields.update({"dirty": False, "skipped_paths": [], "ignored_declared_paths": []})
    assert store_pin_copy(run_id="run-2", fields=fields, cwd=isolated, environ={"BTH_PARITY_STORE": str(store)}) == (
        pin_copy.STATUS_STORED
    )
    blob = next(p for p in store.rglob("*") if p.is_file() and p.parent.name != "pins" and p.name != "run-2.json")
    blob.write_bytes(b"tampered")
    with pytest.raises(PinCopyError):
        load_pin_copy(store, "run-2")


def test_copy_refuses_a_field_set_that_is_not_the_eight(isolated: Path) -> None:
    status = store_pin_copy(
        run_id="run-3", fields={"dirty": False}, cwd=isolated, environ={"BTH_PARITY_STORE": str(isolated / "s")}
    )
    assert status.startswith("failed:")
    with pytest.raises(PinCopyError, match="was not stored"):
        load_pin_copy(isolated / "s", "run-3")


def test_unsafe_run_id_is_refused_not_written(isolated: Path) -> None:
    status = store_pin_copy(
        run_id="../escape",
        fields={name: None for name in EIGHT_FIELDS},
        cwd=isolated,
        environ={"BTH_PARITY_STORE": str(isolated / "store")},
    )
    assert status.startswith("failed:")
    assert not (isolated / "escape.json").exists()
