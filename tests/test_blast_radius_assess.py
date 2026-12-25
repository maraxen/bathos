"""Blast-radius assessment tests (Phase 1, backlog #4551).

Uses a real throwaway git repo (tmp_path) so git diff/merge-base behavior is exercised
for real, not mocked -- these are exactly the primitives the heuristic-noise pre-mortem
(spec) said to make auditable, so the tests must prove the match_reason/matched_files
fields are actually populated, not just that a bucket assignment happened.
"""

from __future__ import annotations

import subprocess

import pytest

from bathos.blast_radius import assess_blast_radius
from bathos.catalog import init_catalog, write_run
from bathos.checker import hash_dependency_lock
from bathos.schema import Run


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _commit_file(repo, relpath, content, message):
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(["add", relpath], repo)
    _git(["commit", "-m", message], repo)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init"], r)
    _git(["config", "user.email", "test@example.com"], r)
    _git(["config", "user.name", "Test"], r)
    return r


@pytest.fixture
def catalog_dir(tmp_path):
    cat = tmp_path / "catalog"
    init_catalog(cat)
    return cat


def _run(catalog_dir, *, command, argv, git_hash, git_dirty=False):
    r = Run(
        project_slug="proj",
        command=command,
        argv=argv,
        git_hash=git_hash,
        git_branch="main",
        git_dirty=git_dirty,
    )
    write_run(r, catalog_dir)
    return r


class TestCommitAnchor:
    def test_run_predating_fix_is_affected(self, repo, catalog_dir):
        pre_fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "buggy = True\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "buggy = False\n", "fix bug")

        _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=pre_fix_sha,
        )

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        assert report.changed_files == ["scripts/experiments/foo.py"]
        assert len(report.affected) == 1
        assert report.affected[0].matched_files == ["scripts/experiments/foo.py"]
        assert "foo.py" in report.affected[0].reason

    def test_run_at_fix_commit_itself_is_not_affected(self, repo, catalog_dir):
        _commit_file(repo, "scripts/experiments/foo.py", "buggy = True\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "buggy = False\n", "fix bug")

        _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=fix_sha,
        )

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        assert report.affected == []
        assert len(report.unaffected_run_ids) == 1

    def test_run_not_naming_a_changed_module_is_unknown(self, repo, catalog_dir):
        _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "fix bug")

        pre_sha = subprocess.run(
            ["git", "rev-parse", f"{fix_sha}^"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        run2 = _run(
            catalog_dir,
            command="scripts/experiments/bar.py",
            argv=["scripts/experiments/bar.py"],
            git_hash=pre_sha,
        )

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        affected_ids = [m.run_id for m in report.affected]
        assert run2.id not in affected_ids
        # bar.py may import foo.py, and bathos records no imports (debt 4437).
        assert report.unknown_run_ids == [run2.id]
        assert report.unaffected_run_ids == []

    def test_dirty_run_touching_changed_file_is_unverifiable(self, repo, catalog_dir):
        pre_fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "fix bug")

        _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=pre_fix_sha,
            git_dirty=True,
        )

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        assert report.affected == []
        assert len(report.unverifiable) == 1
        assert "DIRTY_RUN" in report.unverifiable[0].reason


class TestCommitRangeAnchor:
    def test_range_boundary_is_range_start(self, repo, catalog_dir):
        base_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "base")
        _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "mid")
        tip_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 3\n", "tip")

        run_at_base = _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=base_sha,
        )

        report = assess_blast_radius(
            catalog_dir, repo, commit_range=f"{base_sha}..{tip_sha}"
        )

        assert report.anchor_kind == "commit_range"
        affected_ids = [m.run_id for m in report.affected]
        assert run_at_base.id in affected_ids

    def test_range_requires_double_dot(self, repo, catalog_dir):
        with pytest.raises(ValueError):
            assess_blast_radius(catalog_dir, repo, commit_range="abc123")

    def test_triple_dot_range_is_rejected(self, repo, catalog_dir):
        """Regression (code-review finding, PR #54): a three-dot 'A...B' range is
        symmetric-difference, not a guarantee that A is an ancestor of B --
        `commit_range.split("..")[0]` would silently use A as the ancestry
        boundary anyway if this weren't rejected, producing a wrong split."""
        base_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "base")
        tip_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "tip")
        with pytest.raises(ValueError, match="two-dot"):
            assess_blast_radius(catalog_dir, repo, commit_range=f"{base_sha}...{tip_sha}")


class TestFileAnchor:
    def test_file_anchor_matches_without_ancestry_check(self, repo, catalog_dir):
        _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")

        run = _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash="deadbeef",  # not even a real sha -- no ancestry check for file anchor
        )

        report = assess_blast_radius(catalog_dir, repo, files=["scripts/experiments/foo.py"])

        assert report.anchor_kind == "file"
        assert len(report.affected) == 1
        assert report.affected[0].run_id == run.id
        assert "no commit ancestry check" in report.affected[0].reason


class TestInputValidation:
    def test_requires_exactly_one_anchor(self, repo, catalog_dir):
        with pytest.raises(ValueError):
            assess_blast_radius(catalog_dir, repo)
        with pytest.raises(ValueError):
            assess_blast_radius(catalog_dir, repo, commit="abc", files=["x.py"])


class TestManyRunsAreNotSilentlyTruncated:
    """Regression (PR #54 review, independent cross-file-tracer finding):
    list_runs()/check_runs() default to limit=50 with NO ORDER BY -- on a catalog
    with more than 50 runs (the stated norm: a solo researcher's catalog spans
    10+ projects over time), assess_blast_radius used to silently drop an
    arbitrary subset instead of considering every run. A dropped run reads as
    "not affected" with no indication anything was omitted -- exactly backwards
    for a tool whose whole purpose is not missing affected runs."""

    def test_every_run_is_accounted_for_past_the_old_default_limit(self, repo, catalog_dir):
        pre_fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "fix bug")

        total_runs = 61  # comfortably past the old default limit=50
        for i in range(total_runs):
            _run(
                catalog_dir,
                command=f"scripts/experiments/filler_{i}.py",
                argv=[f"scripts/experiments/filler_{i}.py"],
                git_hash=pre_fix_sha,
            )

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        total_considered = (
            len(report.affected)
            + len(report.unverifiable)
            + len(report.unknown)
            + len(report.unaffected_run_ids)
        )
        assert total_considered == total_runs, (
            f"expected all {total_runs} runs considered, got {total_considered} -- "
            "list_runs()/check_runs() default limit=50 truncation regression"
        )


class TestProjectFilter:
    """Regression (PR #54 review, independent cross-file-tracer finding):
    assess_blast_radius previously scanned the whole shared catalog with no way
    to scope to one project, unlike other multi-project-aware call sites
    elsewhere in cli.py."""

    def test_project_filter_excludes_other_projects(self, repo, catalog_dir):
        pre_fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "fix bug")

        target = Run(
            project_slug="project-a",
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=pre_fix_sha,
            git_branch="main",
            git_dirty=False,
        )
        write_run(target, catalog_dir)
        other = Run(
            project_slug="project-b",
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash=pre_fix_sha,
            git_branch="main",
            git_dirty=False,
        )
        write_run(other, catalog_dir)

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha, project="project-a")

        affected_ids = [m.run_id for m in report.affected]
        assert target.id in affected_ids
        assert other.id not in affected_ids


class TestFlagInjectionGuard:
    """Regression (PR #54 security audit): a commit/commit_range value starting
    with '-' must be refused before reaching git, not passed through as an
    argv token git could parse as a flag (e.g. --output=<path>, which WRITES
    the diff to an attacker-chosen path instead of comparing revisions)."""

    def test_commit_starting_with_dash_is_rejected(self, repo, catalog_dir):
        with pytest.raises(ValueError, match="flag"):
            assess_blast_radius(catalog_dir, repo, commit="--upload-pack=/tmp/evil")

    def test_commit_range_with_flag_like_whole_value_is_rejected(self, repo, catalog_dir):
        with pytest.raises(ValueError, match="flag"):
            assess_blast_radius(catalog_dir, repo, commit_range="--output=/tmp/pwned..x")

    def test_commit_range_with_flag_like_tip_is_rejected(self, repo, catalog_dir):
        with pytest.raises(ValueError, match="flag"):
            assess_blast_radius(catalog_dir, repo, commit_range="abc123..--evil")


class TestDependencyAnchor:
    """AC-3 (Phase 2a, #4552): dependency-version anchor. Not file-based --
    reuses check_dependency_lock_drift/hash_dependency_lock as-is."""

    def test_run_with_drifted_lock_is_affected(self, repo, catalog_dir):
        (repo / "uv.lock").write_text("old-lock-content\n")
        old_hash = hash_dependency_lock(repo)

        run = Run(
            project_slug="proj",
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash="def456",
            git_branch="main",
            git_dirty=False,
            dependency_lock_sha256=old_hash,
        )
        write_run(run, catalog_dir)

        (repo / "uv.lock").write_text("new-lock-content\n")  # lock changes

        report = assess_blast_radius(catalog_dir, repo, dependency=True)

        assert report.anchor_kind == "dependency"
        affected_ids = [m.run_id for m in report.affected]
        assert run.id in affected_ids

    def test_run_with_no_recorded_lock_hash_is_unverifiable(self, repo, catalog_dir):
        (repo / "uv.lock").write_text("content\n")
        run = _run(
            catalog_dir,
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash="abc123",
        )  # dependency_lock_sha256 defaults to None

        report = assess_blast_radius(catalog_dir, repo, dependency=True)

        assert run.id not in [m.run_id for m in report.affected]
        assert run.id in [m.run_id for m in report.unverifiable]

    def test_run_with_matching_lock_hash_is_unaffected(self, repo, catalog_dir):
        (repo / "uv.lock").write_text("stable-content\n")
        current_hash = hash_dependency_lock(repo)

        run = Run(
            project_slug="proj",
            command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"],
            git_hash="abc123",
            git_branch="main",
            git_dirty=False,
            dependency_lock_sha256=current_hash,
        )
        write_run(run, catalog_dir)

        report = assess_blast_radius(catalog_dir, repo, dependency=True)

        assert run.id in report.unaffected_run_ids

    def test_requires_exactly_one_anchor_including_dependency(self, repo, catalog_dir):
        with pytest.raises(ValueError):
            assess_blast_radius(catalog_dir, repo, commit="abc", dependency=True)


class TestCampaignIdResolution:
    """Regression: bathos.campaigns.add_run_to_campaign only writes the
    campaign_runs junction table -- it does NOT also set the run's own
    campaign_id field. A naive `match.campaign_id = run.campaign_id` read
    (the first implementation of this) silently misses this, the CANONICAL
    way campaigns work in this codebase (bathos.claim.run_union_gate's own
    covering-run query joins campaign_runs, not runs.campaign_id). Caught by
    tests/test_blast_radius_mcp.py's end-to-end propagation test failing with
    campaign_flagged_count == 0 for a run added via add_run_to_campaign."""

    def test_membership_via_campaign_runs_junction_table_alone_is_found(
        self, repo, catalog_dir
    ):
        from bathos.campaigns import add_run_to_campaign, connect_catalog_db, create_campaign
        from bathos.compact import compact as compact_catalog

        pre_fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 1\n", "initial")
        fix_sha = _commit_file(repo, "scripts/experiments/foo.py", "a = 2\n", "fix")

        run = Run(
            project_slug="proj", command="scripts/experiments/foo.py",
            argv=["scripts/experiments/foo.py"], git_hash=pre_fix_sha,
            git_branch="main", git_dirty=False,
            # deliberately NOT setting campaign_id here -- membership comes
            # ONLY from add_run_to_campaign below, the case that broke.
        )
        write_run(run, catalog_dir)
        compact_catalog(catalog_dir)
        db = connect_catalog_db(catalog_dir, read_only=False)
        campaign = create_campaign(db, "camp-x", "proj", "exploration", catalog_dir=catalog_dir)
        add_run_to_campaign(db, campaign.id, run.id, catalog_dir=catalog_dir)
        db.close()

        report = assess_blast_radius(catalog_dir, repo, commit=fix_sha)

        matching = [m for m in report.affected if m.run_id == run.id]
        assert len(matching) == 1
        assert matching[0].campaign_id == campaign.id
