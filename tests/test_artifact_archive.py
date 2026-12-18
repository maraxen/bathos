"""Tests for bathos.artifact_archive: stub-in-place archive/restore of script+output
bundles, backed by the archived_items ledger (bathos.archived_items, trust_ledger pattern).
"""

import subprocess
from pathlib import Path

import pytest


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)


def _make_scripted_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Returns (repo_root, script_path, sidecar_path), committed."""
    repo = tmp_path / "proj"
    repo.mkdir()
    _init_repo(repo)

    scripts_dir = repo / "scripts" / "experiments"
    scripts_dir.mkdir(parents=True)
    script = scripts_dir / "run_thing.py"
    script.write_text("print('hello')\n")
    sidecar = scripts_dir / "run_thing.bth.toml"
    sidecar.write_text("[experiment]\nhypothesis = 'h'\n")

    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo, script, sidecar


def test_archive_stubs_tracked_files_and_commits(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle

    repo, script, sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="superseded",
        reason="wrong default",
        superseded_by="run_xyz",
    )

    assert item.stub_commit_sha
    stub_text = script.read_text()
    assert "hello" not in stub_text
    assert item.id in stub_text
    assert "superseded" in stub_text
    assert "run_xyz" in stub_text

    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert len(log.strip().splitlines()) == 2  # init + stub commit


def test_archive_refuses_dirty_tree(tmp_path):
    from bathos.artifact_archive import DirtyTreeError, archive_experiment_bundle

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    script.write_text("print('modified, not committed')\n")

    with pytest.raises(DirtyTreeError):
        archive_experiment_bundle(
            project_root=repo,
            script_path=script,
            catalog_dir=catalog_dir,
            project_slug="testproj",
            verdict="v",
            reason="r",
        )

    # nothing was written to the ledger or committed
    assert not (catalog_dir / "bathos.db").exists()


def test_archive_dry_run_does_not_mutate(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle

    repo, script, sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    original_script_text = script.read_text()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
        dry_run=True,
    )

    assert script.read_text() == original_script_text
    assert item.stub_commit_sha == ""


def test_restore_recovers_exact_bytes(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item

    repo, script, sidecar = _make_scripted_repo(tmp_path)
    original_script_text = script.read_text()
    original_sidecar_text = sidecar.read_text()
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )

    result = restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    assert script.read_text() == original_script_text
    assert sidecar.read_text() == original_sidecar_text
    assert result.restore_commit_sha


def test_restore_recovers_binary_content_exactly(tmp_path):
    """restore's git-show call is deliberately raw-bytes (not the text=True _run_git
    helper) so binary output files (plots, .npz, ...) don't get corrupted by
    locale-dependent text encode/decode during restore -- exercise that path with
    genuinely non-UTF8 bytes, not just text content."""
    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    binary_content = bytes(range(256)) * 4  # non-UTF8 bytes, including embedded nulls
    script.write_bytes(binary_content)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "binary script content"], cwd=repo, check=True)

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    assert script.read_bytes() == binary_content


def test_restore_recovers_bundled_untracked_output(tmp_path):
    """Regression test: restore's bundle-restore path previously ran `git clone` directly
    into the live (non-empty) project_root, which git refuses -- the clone silently failed
    (check=False) while the restore still reported success and the untracked output file
    was never written back. Confirms the fix (clone into a scratch dir, copy bytes into
    place) actually recovers the file, going through restore_archived_item end to end
    rather than only exercising _build_untracked_bundle in isolation."""
    import hashlib

    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    init_catalog(catalog_dir)

    script_sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
    output_rel = "outputs/result.txt"
    output_path = repo / output_rel
    output_path.parent.mkdir(parents=True)
    output_content = b"some untracked result data\n"
    output_path.write_bytes(output_content)
    # deliberately never `git add`ed -- this is the untracked-output case

    write_run(
        Run(
            project_slug="testproj",
            command="python run_thing.py",
            argv=["python", "run_thing.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            script_sha256=script_sha256,
            output_paths=[output_rel],
        ),
        catalog_dir,
    )
    compact(catalog_dir)

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    assert item.bundle_path  # confirms the untracked path was actually bundled
    assert not output_path.exists()  # archived: the untracked file was removed

    result = restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    assert output_path.exists()
    assert output_path.read_bytes() == output_content
    assert str(output_path) in result.restored_paths


def test_restore_falls_back_to_stub_path_with_no_ledger_record(tmp_path):
    """Regression test: restore_archived_item's plan-mandated fresh-clone fallback (parse
    the stub file's own embedded pre_archive_sha when the warm catalog has no record for
    item_id) previously just raised ArchiveError unconditionally -- there was no stub_path
    parameter to actually use it. Simulates a fresh clone by pointing restore at a *separate*
    empty catalog_dir (no ledger record reachable) while passing stub_path explicitly."""
    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    original_script_text = script.read_text()
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    stub_text_before_restore = script.read_text()
    assert item.id in stub_text_before_restore

    empty_catalog_dir = tmp_path / "empty_catalog"  # simulates "no local ~/.bth/catalog/"
    empty_catalog_dir.mkdir()

    result = restore_archived_item(
        project_root=repo,
        item_id=item.id,
        catalog_dir=empty_catalog_dir,
        stub_path=script,
    )

    assert script.read_text() == original_script_text
    assert result.restored_paths


def test_stub_fallback_records_real_project_slug_not_unknown(tmp_path):
    """Regression test: the stub_path fallback previously hardcoded project_slug="unknown"
    on the "restored" ledger event it appends, because _stub_content didn't embed
    project_slug at all. A wrong project_slug on that ledger row would misattribute the
    item under check_archival_candidates's project_slug-scoped query (see the cross-project
    isolation fix). _stub_content now embeds project_slug so the fallback can recover the
    real value."""
    import duckdb

    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item
    from bathos.compact import compact

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="realproj",
        verdict="v",
        reason="r",
    )

    empty_catalog_dir = tmp_path / "empty_catalog"
    empty_catalog_dir.mkdir()
    restore_archived_item(
        project_root=repo,
        item_id=item.id,
        catalog_dir=empty_catalog_dir,
        stub_path=script,
    )
    compact(empty_catalog_dir)

    con = duckdb.connect(str(empty_catalog_dir / "bathos.db"), read_only=True)
    try:
        rows = con.execute(
            "SELECT project_slug FROM archived_items WHERE id = ? AND event = 'restored'",
            [item.id],
        ).fetchall()
    finally:
        con.close()
    assert rows == [("realproj",)]


def test_restore_missing_bundle_leaves_no_partial_writes(tmp_path):
    """Regression test: restore_archived_item previously wrote tracked-path bytes to disk
    (via git show) BEFORE validating the bundle file, so a missing/corrupt bundle left
    tracked files silently reverted-but-uncommitted on disk while the ledger/index still
    reported the item as ARCHIVED. The bundle step now runs first, so a missing bundle must
    raise before touching any tracked-path bytes at all."""
    import hashlib

    from bathos.artifact_archive import (
        BundleNotFoundError,
        archive_experiment_bundle,
        restore_archived_item,
    )
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    init_catalog(catalog_dir)

    script_sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
    output_rel = "outputs/result.txt"
    output_path = repo / output_rel
    output_path.parent.mkdir(parents=True)
    output_path.write_bytes(b"some untracked result data\n")

    write_run(
        Run(
            project_slug="testproj",
            command="python run_thing.py",
            argv=["python", "run_thing.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            script_sha256=script_sha256,
            output_paths=[output_rel],
        ),
        catalog_dir,
    )
    compact(catalog_dir)

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    assert item.bundle_path

    stub_text_before_restore = script.read_text()
    Path(item.bundle_path).unlink()  # simulate a bundle that went missing on this machine

    with pytest.raises(BundleNotFoundError):
        restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    # No partial write: the tracked script must still be the untouched stub, not reverted.
    assert script.read_text() == stub_text_before_restore


def test_restore_tail_failure_raises_registered_error_and_retry_is_idempotent(
    tmp_path, monkeypatch
):
    """Regression test: restore_archived_item's post-restore tail (git commit for the
    restored tracked paths + append_archived_item_record + index regen) is fallible and
    runs AFTER bytes are already correctly written to disk. A failure there must surface as
    a registered ArchiveError -- a raw subprocess.CalledProcessError has no
    errors.py::EXCEPTION_TO_CODE entry and would surface as an unhandled exception at the
    MCP boundary instead of a structured error. And since the recovered bytes are already
    correct on disk when the tail fails, a retry after the underlying cause is fixed must
    succeed rather than getting permanently stuck on git's "nothing to commit" once the
    first attempt already staged/committed as far as it could."""
    from bathos.artifact_archive import (
        ArchiveError,
        archive_experiment_bundle,
        restore_archived_item,
    )

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    original_script_text = script.read_text()
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )

    # Force the tail's `git commit` to fail deterministically. A rejecting pre-commit hook no
    # longer works: since fbba35f8 every archive git call runs with core.hooksPath=/dev/null.
    import subprocess

    import bathos.artifact_archive as aa

    real_run_git = aa._run_git
    reject = {"commit": True}

    def _run_git(args, cwd, check=True):
        if reject["commit"] and args and args[0] == "commit":
            raise subprocess.CalledProcessError(1, ["git", *args], stderr="rejected")
        return real_run_git(args, cwd, check=check)

    monkeypatch.setattr(aa, "_run_git", _run_git)

    with pytest.raises(ArchiveError):
        restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    # Bytes are already correctly restored on disk even though the commit failed.
    assert script.read_text() == original_script_text

    # Fix the underlying cause and retry -- must succeed, not get stuck on "nothing to
    # commit" now that the file is already staged (or already committed) from attempt 1.
    reject["commit"] = False
    result = restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)
    assert result.restore_commit_sha


def test_restore_raises_without_ledger_record_or_stub_path(tmp_path):
    from bathos.artifact_archive import ArtifactNotFoundError, restore_archived_item

    repo, _script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    with pytest.raises(ArtifactNotFoundError):
        restore_archived_item(project_root=repo, item_id="no-such-id", catalog_dir=catalog_dir)


def test_restore_twice_raises(tmp_path):
    from bathos.artifact_archive import (
        ArchiveError,
        archive_experiment_bundle,
        restore_archived_item,
    )

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    with pytest.raises(ArchiveError):
        restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)


def test_archive_writes_generated_index(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="superseded",
        reason="wrong default",
        superseded_by="run_xyz",
    )

    index_path = repo / ".bth" / "ARCHIVE_INDEX.md"
    assert index_path.exists()
    content = index_path.read_text()
    assert item.id in content
    assert "ARCHIVED" in content
    assert "run_xyz" in content
    assert f"bth restore {item.id}" in content


def test_restore_updates_generated_index_to_restored(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle, restore_archived_item

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    restore_archived_item(project_root=repo, item_id=item.id, catalog_dir=catalog_dir)

    content = (repo / ".bth" / "ARCHIVE_INDEX.md").read_text()
    assert "RESTORED" in content
    assert "ARCHIVED" not in content  # latest-wins per id, folded to one line


def test_archive_attaches_git_notes(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="superseded",
        reason="wrong default",
    )

    notes = subprocess.run(
        ["git", "notes", "--ref=bathos-archive", "show", item.stub_commit_sha],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert notes.returncode == 0
    assert item.id in notes.stdout
    assert "wrong default" in notes.stdout


def test_untracked_output_path_packed_into_bundle(tmp_path):
    """Untracked outputs get packed into a git bundle rather than a raw tarball, and the
    bundle round-trips via a plain `git clone` of it."""
    from bathos.artifact_archive import _build_untracked_bundle

    repo, _script, _sidecar = _make_scripted_repo(tmp_path)
    outputs_dir = repo / "outputs"
    outputs_dir.mkdir()
    untracked = outputs_dir / "result.txt"
    untracked.write_text("some result data\n")

    bundle_target = tmp_path / "test.bundle"
    _build_untracked_bundle([untracked], repo, bundle_target)
    assert bundle_target.exists()

    clone_dir = tmp_path / "clone_check"
    r = subprocess.run(
        ["git", "clone", "-q", str(bundle_target), str(clone_dir)],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert (clone_dir / "outputs" / "result.txt").read_text() == "some result data\n"


def test_archived_items_ledger_survives_compact(tmp_path):
    """The cool-tier fragment written by archive_experiment_bundle is re-derivable into
    the warm archived_items table via bth compact -- mirrors trust_ledger's durability
    guarantee (survives even force_rebuild, since compact re-ingests from fragments)."""
    import duckdb

    from bathos.artifact_archive import archive_experiment_bundle
    from bathos.compact import compact

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="superseded",
        reason="wrong default",
    )

    compact(catalog_dir)

    con = duckdb.connect(str(catalog_dir / "bathos.db"), read_only=True)
    try:
        rows = con.execute(
            "SELECT id, event, verdict FROM archived_items WHERE id = ?", [item.id]
        ).fetchall()
    finally:
        con.close()
    assert rows == [(item.id, "archived", "superseded")]


def test_parse_stub_roundtrips_metadata(tmp_path):
    from bathos.artifact_archive import archive_experiment_bundle, parse_stub

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="superseded",
        reason="wrong default",
        superseded_by="run_xyz",
    )

    parsed = parse_stub(script)
    assert parsed is not None
    assert parsed["item_id"] == item.id
    assert parsed["pre_archive_sha"] == item.pre_archive_sha
    assert parsed["superseded_by"] == "run_xyz"


def test_parse_stub_returns_none_for_non_stub_file(tmp_path):
    from bathos.artifact_archive import parse_stub

    plain = tmp_path / "plain.py"
    plain.write_text("print('just a normal script')\n")
    assert parse_stub(plain) is None


# ---------------------------------------------------------------------------
# AC-25: archived_item.recorded write site behind the runlog flag (delivery
# step 2b, wave ii).
# ---------------------------------------------------------------------------


def _read_jsonl_dir(log_dir):
    import json

    lines = []
    if not log_dir.exists():
        return lines
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                lines.append(json.loads(line))
    return lines


def test_append_archived_item_record_flag_off_is_legacy_only(tmp_path):
    from bathos.archived_items import ArchivedItemRecord, append_archived_item_record, latest_status
    from bathos.runlog.writer import reset_writers_for_test

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    record = ArchivedItemRecord(id="item-off", project_slug="prolix", event="archived")
    append_archived_item_record(record, catalog_dir)

    status = latest_status(catalog_dir, "item-off")
    assert status is not None
    assert status.event == "archived"
    frag = catalog_dir / "archived_items" / f"archived_{record.record_id}.parquet"
    assert frag.exists()
    assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    reset_writers_for_test()


def test_append_archived_item_record_flag_on_emits_event_only(tmp_path, monkeypatch):
    from bathos.archived_items import ArchivedItemRecord, append_archived_item_record, latest_status
    from bathos.runlog.writer import reset_writers_for_test

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

    record = ArchivedItemRecord(id="item-on", project_slug="prolix", event="archived")
    append_archived_item_record(record, catalog_dir, cwd=catalog_dir.parent)

    frag = catalog_dir / "archived_items" / f"archived_{record.record_id}.parquet"
    assert not frag.exists()
    assert not (catalog_dir / "bathos.db").exists()  # no legacy warm row/DB written
    status = latest_status(catalog_dir, "item-on")  # read from index.db in log mode
    assert status is not None
    assert status.event == "archived"

    lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
    recorded = [line for line in lines if line["kind"] == "archived_item.recorded"]
    assert len(recorded) == 1
    assert recorded[0]["entity"] == [record.record_id]
    assert recorded[0]["data"]["event"] == "archived"
    assert recorded[0]["data"]["id"] == "item-on"
    reset_writers_for_test()


def test_latest_status_cool_only_and_unpopulated_log_mode_do_not_create_bathos_db(
    tmp_path, monkeypatch
):
    from bathos.archived_items import (
        ArchivedItemRecord,
        latest_status,
        write_archived_item_fragment,
    )

    cool_cat = tmp_path / "cool_cat"
    cool_cat.mkdir()
    write_archived_item_fragment(
        ArchivedItemRecord(id="item-cool", project_slug="prolix", event="archived"),
        cool_cat,
    )
    assert not (cool_cat / "bathos.db").exists()
    st = latest_status(cool_cat, "item-cool")
    assert st is not None and st.event == "archived"
    assert not (cool_cat / "bathos.db").exists()

    empty_log_cat = tmp_path / "empty_log_cat"
    empty_log_cat.mkdir()
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(empty_log_cat))
    assert latest_status(empty_log_cat, "item-missing") is None
    assert not (empty_log_cat / "bathos.db").exists()
    assert not (empty_log_cat / "index.db").exists()


def test_archived_items_15_to_17_col_migration_and_compact_preserves_fields(tmp_path):
    import duckdb

    from bathos.archived_items import (
        _LEDGER,
        ArchivedItemRecord,
        latest_status,
        write_archived_item_fragment,
    )
    from bathos.compact import compact

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    # Seed a legacy 15-column archived_items table
    con = duckdb.connect(str(catalog_dir / "bathos.db"))
    con.execute("""
        CREATE TABLE archived_items (
            id TEXT NOT NULL, project_slug TEXT NOT NULL, event TEXT NOT NULL,
            kind TEXT, paths TEXT, pre_archive_sha TEXT, stub_commit_sha TEXT,
            verdict TEXT, reason TEXT, superseded_by TEXT, bundle_sha256 TEXT,
            bundle_path TEXT, archived_by TEXT, recorded_at TEXT NOT NULL,
            record_id TEXT PRIMARY KEY
        )
    """)
    con.execute(
        "INSERT INTO archived_items VALUES "
        "('legacy-1', 'prolix', 'archived', 'experiment', '[]', '', '', '', '', '', '', '', "
        "'me', '2026-01-01T00:00:00Z', 'rec-legacy-1')"
    )
    con.close()

    # Read-only connection against un-migrated 15-col table uses legacy_columns fallback
    ro = duckdb.connect(str(catalog_dir / "bathos.db"), read_only=True)
    try:
        legacy_rec = _LEDGER.latest_record_using_conn(ro, [("id", "legacy-1")])
        assert legacy_rec is not None
        assert legacy_rec.id == "legacy-1"
        assert legacy_rec.script_sha256 is None
        assert legacy_rec.run_ids == []
    finally:
        ro.close()

    # Write a 17-col fragment with script_sha256 and run_ids and compact()
    sha = "ab" * 32
    write_archived_item_fragment(
        ArchivedItemRecord(
            id="item-17col",
            project_slug="prolix",
            event="archived",
            script_sha256=sha,
            run_ids=["run-1", "run-2"],
        ),
        catalog_dir,
    )
    compact(catalog_dir)

    migrated = latest_status(catalog_dir, "item-17col")
    assert migrated is not None
    assert migrated.script_sha256 == sha
    assert migrated.run_ids == ["run-1", "run-2"]


def test_archive_experiment_bundle_log_mode_decodes_json_output_paths(tmp_path, monkeypatch):
    """Log-mode index.db stores output_paths as a JSON VARCHAR, not a Python list."""
    import hashlib

    import duckdb

    from bathos.artifact_archive import archive_experiment_bundle
    from bathos.index import index_db_path, init_index_schema
    from bathos.runlog.mode import cutover_marker_path
    from bathos.runlog.writer import reset_writers_for_test

    repo, script, _sidecar = _make_scripted_repo(tmp_path)
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    cutover_marker_path(catalog_dir).write_text('{"at":"2026-01-01T00:00:00Z","segments":[]}')
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

    script_sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
    output_rel = "outputs/result.txt"
    output_path = repo / output_rel
    output_path.parent.mkdir(parents=True)
    output_path.write_text("payload\n")
    decoy_bracket = repo / "["
    decoy_letter = repo / "o"
    decoy_bracket.write_text("do-not-touch\n")
    decoy_letter.write_text("do-not-touch\n")

    con = duckdb.connect(str(index_db_path(catalog_dir)))
    try:
        init_index_schema(con)
        con.execute(
            "INSERT INTO runs (id, project_slug, command, script_sha256, output_paths) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                "run-log-1",
                "testproj",
                "python scripts/experiments/run_thing.py",
                script_sha256,
                '["outputs/result.txt"]',
            ],
        )
    finally:
        con.close()

    item = archive_experiment_bundle(
        project_root=repo,
        script_path=script,
        catalog_dir=catalog_dir,
        project_slug="testproj",
        verdict="v",
        reason="r",
    )
    assert output_rel in item.paths
    assert not output_path.exists()
    assert decoy_bracket.exists()
    assert decoy_letter.exists()
    assert not (catalog_dir / "bathos.db").exists()
    reset_writers_for_test()
