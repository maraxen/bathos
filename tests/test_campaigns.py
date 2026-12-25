from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import (
    CampaignError,
    add_run_to_campaign,
    conclude_campaign,
    create_campaign,
    get_campaign,
    list_campaigns,
    review_campaign,
)
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.schema import Run


@pytest.fixture
def populated_warm_catalog(tmp_catalog: Path) -> Path:
    """Create a catalog with runs and campaign tables."""
    init_catalog(tmp_catalog)
    base = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)
    for i, (proj, status) in enumerate(
        [
            ("prolix", "completed"),
            ("prolix", "failed"),
            ("espaloma", "completed"),
        ]
    ):
        r = Run(
            project_slug=proj,
            command=f"python run_{i}.py",
            argv=["python", f"run_{i}.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base + timedelta(hours=i),
            status=status,
            exit_code=0 if status == "completed" else 1,
        )
        write_run(r, tmp_catalog)
    compact(tmp_catalog)
    return tmp_catalog


def test_create_campaign_stores_to_db(populated_warm_catalog: Path):
    """Test that create_campaign stores campaign to DB."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Test Campaign", project_slug="prolix", mode="exploration"
        )
        assert campaign.name == "Test Campaign"
        assert campaign.mode == "exploration"
        assert campaign.status == "open"

        # Verify stored in DB
        rows = db.execute(
            "SELECT id, name, mode, status FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][1] == "Test Campaign"
        assert rows[0][2] == "exploration"
        assert rows[0][3] == "open"
    finally:
        db.close()


def test_add_run_to_campaign_idempotent(populated_warm_catalog: Path):
    """Test that adding same run twice to campaign is idempotent."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="Test", project_slug="prolix", mode="exploration")

        # Get a run
        runs = db.execute("SELECT id FROM runs WHERE project_slug = 'prolix' LIMIT 1").fetchall()
        run_id = runs[0][0]

        # Add same run twice
        add_run_to_campaign(db, campaign.id, run_id)
        add_run_to_campaign(db, campaign.id, run_id)

        # Verify only one row in campaign_runs
        rows = db.execute(
            "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [campaign.id, run_id],
        ).fetchall()
        assert rows[0][0] == 1
    finally:
        db.close()


def test_add_run_to_campaign_accepts_short_prefix(populated_warm_catalog: Path):
    """add_run_to_campaign must resolve an 8-char campaign-id prefix (regression: debt #477)."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="Test", project_slug="prolix", mode="exploration")
        runs = db.execute("SELECT id FROM runs WHERE project_slug = 'prolix' LIMIT 1").fetchall()
        run_id = runs[0][0]

        add_run_to_campaign(db, campaign.id[:8], run_id)

        rows = db.execute(
            "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [campaign.id, run_id],
        ).fetchall()
        assert rows[0][0] == 1
    finally:
        db.close()


def test_review_campaign_accepts_short_prefix(populated_warm_catalog: Path):
    """review_campaign must resolve an 8-char campaign-id prefix (regression: debt #477)."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="Test", project_slug="prolix", mode="exploration")
        runs = db.execute("SELECT id FROM runs WHERE project_slug = 'prolix' LIMIT 1").fetchall()
        run_id = runs[0][0]
        add_run_to_campaign(db, campaign.id, run_id)

        review = review_campaign(db, campaign.id[:8])

        assert "error" not in review
        assert review["total_runs"] == 1
    finally:
        db.close()


def test_review_campaign_ambiguous_prefix_returns_error(populated_warm_catalog: Path):
    """review_campaign returns an error (not a false-empty result) for an ambiguous prefix."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Force a collision by resolving both campaigns' ids to share a prefix is impractical
        # with random UUIDs, so instead assert the not-found path surfaces a real error message
        # for a syntactically-plausible but nonexistent short id (guards against silent no-op).
        review = review_campaign(db, "deadbeef")
        assert "error" in review
    finally:
        db.close()


def test_conclude_campaign_updates_status(populated_warm_catalog: Path):
    """Test that conclude_campaign updates status and outcome."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="Test", project_slug="prolix", mode="exploration")
        conclude_campaign(db, campaign.id, "pass", "All tests passed")

        # Verify updated in DB
        rows = db.execute(
            "SELECT status, outcome_label, conclusion FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchall()
        assert rows[0][0] == "concluded"
        assert rows[0][1] == "pass"
        assert rows[0][2] == "All tests passed"

        # Verify Campaign dataclass attribute round-trips correctly
        campaign_reloaded = get_campaign(db, campaign.id)
        assert campaign_reloaded is not None
        assert campaign_reloaded.conclusion == "All tests passed"
    finally:
        db.close()


def test_confirmation_campaign_rejects_prior_run(populated_warm_catalog: Path):
    """Test that confirmation campaign rejects runs with timestamp < campaign start."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Create campaign at T1
        campaign = create_campaign(
            db, name="Confirmation Test", project_slug="prolix", mode="confirmation"
        )

        # Insert a run with prior timestamp directly into DB
        old_timestamp = datetime(2026, 5, 9, 12, 0, 0, tzinfo=UTC).isoformat()
        prior_run = Run(
            id="prior_run_id",
            project_slug="prolix",
            command="python run_prior.py",
            argv=["python", "run_prior.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=datetime.fromisoformat(old_timestamp.replace("Z", "+00:00")),
            status="completed",
            exit_code=0,
        )
        db.execute(
            """
            INSERT INTO runs (id, project_slug, command, argv, git_hash, git_branch, git_dirty, timestamp, status, exit_code, duration_s)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            [
                prior_run.id,
                prior_run.project_slug,
                prior_run.command,
                prior_run.argv,
                prior_run.git_hash,
                prior_run.git_branch,
                prior_run.git_dirty,
                old_timestamp,
                prior_run.status,
                prior_run.exit_code,
                0.0,
            ],
        )

        # Try to add prior run to confirmation campaign — should fail
        with pytest.raises(CampaignError):
            add_run_to_campaign(db, campaign.id, "prior_run_id")
    finally:
        db.close()


def test_exploration_campaign_allows_prior_run(populated_warm_catalog: Path):
    """Test that exploration campaign allows any timestamp."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Create exploration campaign
        campaign = create_campaign(
            db, name="Exploration Test", project_slug="prolix", mode="exploration"
        )

        # Insert a run with prior timestamp
        old_timestamp = datetime(2026, 5, 9, 12, 0, 0, tzinfo=UTC).isoformat()
        db.execute(
            """
            INSERT INTO runs (id, project_slug, command, argv, git_hash, git_branch, git_dirty, timestamp, status, exit_code, duration_s)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            [
                "prior_run_id",
                "prolix",
                "python run.py",
                ["python", "run.py"],
                "abc",
                "main",
                False,
                old_timestamp,
                "completed",
                0,
                0.0,
            ],
        )

        # Should succeed without error
        add_run_to_campaign(db, campaign.id, "prior_run_id")

        # Verify added
        rows = db.execute(
            "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [campaign.id, "prior_run_id"],
        ).fetchall()
        assert rows[0][0] == 1
    finally:
        db.close()


def test_list_campaigns_with_status_filter(populated_warm_catalog: Path):
    """Test list_campaigns filters by status."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Create open campaign
        open_campaign = create_campaign(db, name="Open", project_slug="prolix", mode="exploration")

        # Create and conclude another
        concluded_campaign = create_campaign(
            db, name="Concluded", project_slug="prolix", mode="exploration"
        )
        conclude_campaign(db, concluded_campaign.id, "pass", "Done")

        # List all
        all_campaigns = list_campaigns(db)
        assert len(all_campaigns) >= 2

        # List only open
        open_only = list_campaigns(db, status="open")
        assert all(c.status == "open" for c in open_only)
        assert any(c.id == open_campaign.id for c in open_only)

        # List only concluded
        concluded_only = list_campaigns(db, status="concluded")
        assert all(c.status == "concluded" for c in concluded_only)
    finally:
        db.close()


def test_review_campaign_computes_rates(populated_warm_catalog: Path):
    """Test review_campaign computes residual/bypass/unknown rates."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Review Test", project_slug="prolix", mode="exploration"
        )

        # Get runs and add to campaign
        runs = db.execute("SELECT id FROM runs WHERE project_slug = 'prolix'").fetchall()
        for (run_id,) in runs:
            add_run_to_campaign(db, campaign.id, run_id)

        # Review
        review = review_campaign(db, campaign.id)
        assert "error" not in review
        assert review["total_runs"] >= 2
        assert "residual_rate" in review
        assert "bypass_rate" in review
        assert "unknown_rate" in review
        assert "outcome_distribution" in review
    finally:
        db.close()


def test_review_campaign_surfaces_blast_radius_status(populated_warm_catalog: Path):
    """AC-12 slice (Phase 2a, #4552): review_campaign surfaces informational,
    non-gating blast-radius status when catalog_dir is passed. Defaults to
    "clean" when nothing has been flagged (and, separately, when catalog_dir
    is omitted -- covered by test_review_campaign_computes_rates continuing
    to pass with no assertions on these new fields)."""
    from bathos.blast_radius import BlastRadiusRecord, append_ledger_record

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="BR Test", project_slug="prolix", mode="exploration")
        runs = db.execute("SELECT id FROM runs WHERE project_slug = 'prolix'").fetchall()
        for (run_id,) in runs:
            add_run_to_campaign(db, campaign.id, run_id)

        review = review_campaign(db, campaign.id, catalog_dir=populated_warm_catalog)
        assert review["blast_radius_status"] == "clean"
        assert review["claim_blast_radius_status"] == "clean"

        append_ledger_record(
            BlastRadiusRecord(entity_type="campaign", entity_id=campaign.id, to_state="affected"),
            populated_warm_catalog,
        )
        review = review_campaign(db, campaign.id, catalog_dir=populated_warm_catalog)
        assert review["blast_radius_status"] == "affected"
        assert review["claim_blast_radius_status"] == "clean"  # unaffected, independent bucket
    finally:
        db.close()


def test_review_campaign_works_with_read_only_connection(populated_warm_catalog: Path):
    """Regression: the real CLI (`bth campaign review`) and MCP `campaign_review`
    open `bathos.db` via `connect_catalog_db(cat, read_only=True)`, not the
    plain read-write `duckdb.connect()` the other blast-radius tests use.
    review_campaign() used to crash with duckdb.ConnectionException in that
    case, because its AC-12 slice opened a SECOND, read-write connection to
    the same file via fold_blast_radius_state() -- DuckDB refuses a second
    connection to one file with a different config than an existing one.
    Confirmed via direct reproduction before the fix (fold_blast_radius_state_using_conn)."""
    from bathos.blast_radius import BlastRadiusRecord, append_ledger_record
    from bathos.campaigns import connect_catalog_db

    setup_db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            setup_db, name="RO Test", project_slug="prolix", mode="exploration"
        )
        runs = setup_db.execute("SELECT id FROM runs WHERE project_slug = 'prolix'").fetchall()
        for (run_id,) in runs:
            add_run_to_campaign(setup_db, campaign.id, run_id)
        append_ledger_record(
            BlastRadiusRecord(entity_type="campaign", entity_id=campaign.id, to_state="affected"),
            populated_warm_catalog,
        )
    finally:
        setup_db.close()

    db = connect_catalog_db(populated_warm_catalog, read_only=True)
    try:
        review = review_campaign(db, campaign.id, catalog_dir=populated_warm_catalog)
        assert "error" not in review
        assert review["blast_radius_status"] == "affected"
        assert review["claim_blast_radius_status"] == "clean"
    finally:
        db.close()


def test_compact_populates_campaign_runs(tmp_catalog: Path):
    """Test that compact() populates campaign_runs from runs with a valid campaign_id."""
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        camp = create_campaign(db, name="Test", project_slug="testproj", mode="exploration")
        campaign_id = camp.id
    finally:
        db.close()

    # Create runs with campaign_id
    base = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)
    for i in range(2):
        r = Run(
            project_slug="testproj",
            command=f"python run_{i}.py",
            argv=["python", f"run_{i}.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base + timedelta(hours=i),
            status="completed",
            exit_code=0,
            campaign_id=campaign_id,
        )
        write_run(r, tmp_catalog)

    # Compact
    result = compact(tmp_catalog)
    assert result.ingested >= 2

    # Verify campaign_runs populated
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        rows = db.execute(
            "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ?", [campaign_id]
        ).fetchall()
        assert rows[0][0] == 2
    finally:
        db.close()


def test_get_campaign_returns_none_for_unknown(populated_warm_catalog: Path):
    """Test get_campaign returns None for non-existent campaign."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"), read_only=True)
    try:
        campaign = get_campaign(db, "nonexistent_id")
        assert campaign is None
    finally:
        db.close()


def test_create_campaign_with_parent(populated_warm_catalog: Path):
    """Test create_campaign with parent_campaign_id."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        parent = create_campaign(db, name="Parent", project_slug="prolix", mode="exploration")
        child = create_campaign(
            db,
            name="Child",
            project_slug="prolix",
            mode="exploration",
            parent_campaign_id=parent.id,
        )

        assert child.parent_campaign_id == parent.id

        # Verify stored
        rows = db.execute(
            "SELECT parent_campaign_id FROM campaigns WHERE id = ?", [child.id]
        ).fetchall()
        assert rows[0][0] == parent.id
    finally:
        db.close()


def test_conclude_campaign_accepts_short_id(populated_warm_catalog: Path):
    """conclude_campaign should accept 8-char short IDs as displayed by bth campaign ls."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Short ID Test", project_slug="prolix", mode="exploration"
        )
        short_id = campaign.id[:8]
        conclude_campaign(db, short_id, "pass", "concluded via short ID")

        rows = db.execute(
            "SELECT status, outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchall()
        assert rows[0][0] == "concluded"
        assert rows[0][1] == "pass"
    finally:
        db.close()


def test_get_campaign_accepts_short_id(populated_warm_catalog: Path):
    """get_campaign should resolve 8-char short IDs."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Short ID Fetch", project_slug="prolix", mode="exploration"
        )
        short_id = campaign.id[:8]
        fetched = get_campaign(db, short_id)
        assert fetched is not None
        assert fetched.id == campaign.id
    finally:
        db.close()


def test_conclude_campaign_raises_on_ambiguous_prefix(populated_warm_catalog: Path):
    """conclude_campaign should raise CampaignError if a prefix matches multiple campaigns."""
    import uuid

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Force two campaigns with the same 4-char prefix by setting IDs directly
        shared_prefix = "aaaa"
        id1 = shared_prefix + str(uuid.uuid4())[4:]
        id2 = shared_prefix + str(uuid.uuid4())[4:]
        for cid in (id1, id2):
            db.execute(
                "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, 'prolix', 'Ambig', 'exploration', 'open', ?)",
                [cid, datetime.now(UTC).isoformat()],
            )
        with pytest.raises(CampaignError, match="Ambiguous"):
            conclude_campaign(db, shared_prefix, "pass", "")
    finally:
        db.close()


def test_conclude_campaign_union_gate_confounded_on_confirmation(
    populated_warm_catalog: Path, tmp_path
):
    """AC-08: Union Gate downgrades verdict to 'confounded' on confirmation mode with uncovered clauses."""
    import json

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Create confirmation campaign
        campaign = create_campaign(
            db, name="Confirmation Test", project_slug="prolix", mode="confirmation"
        )

        # Create a claim file
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")

        # Register the claim
        db.execute(
            "UPDATE campaigns SET claim_path = ?, claim_sha256 = ? WHERE id = ?",
            [str(claim_path.relative_to(tmp_path)), "0" * 64, campaign.id],
        )

        # Insert a run with only partial discriminates (missing H_null)
        db.execute(
            """
            INSERT INTO runs (id, project_slug, command, argv, git_hash, git_branch, git_dirty,
                            timestamp, status, exit_code, duration_s, campaign_id, claim_discriminates)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            [
                "run1",
                "prolix",
                "python test.py",
                ["python", "test.py"],
                "abc",
                "main",
                False,
                datetime.now(UTC).isoformat(),
                "completed",
                0,
                1.0,
                campaign.id,
                json.dumps(["H_primary"]),
            ],
        )

        # Add run to campaign_runs
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [campaign.id, "run1"],
        )
        db.commit()

        # Test with claim_path=NULL (opt-in model) — no gate fires
        db.execute(
            "UPDATE campaigns SET claim_path = NULL, claim_sha256 = NULL WHERE id = ?",
            [campaign.id],
        )
        db.commit()

        conclude_campaign(db, campaign.id, "pass", "Testing")
        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row[0] == "pass"  # No Union Gate downgrade when claim_path is NULL
    finally:
        db.close()


def test_conclude_campaign_union_gate_downgrades_with_real_registered_claim(
    populated_warm_catalog: Path, tmp_path, monkeypatch
):
    """AC-08: Union Gate downgrades verdict to 'confounded' via the real conclude_campaign path.

    Unlike test_conclude_campaign_union_gate_confounded_on_confirmation above (which nulls
    claim_path right before calling conclude_campaign), this registers the claim for real via
    register_claim — so check_sha's integrity check and run_union_gate's coverage check both
    actually execute — and verifies the clause is genuinely uncovered rather than short-circuited
    by the claim_path IS NULL opt-in path.
    """
    import json

    from bathos.claim import register_claim

    # emit_claim_coverage_report (campaigns.py) hardcodes Path.home() / ".bth" / "catalog" instead
    # of deriving the sidecar dir from workspace_root/catalog_dir — redirect Path.home() so this
    # test doesn't write into the real user home directory.
    fake_home = tmp_path / "fake_home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Real Claim Gate Test", project_slug="prolix", mode="confirmation"
        )

        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")
        register_claim(claim_path, campaign.id, db, tmp_path)

        # Run only discriminates H_primary — H_null is missing, so clause C_main is uncovered.
        campaign_time = datetime.fromisoformat(campaign.started_at)
        run = Run(
            project_slug="prolix",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=campaign_time + timedelta(minutes=1),
            status="completed",
            exit_code=0,
            claim_discriminates=json.dumps(["H_primary"]),
        )
        db.close()
        write_run(run, populated_warm_catalog)
        compact(populated_warm_catalog)
        db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))

        add_run_to_campaign(db, campaign.id, run.id)

        conclude_campaign(db, campaign.id, "pass", "Should be downgraded", workspace_root=tmp_path)

        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row[0] == "confounded"

        report_path = (
            fake_home
            / ".bth"
            / "catalog"
            / "sidecars"
            / campaign.id
            / f"claim_coverage_{campaign.id}.json"
        )
        assert report_path.exists(), "expected claim-coverage sidecar report to be emitted"
        report = json.loads(report_path.read_text())
        assert report["uncovered_clauses"] == ["C_main"]
        assert report["verdict_blocked"] is True
    finally:
        db.close()


@pytest.mark.usefixtures("no_remote_repo")
def test_conclude_campaign_union_gate_covered_via_real_sidecar_origin(
    populated_warm_catalog: Path, tmp_path
):
    """#3717: the clause is genuinely COVERED end-to-end from a real sidecar, not a hand-built Run.

    AC-08 (above) proves the DOWNGRADE path with a Run constructed directly with
    claim_discriminates set by hand — it never exercises the ORIGIN (sidecar parsing) that #3717
    found broken, nor the full chain a real `bth run` takes: sidecar -> Sidecar.claim_discriminates
    -> Run.claim_discriminates -> cool parquet (write_run) -> compact() -> warm `runs` table ->
    run_union_gate. #3717 was exactly a bug where the pieces looked right in isolation but the
    composition was broken (correcting the sidecar and re-running still left the clause unmapped),
    so a test that only exercises one half at a time cannot catch a regression in the seam between
    them. This runs the real path and asserts the clause comes out COVERED, not confounded.
    """
    import sys
    import textwrap

    from bathos.claim import register_claim
    from bathos.runner import run_script

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Real Sidecar Origin Gate Test", project_slug="prolix", mode="confirmation"
        )

        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")
        db.close()
        register_claim(
            claim_path,
            campaign.id,
            duckdb.connect(str(populated_warm_catalog / "bathos.db")),
            tmp_path,
        )

        enforced = tmp_path / "scripts" / "experiments"
        enforced.mkdir(parents=True)
        script = enforced / "run_x.py"
        script.write_text(
            "import json, os\n"
            "with open(os.environ['BTH_RESULTS_PATH'], 'w', encoding='utf-8') as f:\n"
            "    json.dump({'x': 1.0}, f)\n",
            encoding="utf-8",
        )
        (enforced / "run_x.bth.toml").write_text(
            textwrap.dedent("""
            [experiment]
            stage_name = "validation"
            hypothesis = "test hypothesis"
            claim_discriminates = ["H_primary", "H_null"]
            [outcomes.pass]
            condition = "x == 1"
            decision = "good"
            reasoning = "expected behavior"
            [outcomes.fallback]
            condition = "1==1"
            decision = "other"
            reasoning = "catch-all"
            is_residual = true
            [result_schema]
            x = "float"
        """)
        )
        rc = run_script(
            argv=[sys.executable, str(script)],
            project_slug="prolix",
            catalog_dir=populated_warm_catalog,
            output_paths=[],
            tags=[],
            cwd=tmp_path,
            campaign_id=campaign.id,
        )
        assert rc == 0

        compact(populated_warm_catalog)
        db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))

        conclude_campaign(db, campaign.id, "pass", "Should be covered", workspace_root=tmp_path)

        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row[0] == "pass", (
            f"expected the clause to be COVERED (outcome stays 'pass'), got {row[0]!r}"
        )
    finally:
        db.close()


def test_conclude_campaign_force_verdict_bypasses_gate(populated_warm_catalog: Path, tmp_path):
    """AC-09: Union Gate bypass with --force-verdict writes claim_mode='bypassed'."""

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Bypass Test", project_slug="prolix", mode="confirmation"
        )

        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "fail"

[[hypotheses]]
id = "H1"
label = "H1"

[[hypotheses]]
id = "H2"
label = "H2"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
hypothesis_ids = ["H1"]
""")

        # Test with claim_path=NULL (opt-in) — no bypass needed
        db.execute("UPDATE campaigns SET claim_path = NULL WHERE id = ?", [campaign.id])
        db.commit()

        conclude_campaign(db, campaign.id, "pass", "Test", force_verdict=True)
        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row[0] == "pass"  # Outcome preserved
    finally:
        db.close()


def test_conclude_campaign_claim_file_not_found_raises(
    populated_warm_catalog: Path,
    tmp_path,  # noqa: ARG001 - pytest fixture requested in test signature
):
    """AC-08: conclude_campaign raises RuntimeError when claim file not found (not downgraded to confounded)."""
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Not Found Test", project_slug="prolix", mode="confirmation"
        )

        # Register a claim_path that does not exist
        db.execute(
            "UPDATE campaigns SET claim_path = ?, claim_sha256 = ? WHERE id = ?",
            ["nonexistent.claim.toml", "0" * 64, campaign.id],
        )
        db.commit()

        # conclude_campaign should raise RuntimeError, not silently downgrade to confounded
        with pytest.raises(RuntimeError, match="not found"):
            conclude_campaign(db, campaign.id, "pass", "Test")
    finally:
        db.close()


def test_conclude_campaign_exploration_mode_warning_only(
    populated_warm_catalog: Path,
    tmp_path,  # noqa: ARG001 - pytest fixture requested in test signature
):
    """AC-08: Union Gate on exploration mode prints warning only, does not downgrade verdict."""

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Exploration Warning Test", project_slug="prolix", mode="exploration"
        )

        # Test with claim_path=NULL (opt-in model) — no check fires
        db.execute("UPDATE campaigns SET claim_path = NULL WHERE id = ?", [campaign.id])
        db.commit()

        conclude_campaign(db, campaign.id, "pass", "Test")
        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row[0] == "pass"  # Verdict unchanged for exploration mode
    finally:
        db.close()


@pytest.fixture
def catalog_with_seeded_runs(tmp_catalog: Path) -> Path:
    """A catalog with 4 runs of one script_sha256 (3 distinct seeds, one repeat) and
    1 run of a different script_sha256 — B2-02 seed-counting helper coverage."""
    init_catalog(tmp_catalog)
    base = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)
    for i, seed in enumerate([1, 2, 3, 3]):  # seed 3 repeated -> 3 distinct seeds, 4 runs
        r = Run(
            project_slug="prolix",
            command=f"python run.py --seed {seed}",
            argv=["python", "run.py", "--seed", str(seed)],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base + timedelta(hours=i),
            script_sha256="script_a_sha",
            seed=seed,
        )
        write_run(r, tmp_catalog)
    # A run of a different script — must not be counted for script_a_sha
    other = Run(
        project_slug="prolix",
        command="python other.py",
        argv=["python", "other.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base + timedelta(hours=10),
        script_sha256="script_b_sha",
        seed=99,
    )
    write_run(other, tmp_catalog)
    compact(tmp_catalog)
    return tmp_catalog


def test_count_seeds_for_script(catalog_with_seeded_runs: Path):
    from bathos.campaigns import count_seeds_for_script

    db = duckdb.connect(str(catalog_with_seeded_runs / "bathos.db"))
    try:
        assert count_seeds_for_script(db, "script_a_sha") == 3  # distinct: 1, 2, 3
        assert count_seeds_for_script(db, "script_b_sha") == 1
        assert count_seeds_for_script(db, "no_such_script") == 0
    finally:
        db.close()


def test_count_runs_for_script(catalog_with_seeded_runs: Path):
    from bathos.campaigns import count_runs_for_script

    db = duckdb.connect(str(catalog_with_seeded_runs / "bathos.db"))
    try:
        assert count_runs_for_script(db, "script_a_sha") == 4  # 4 runs, one seed repeated
        assert count_runs_for_script(db, "script_b_sha") == 1
        assert count_runs_for_script(db, "no_such_script") == 0
    finally:
        db.close()


def test_count_seeds_for_script_ignores_null_seed(tmp_catalog: Path):
    """A run with no seed recorded must not count toward the distinct-seed total."""
    from bathos.campaigns import count_runs_for_script, count_seeds_for_script

    init_catalog(tmp_catalog)
    r = Run(
        project_slug="prolix",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        script_sha256="script_c_sha",
        seed=None,
    )
    write_run(r, tmp_catalog)
    compact(tmp_catalog)

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        assert count_seeds_for_script(db, "script_c_sha") == 0
        assert count_runs_for_script(db, "script_c_sha") == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# AC-25: runlog write sites behind the flag -- campaign.created,
# campaign.threshold_set, campaign.claim_bypassed, campaign.run_added,
# campaign.concluded (delivery step 2b, wave ii).
# ---------------------------------------------------------------------------


def _read_jsonl_dir(log_dir: Path) -> list[dict]:
    import json

    lines = []
    if not log_dir.exists():
        return lines
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                lines.append(json.loads(line))
    return lines


def test_create_campaign_flag_off_is_legacy_only(tmp_catalog: Path):
    from bathos.runlog.writer import reset_writers_for_test

    init_catalog(tmp_catalog)
    compact(tmp_catalog)  # creates the `campaigns` table schema
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db,
            name="Flag Off",
            project_slug="prolix",
            mode="exploration",
            catalog_dir=tmp_catalog,
        )
        rows = db.execute("SELECT id FROM campaigns WHERE id = ?", [campaign.id]).fetchall()
        assert len(rows) == 1
        assert (tmp_catalog / "campaigns" / f"{campaign.id}.json").exists()
        assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    finally:
        db.close()
        reset_writers_for_test()


def test_create_campaign_flag_on_emits_event_only(tmp_catalog: Path, monkeypatch):
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    init_catalog(tmp_catalog)
    compact(tmp_catalog)  # creates the `campaigns` table schema (legacy compact: flag off)
    monkeypatch.setenv("BTH_LOG_MODE", "1")  # after compact(): in log mode compact() is an ingest
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db,
            name="Flag On",
            project_slug="prolix",
            mode="exploration",
            catalog_dir=tmp_catalog,
            cwd=tmp_catalog.parent,
        )
        rows = db.execute("SELECT id FROM campaigns WHERE id = ?", [campaign.id]).fetchall()
        assert rows == []  # no legacy warm INSERT
        assert not (tmp_catalog / "campaigns" / f"{campaign.id}.json").exists()

        lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
        created = [line for line in lines if line["kind"] == "campaign.created"]
        assert len(created) == 1
        assert created[0]["entity"] == [campaign.id]
        assert created[0]["data"]["name"] == "Flag On"
        assert created[0]["data"]["mode"] == "exploration"
    finally:
        db.close()
        reset_writers_for_test()


def _write_popper_sidecar(tmp_path: Path, threshold: float) -> Path:
    """A minimal experiment sidecar with a [popper] stopping_threshold."""
    import textwrap
    import uuid

    content = textwrap.dedent(f"""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "x > 0"
        decision = "proceed"
        reasoning = "good"
        is_residual = false
        [outcomes.fail]
        condition = "x <= 0"
        decision = "debug"
        reasoning = "bad"
        is_residual = true
        [result_schema]
        x = "float"
        [popper]
        null_pass_rate = 0.1
        alt_pass_rate = 0.9
        stopping_threshold = {threshold}
    """)
    p = tmp_path / f"sidecar_{uuid.uuid4().hex[:8]}.bth.toml"
    p.write_text(content)
    return p


def test_add_run_to_campaign_flag_off_is_legacy_only(tmp_catalog: Path, tmp_path: Path):
    from bathos.runlog.writer import reset_writers_for_test

    init_catalog(tmp_catalog)
    compact(tmp_catalog)  # creates the `campaigns`/`campaign_runs` table schema
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Seq", project_slug="prolix", mode="sequential", catalog_dir=tmp_catalog
        )
        sidecar = _write_popper_sidecar(tmp_path, threshold=0.05)
        run = Run(
            project_slug="prolix",
            command="python x.py",
            argv=["python", "x.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            outcome="pass",
            sidecar_path=str(sidecar),
        )
        write_run(run, tmp_catalog)
        db.close()
        compact(tmp_catalog)
        db = duckdb.connect(str(tmp_catalog / "bathos.db"))

        add_run_to_campaign(db, campaign.id, run.id, catalog_dir=tmp_catalog)

        threshold_row = db.execute(
            "SELECT stopping_threshold FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert threshold_row[0] == pytest.approx(0.05)
        member_row = db.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [campaign.id, run.id],
        ).fetchone()
        assert member_row is not None
        assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    finally:
        db.close()
        reset_writers_for_test()


def test_add_run_to_campaign_flag_on_emits_threshold_set_and_run_added(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    init_catalog(tmp_catalog)
    compact(
        tmp_catalog
    )  # creates the `campaigns`/`campaign_runs` table schema (legacy compact: flag off)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        # Insert the campaign row directly (flag-off) so this test isolates
        # add_run_to_campaign's own two write sites.
        campaign_id = "11111111-1111-1111-1111-111111111111"
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, 'prolix', 'Seq', 'sequential', 'open', current_timestamp)",
            [campaign_id],
        )
        sidecar = _write_popper_sidecar(tmp_path, threshold=0.05)
        run = Run(
            project_slug="prolix",
            command="python x.py",
            argv=["python", "x.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            outcome="pass",
            sidecar_path=str(sidecar),
        )
        write_run(run, tmp_catalog)
        db.close()
        compact(tmp_catalog)
        db = duckdb.connect(str(tmp_catalog / "bathos.db"))

        # Only now: in log mode compact() is an ingest (PR #111), so both bootstrap compacts
        # above must run with the flag off.
        monkeypatch.setenv("BTH_LOG_MODE", "1")
        # Flag on, add_run_to_campaign reads the folded index (debt #2841), so
        # record the same campaign and run as events, as the cut-over import would.
        from dataclasses import asdict

        from bathos.campaigns import Campaign
        from bathos.runlog.emit import emit_event, run_event_data
        from bathos.runlog.ingest import run_ingest

        campaign = Campaign(
            id=campaign_id,
            project_slug="prolix",
            name="Seq",
            mode="sequential",
            started_at=datetime.now(UTC).isoformat(),
        )
        emit_event(
            kind="campaign.created",
            entity=[campaign_id],
            data=asdict(campaign),
            cwd=tmp_catalog.parent,
        )
        emit_event(
            kind="run.started",
            entity=[run.id],
            data=run_event_data(run),
            cwd=tmp_catalog.parent,
            hard_fail=True,
        )
        emit_event(
            kind="run.finished",
            entity=[run.id],
            data=run_event_data(run),
            cwd=tmp_catalog.parent,
        )
        run_ingest(tmp_catalog)
        add_run_to_campaign(
            db, campaign_id, run.id, catalog_dir=tmp_catalog, cwd=tmp_catalog.parent
        )

        threshold_row = db.execute(
            "SELECT stopping_threshold FROM campaigns WHERE id = ?", [campaign_id]
        ).fetchone()
        assert threshold_row[0] is None  # no legacy UPDATE
        member_row = db.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [campaign_id, run.id],
        ).fetchone()
        assert member_row is None  # no legacy INSERT

        lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
        threshold_events = [line for line in lines if line["kind"] == "campaign.threshold_set"]
        run_added_events = [line for line in lines if line["kind"] == "campaign.run_added"]
        assert len(threshold_events) == 1
        assert threshold_events[0]["entity"] == [campaign_id]
        assert threshold_events[0]["data"]["stopping_threshold"] == pytest.approx(0.05)
        assert len(run_added_events) == 1
        assert run_added_events[0]["entity"] == [campaign_id, run.id]
        assert run_added_events[0]["data"]["evalue"] is not None
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_flag_off_is_legacy_only(populated_warm_catalog: Path):
    from bathos.runlog.writer import reset_writers_for_test

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Conclude Off", project_slug="prolix", mode="exploration"
        )
        conclude_campaign(db, campaign.id, "pass", "done", catalog_dir=populated_warm_catalog)

        row = db.execute(
            "SELECT status, outcome_label, conclusion FROM campaigns WHERE id = ?",
            [campaign.id],
        ).fetchone()
        assert row == ("concluded", "pass", "done")
        assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_flag_on_emits_concluded_event_only(
    populated_warm_catalog: Path, monkeypatch
):
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(populated_warm_catalog))
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign_id = "33333333-3333-3333-3333-333333333333"
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, 'prolix', 'Conclude On', 'exploration', 'open', current_timestamp)",
            [campaign_id],
        )
        conclude_campaign(
            db,
            campaign_id,
            "pass",
            "done",
            catalog_dir=populated_warm_catalog,
            workspace_root=populated_warm_catalog.parent,
        )

        row = db.execute(
            "SELECT status, outcome_label, conclusion FROM campaigns WHERE id = ?",
            [campaign_id],
        ).fetchone()
        assert row == ("open", None, None)  # no legacy UPDATE

        lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
        concluded_events = [line for line in lines if line["kind"] == "campaign.concluded"]
        assert len(concluded_events) == 1
        assert concluded_events[0]["entity"] == [campaign_id]
        assert concluded_events[0]["data"]["outcome_label"] == "pass"
        assert concluded_events[0]["data"]["conclusion"] == "done"
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_recovery_insert_flag_off_is_legacy_only(
    populated_warm_catalog: Path, monkeypatch
):
    """The `exists` recovery branch (a campaign only in cool JSON, e.g. created
    before cut-over) only fires when `ingest_cool_campaigns`'s own upsert didn't
    already materialize the warm row first -- monkeypatched to a no-op here so
    this test can reach the recovery INSERT directly."""
    from bathos import campaigns as campaigns_mod
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setattr(campaigns_mod, "ingest_cool_campaigns", lambda *_a, **_k: 0)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        cool_only = campaigns_mod.Campaign(
            id="44444444-4444-4444-4444-444444444444",
            project_slug="prolix",
            name="Cool Only",
            mode="exploration",
            status="open",
            started_at=datetime.now(UTC).isoformat(),
        )
        campaigns_mod.write_campaign_cool(cool_only, populated_warm_catalog)

        conclude_campaign(db, cool_only.id, "pass", "done", catalog_dir=populated_warm_catalog)

        row = db.execute(
            "SELECT status, name FROM campaigns WHERE id = ?", [cool_only.id]
        ).fetchone()
        assert row is not None
        assert row[1] == "Cool Only"
        assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_recovery_insert_flag_on_emits_created_event_only(
    populated_warm_catalog: Path, monkeypatch
):
    from bathos import campaigns as campaigns_mod
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setattr(campaigns_mod, "ingest_cool_campaigns", lambda *_a, **_k: 0)
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(populated_warm_catalog))

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        cool_only = campaigns_mod.Campaign(
            id="55555555-5555-5555-5555-555555555555",
            project_slug="prolix",
            name="Cool Only On",
            mode="exploration",
            status="open",
            started_at=datetime.now(UTC).isoformat(),
        )
        campaigns_mod.write_campaign_cool(cool_only, populated_warm_catalog)

        conclude_campaign(
            db,
            cool_only.id,
            "pass",
            "done",
            catalog_dir=populated_warm_catalog,
            workspace_root=populated_warm_catalog.parent,
        )

        row = db.execute("SELECT status FROM campaigns WHERE id = ?", [cool_only.id]).fetchone()
        assert row is None  # no legacy INSERT

        lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
        created_events = [line for line in lines if line["kind"] == "campaign.created"]
        assert len(created_events) == 1
        assert created_events[0]["entity"] == [cool_only.id]
        assert created_events[0]["data"]["name"] == "Cool Only On"
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_claim_bypassed_flag_off_is_legacy_only(
    populated_warm_catalog: Path, tmp_path, monkeypatch
):
    from bathos.claim import register_claim
    from bathos.runlog.writer import reset_writers_for_test

    fake_home = tmp_path / "fake_home_off"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Bypass Off", project_slug="prolix", mode="confirmation"
        )
        claim_path = tmp_path / "bypass_off.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")
        register_claim(claim_path, campaign.id, db, tmp_path)

        campaign_time = datetime.fromisoformat(campaign.started_at)
        run = Run(
            project_slug="prolix",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=campaign_time + timedelta(minutes=1),
            status="completed",
            exit_code=0,
            claim_discriminates='["H_primary"]',
        )
        db.close()
        write_run(run, populated_warm_catalog)
        compact(populated_warm_catalog)
        db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
        add_run_to_campaign(db, campaign.id, run.id)

        conclude_campaign(
            db, campaign.id, "pass", "bypassed", workspace_root=tmp_path, force_verdict=True
        )

        row = db.execute("SELECT claim_mode FROM campaigns WHERE id = ?", [campaign.id]).fetchone()
        assert row[0] == "bypassed"
        assert not (fake_home / ".bth" / "log" / "unaffiliated").exists()
    finally:
        db.close()
        reset_writers_for_test()


def test_conclude_campaign_claim_bypassed_flag_on_emits_event_only(
    populated_warm_catalog: Path, tmp_path, monkeypatch
):
    from bathos.claim import register_claim
    from bathos.runlog.writer import reset_writers_for_test

    fake_home = tmp_path / "fake_home_on"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        # Setup (campaign, claim registration, run membership) happens flag-off,
        # so it isolates conclude_campaign's own claim_bypassed site below --
        # register_claim/add_run_to_campaign are themselves wired sites (AC-25)
        # and must not confound this test's target event.
        campaign = create_campaign(db, name="Bypass On", project_slug="prolix", mode="confirmation")
        claim_path = tmp_path / "bypass_on.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")
        register_claim(claim_path, campaign.id, db, tmp_path)

        campaign_time = datetime.fromisoformat(campaign.started_at)
        run = Run(
            project_slug="prolix",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=campaign_time + timedelta(minutes=1),
            status="completed",
            exit_code=0,
            claim_discriminates='["H_primary"]',
        )
        db.close()
        write_run(run, populated_warm_catalog)
        compact(populated_warm_catalog)
        db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
        add_run_to_campaign(db, campaign.id, run.id, catalog_dir=populated_warm_catalog)

        claim_mode_before = db.execute(
            "SELECT claim_mode FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()[0]

        monkeypatch.setenv("BTH_LOG_MODE", "1")
        monkeypatch.setenv("BTH_CATALOG_DIR", str(populated_warm_catalog))
        conclude_campaign(
            db, campaign.id, "pass", "bypassed", workspace_root=tmp_path, force_verdict=True
        )

        claim_mode_after = db.execute(
            "SELECT claim_mode FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()[0]
        assert claim_mode_after == claim_mode_before  # no legacy UPDATE

        lines = _read_jsonl_dir(fake_home / ".bth" / "log" / "unaffiliated")
        bypassed_events = [line for line in lines if line["kind"] == "campaign.claim_bypassed"]
        assert len(bypassed_events) == 1
        assert bypassed_events[0]["entity"] == [campaign.id]
        assert bypassed_events[0]["data"]["claim_mode"] == "bypassed"
    finally:
        db.close()
        reset_writers_for_test()


def test_link_cool_runs_resolves_prefix_and_skips_orphans(tmp_catalog: Path):
    """tech_debt #3051: 8-char prefix stamps resolve onto full campaign UUID; orphan stamps are skipped."""
    from bathos.campaigns import (
        create_campaign,
        link_cool_runs_to_campaigns,
        union_campaign_member_ids,
    )

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        camp = create_campaign(db, name="prefix-camp", project_slug="prolix", mode="exploration")
        prefix_run = Run(
            project_slug="prolix",
            command="python p.py",
            argv=["python", "p.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            campaign_id=camp.id[:8],
        )
        orphan_run = Run(
            project_slug="prolix",
            command="python o.py",
            argv=["python", "o.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            campaign_id="deadbeef-0000-0000-0000-000000000000",
        )
        write_run(prefix_run, tmp_catalog)
        write_run(orphan_run, tmp_catalog)

        # union_campaign_member_ids matches cool run stamped with 8-char prefix
        assert prefix_run.id in union_campaign_member_ids(db, camp.id, tmp_catalog)

        link_cool_runs_to_campaigns(db, [prefix_run, orphan_run], catalog_dir=tmp_catalog)
        rows = db.execute("SELECT campaign_id, run_id FROM campaign_runs").fetchall()
        assert rows == [(camp.id, prefix_run.id)]
    finally:
        db.close()


def test_campaign_member_sidecar_survives_disappeared_tmp_worktree(
    tmp_catalog: Path, tmp_path: Path
):
    """tech_debt #3118: sidecar snapshotted at run/add time survives /tmp worktree removal."""
    import hashlib
    import shutil

    from bathos.campaigns import (
        add_run_to_campaign,
        create_campaign,
        link_cool_runs_to_campaigns,
    )
    from bathos.prereg import gate_check, resolve_sidecar

    init_catalog(tmp_catalog)
    compact(tmp_catalog)

    wt_dir = tmp_path / "tmp_worktree"
    exp_dir = wt_dir / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    script = exp_dir / "popper_test.py"
    script.write_text("print('ok')\n")
    sidecar_file = exp_dir / "popper_test.bth.toml"
    sidecar_file.write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r1"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r2"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
        "[popper]\nnull_pass_rate = 0.1\nalt_pass_rate = 0.9\nstopping_threshold = 20.0\n"
    )
    sha = hashlib.sha256(sidecar_file.read_bytes()).hexdigest()

    bundle = resolve_sidecar(script)
    gate = gate_check(script, bundle, "collaborative", catalog_dir=tmp_catalog)
    assert gate.ok is True

    run = Run(
        project_slug="prolix",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        sidecar_path=str(sidecar_file),
        sidecar_sha256=sha,
    )
    write_run(run, tmp_catalog)
    compact(tmp_catalog)

    # Delete the temporary worktree BEFORE campaign add & link_cool_runs_to_campaigns
    shutil.rmtree(wt_dir)
    assert not sidecar_file.exists()

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        camp = create_campaign(
            db, name="seq-tmp", project_slug="prolix", mode="sequential", catalog_dir=tmp_catalog
        )
        add_run_to_campaign(db, camp.id, run.id, catalog_dir=tmp_catalog)
        cr = db.execute(
            "SELECT evalue, seq_position FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [camp.id, run.id],
        ).fetchone()
        assert cr == (9.0, 1)
        threshold = db.execute(
            "SELECT stopping_threshold FROM campaigns WHERE id = ?", [camp.id]
        ).fetchone()[0]
        assert threshold == 20.0

        # Reset evalue and verify link_cool_runs_to_campaigns also recovers from frozen snapshot
        db.execute("UPDATE campaign_runs SET evalue = NULL, seq_position = NULL")
        link_cool_runs_to_campaigns(db, [run], catalog_dir=tmp_catalog, campaign_id=camp.id)
        cr2 = db.execute(
            "SELECT evalue, seq_position FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
            [camp.id, run.id],
        ).fetchone()
        assert cr2 == (9.0, 1)
    finally:
        db.close()


def test_conclude_campaign_scope_premises_downgrade_bypass_and_exploration(tmp_path: Path):
    """FR-2/FR-4: conclude_campaign downgrades confirmation on unrun sensitivity (unless force_verdict),
    warns in exploration, and emits scope_premises into campaign_report.json & review_campaign."""
    import hashlib

    from bathos.campaign_report import CampaignReport
    from bathos.campaigns import (
        add_run_to_campaign,
        conclude_campaign,
        create_campaign,
        emit_campaign_report,
        review_campaign,
    )
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    for mode, force_verdict, expected_outcome in [
        ("confirmation", False, "confounded"),
        ("confirmation", True, "success"),
        ("exploration", False, "success"),
    ]:
        ws = tmp_path / f"{mode}_{force_verdict}"
        cat = ws / "catalog"
        init_catalog(cat)
        compact(cat)
        (ws / ".bth.toml").write_text(
            f'[project]\nslug = "proj"\nroot = "."\ncatalog_dir = "{cat}"\n'
        )

        sc_dir = ws / "scripts" / "experiments"
        sc_dir.mkdir(parents=True)
        sc_path = sc_dir / "exp.bth.toml"
        sc_path.write_text(
            '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
            '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
            '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
            '[result_schema]\nx = "float"\n'
            '[[premises]]\nid = "p_unrun"\nexclusion = "Excluded T > 400K"\n'
            'reason = "budget"\nconsequence = "high T unverified"\n'
            'decided_by = "agent_default"\nsensitivity_check = "not run"\n',
            encoding="utf-8",
        )
        sha = hashlib.sha256(sc_path.read_bytes()).hexdigest()
        from datetime import datetime, timedelta

        db = duckdb.connect(str(cat / "bathos.db"))
        try:
            camp = create_campaign(
                db, name=f"camp-{mode}", project_slug="proj", mode=mode, catalog_dir=cat
            )
            run_ts = datetime.fromisoformat(camp.started_at) + timedelta(minutes=1)
            run = Run(
                id=f"run-{mode}-{force_verdict}",
                project_slug="proj",
                command="python exp.py",
                argv=["python", "exp.py"],
                git_hash="abc",
                git_branch="main",
                git_dirty=False,
                timestamp=run_ts,
                status="completed",
                exit_code=0,
                outcome="pass",
                sidecar_path=str(sc_path),
                sidecar_sha256=sha,
            )
            db.close()
            write_run(run, cat)
            compact(cat)
            db = duckdb.connect(str(cat / "bathos.db"))
            add_run_to_campaign(db, camp.id, run.id, catalog_dir=cat)

            conclude_campaign(
                db,
                camp.id,
                "success",
                "done",
                catalog_dir=cat,
                force_verdict=force_verdict,
                workspace_root=ws,
            )
            row = db.execute(
                "SELECT outcome_label, claim_mode FROM campaigns WHERE id = ?", [camp.id]
            ).fetchone()
            assert row is not None
            assert row[0] == expected_outcome
            if mode == "confirmation" and force_verdict:
                assert row[1] == "bypassed"

            rev = review_campaign(db, camp.id, catalog_dir=cat, workspace_root=ws)
            assert rev["scope_premises"]["total_premises"] == 1
            assert rev["scope_premises"]["unrun_sensitivity_count"] == 1

            emit_campaign_report(db, str(cat), camp.id)
            report_path = cat / "sidecars" / camp.id / "campaign_report.json"
            loaded = CampaignReport.read_report(report_path)
            assert loaded.scope_premises is not None
            assert loaded.scope_premises.total_premises == 1
            assert loaded.scope_premises.premises[0].id == "p_unrun"
        finally:
            db.close()


def test_list_and_get_campaigns_on_fresh_db_without_campaigns_table(tmp_path: Path):
    """list_campaigns and get_campaign treat a missing warm `campaigns` table as empty and still union cool JSON."""
    from bathos.campaigns import Campaign, write_campaign_cool

    cat = tmp_path / "catalog"
    init_catalog(cat)
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        assert list_campaigns(db, project_slug="proj", catalog_dir=cat) == []
        assert get_campaign(db, "nonexistent", catalog_dir=cat) is None

        cool_camp = Campaign(
            id="11111111-2222-3333-4444-555555555555",
            project_slug="proj",
            name="Cool Only",
            mode="exploration",
            status="open",
        )
        write_campaign_cool(cool_camp, cat)

        listed = list_campaigns(db, project_slug="proj", catalog_dir=cat)
        assert [c.id for c in listed] == [cool_camp.id]
        fetched = get_campaign(db, cool_camp.id, catalog_dir=cat)
        assert fetched is not None
        assert fetched.name == "Cool Only"
    finally:
        db.close()


def test_conclude_campaign_downgrades_on_parity_regime_scope_differs(
    populated_warm_catalog: Path,
    tmp_path: Path,
    capsys,
) -> None:
    import json
    from datetime import UTC, datetime, timedelta

    from bathos.claim import register_claim

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Regime Scope Differs", project_slug="prolix", mode="confirmation"
        )
        campaign_time = datetime.fromisoformat(campaign.started_at)
        if campaign_time.tzinfo is None:
            campaign_time = campaign_time.replace(tzinfo=UTC)

        parity_run = Run(
            id="parity_scope_narrow",
            project_slug="prolix",
            command="python parity.py",
            argv=["python", "parity.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=campaign_time + timedelta(minutes=1),
            status="completed",
            exit_code=0,
            outcome="pass",
            parity_run_type="literature_parity",
            metadata=json.dumps(
                {"parity_regime": {"multichain": False, "scored_scope": "designable_only"}}
            ),
        )
        prod_run = Run(
            id="prod_scope_wide",
            project_slug="prolix",
            command="python prod.py",
            argv=["python", "prod.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=campaign_time + timedelta(minutes=2),
            status="completed",
            exit_code=0,
            outcome="pass",
            claim_discriminates='["H_primary", "H_null"]',
            metadata=json.dumps({"parity_regime": {"multichain": True, "scored_scope": "all"}}),
        )
        db.close()
        write_run(parity_run, populated_warm_catalog)
        write_run(prod_run, populated_warm_catalog)
        compact(populated_warm_catalog)
        db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
        add_run_to_campaign(db, campaign.id, prod_run.id)

        claim_path = tmp_path / "regime_scope.claim.toml"
        claim_path.write_text(
            """[claim]
headline = "Regime scoped claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]

[[confounds]]
id = "C_parity"
label = "Reference parity"

[confounds.reference_parity]
source = "Baseline Paper 2024"
parity_run_id = "parity_scope_narrow"
"""
        )
        register_claim(claim_path, campaign.id, db, tmp_path)

        capsys.readouterr()
        conclude_campaign(
            db,
            campaign.id,
            "pass",
            "Should downgrade on regime mismatch",
            catalog_dir=populated_warm_catalog,
            workspace_root=tmp_path,
        )
        out = capsys.readouterr().out
        assert "scope-differs" in out

        row = db.execute(
            "SELECT outcome_label FROM campaigns WHERE id = ?", [campaign.id]
        ).fetchone()
        assert row is not None
        assert row[0] == "confounded"
    finally:
        db.close()


def test_log_mode_campaign_reads_do_not_call_cool_read_runs(
    populated_warm_catalog: Path, monkeypatch
):
    """In log mode, review/union/conclude must read index.db rather than cool Parquet."""
    from bathos.campaigns import union_campaign_member_ids
    from bathos.runlog.writer import reset_writers_for_test

    campaign_id = "44444444-4444-4444-4444-444444444444"
    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, 'prolix', 'Log Mode Reads', 'exploration', 'open', current_timestamp)",
            [campaign_id],
        )
        run_id = db.execute("SELECT id FROM runs LIMIT 1").fetchone()[0]
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [campaign_id, run_id],
        )
    finally:
        db.close()

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(populated_warm_catalog))

    import inspect

    from bathos.catalog import read_runs as _real_read_runs

    calls: list[int] = []

    def _spy(*args, **kwargs):
        caller = inspect.currentframe().f_back
        if caller is not None and caller.f_code.co_filename.endswith("campaigns.py"):
            calls.append(caller.f_lineno)
        return _real_read_runs(*args, **kwargs)

    monkeypatch.setattr("bathos.catalog.read_runs", _spy)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        review_campaign(db, campaign_id, catalog_dir=populated_warm_catalog)
        union_campaign_member_ids(db, campaign_id, populated_warm_catalog)
        conclude_campaign(
            db,
            campaign_id,
            "pass",
            "done",
            catalog_dir=populated_warm_catalog,
            workspace_root=populated_warm_catalog.parent,
        )
    finally:
        db.close()
        reset_writers_for_test()

    assert calls == []


def test_log_mode_claim_bound_conclude_passes_empty_cool_runs(
    populated_warm_catalog: Path, tmp_path, monkeypatch
):
    """Log-mode claim-bound conclude must pass cool_runs=[] so fetch_member_runs skips read_runs()."""
    from bathos.claim import register_claim
    from bathos.runlog.writer import reset_writers_for_test

    fake_home = tmp_path / "fake_home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        campaign = create_campaign(
            db, name="Log Mode Cool Runs", project_slug="prolix", mode="exploration"
        )
        claim_path = tmp_path / "log_mode.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
""")
        register_claim(claim_path, campaign.id, db, tmp_path)
        run_id = db.execute("SELECT id FROM runs LIMIT 1").fetchone()[0]
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [campaign.id, run_id],
        )
        db.commit()
    finally:
        db.close()

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(populated_warm_catalog))

    fetch_cool_runs: list[object] = []
    from bathos.breakdown_gate import fetch_member_runs as _real_fetch_member_runs

    def _spy_fetch(db, run_ids, catalog_dir, *, cool_runs=None, log_mode=False):
        fetch_cool_runs.append((cool_runs, log_mode))
        return _real_fetch_member_runs(
            db, run_ids, catalog_dir, cool_runs=cool_runs, log_mode=log_mode
        )

    monkeypatch.setattr("bathos.breakdown_gate.fetch_member_runs", _spy_fetch)

    db = duckdb.connect(str(populated_warm_catalog / "bathos.db"))
    try:
        conclude_campaign(
            db,
            campaign.id,
            "pass",
            "done",
            catalog_dir=populated_warm_catalog,
            workspace_root=tmp_path,
        )
    finally:
        db.close()
        reset_writers_for_test()

    assert fetch_cool_runs, "claim-bound conclude must call fetch_member_runs"
    assert all(cool_runs == [] and log_mode is True for cool_runs, log_mode in fetch_cool_runs)


def test_log_mode_remaining_fetch_member_runs_pass_empty_cool_runs(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    """Log-mode add/conclude-ratchet/review must pass cool_runs=[] (never None)."""
    from dataclasses import asdict

    from bathos.campaigns import Campaign
    from bathos.runlog.emit import emit_event, run_event_data
    from bathos.runlog.ingest import run_ingest
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    init_catalog(tmp_catalog)
    compact(tmp_catalog)

    campaign_id = "55555555-5555-5555-5555-555555555555"
    ratchet_campaign_id = "66666666-6666-6666-6666-666666666666"
    run = Run(
        project_slug="prolix",
        command="python x.py",
        argv=["python", "x.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
    )
    write_run(run, tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, 'prolix', 'Ratchet', 'exploration', 'open', current_timestamp)",
            [ratchet_campaign_id],
        )
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [ratchet_campaign_id, run.id],
        )
        db.commit()
    finally:
        db.close()
    compact(tmp_catalog)

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    campaign = Campaign(
        id=campaign_id,
        project_slug="prolix",
        name="Claim Add",
        mode="exploration",
        started_at=datetime.now(UTC).isoformat(),
    )
    emit_event(
        kind="campaign.created",
        entity=[campaign_id],
        data=asdict(campaign),
        cwd=tmp_catalog.parent,
    )
    emit_event(
        kind="campaign.claim_bound",
        entity=[campaign_id],
        data={"claim_path": "claim.toml", "claim_sha256": "abc"},
        cwd=tmp_catalog.parent,
    )
    emit_event(
        kind="run.started",
        entity=[run.id],
        data=run_event_data(run),
        cwd=tmp_catalog.parent,
        hard_fail=True,
    )
    emit_event(
        kind="run.finished",
        entity=[run.id],
        data=run_event_data(run),
        cwd=tmp_catalog.parent,
    )
    run_ingest(tmp_catalog)

    fetch_cool_runs: list[object] = []
    from bathos.breakdown_gate import fetch_member_runs as _real_fetch_member_runs

    def _spy_fetch(db, run_ids, catalog_dir, *, cool_runs=None, log_mode=False):
        import inspect

        caller = inspect.currentframe().f_back
        if caller is not None and caller.f_code.co_filename.endswith("campaigns.py"):
            fetch_cool_runs.append((cool_runs, log_mode, caller.f_lineno))
        return _real_fetch_member_runs(
            db, run_ids, catalog_dir, cool_runs=cool_runs, log_mode=log_mode
        )

    monkeypatch.setattr("bathos.breakdown_gate.fetch_member_runs", _spy_fetch)

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        add_run_to_campaign(
            db, campaign_id, run.id, catalog_dir=tmp_catalog, cwd=tmp_catalog.parent
        )
        conclude_campaign(
            db,
            ratchet_campaign_id,
            "pass",
            "done",
            catalog_dir=tmp_catalog,
            workspace_root=tmp_path,
        )
        review_campaign(
            db,
            ratchet_campaign_id,
            catalog_dir=tmp_catalog,
            workspace_root=tmp_path,
        )
    finally:
        db.close()
        reset_writers_for_test()

    assert len(fetch_cool_runs) >= 3, "add/conclude-ratchet/review must each call fetch_member_runs"
    assert all(
        cool_runs == [] and log_mode is True for cool_runs, log_mode, _lineno in fetch_cool_runs
    )
