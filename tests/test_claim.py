"""Tests for claim.py — claim validation, registration, and Union Gate logic."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from bathos.claim import (
    check_sha,
    parse_claim,
    register_claim,
    run_union_gate,
    validate_claim,
)
from bathos.linter import check_single_cell_gate


@pytest.fixture
def temp_claim_file(tmp_path):
    """Create a minimal valid claim.bth.toml file."""
    claim_path = tmp_path / "test.claim.toml"
    content = """[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"
kill_condition_satisfiable_by_null = false
regime = "param=1.0..2.0"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"
predicted_signature = "metric=100"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"
predicted_signature = "metric=50"

[[assumptions]]
id = "A1"
label = "Test assumption"

[[confounds]]
id = "C1"
label = "Test confound"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "discriminates"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
"""
    claim_path.write_text(content)
    return claim_path


@pytest.fixture
def invalid_claim_file(tmp_path):
    """Create an invalid claim.bth.toml file (missing kill_condition)."""
    claim_path = tmp_path / "invalid.claim.toml"
    content = """[claim]
headline = "Invalid claim"

[[hypotheses]]
id = "H1"
label = "Only one hypothesis"
"""
    claim_path.write_text(content)
    return claim_path


@pytest.fixture
def temp_db(tmp_path):
    """Create a temporary DuckDB database with campaigns table."""
    db_path = tmp_path / "test.db"
    db = duckdb.connect(str(db_path))

    # Create campaigns table
    db.execute("""
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY,
            project_slug TEXT NOT NULL,
            name TEXT NOT NULL,
            mode TEXT NOT NULL,
            question TEXT,
            hypothesis TEXT,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            concluded_at TEXT,
            conclusion TEXT,
            outcome_label TEXT,
            parent_campaign_id TEXT,
            stopping_threshold REAL,
            claim_path TEXT,
            claim_sha256 TEXT,
            claim_mode TEXT,
            negative_check TEXT
        )
    """)

    # Create runs table for union gate and baseline parity tests.
    # Include outcome and parity_run_type (v9 schema) so the graded-path query
    # in validate_claim (claim.py AC-13 block) works correctly.
    db.execute("""
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            campaign_id TEXT,
            claim_discriminates TEXT,
            status TEXT,
            outcome TEXT,
            epistemic_class TEXT,
            parity_run_type TEXT,
            metadata TEXT,
            differential_status TEXT,
            dependency_lock_sha256 TEXT
        )
    """)

    # Create campaign_runs table for union gate tests
    db.execute("""
        CREATE TABLE campaign_runs (
            campaign_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            evalue REAL,
            seq_position INTEGER,
            PRIMARY KEY (campaign_id, run_id)
        )
    """)

    db.commit()
    yield db
    db.close()


class TestParseAndValidate:
    """Tests for parse_claim and validate_claim."""

    def test_parse_claim_valid(self, temp_claim_file):
        """Parse a valid claim file."""
        claim = parse_claim(temp_claim_file)
        assert claim.headline == "Test claim"
        assert claim.kill_condition == "Outcome != expected"
        assert claim.regime == "param=1.0..2.0"
        assert len(claim.hypotheses) == 2
        assert claim.hypotheses[0]["id"] == "H_primary"

    def test_parse_claim_missing_file(self, tmp_path):
        """Parse raises FileNotFoundError for missing file."""
        missing_path = tmp_path / "missing.claim.toml"
        with pytest.raises(FileNotFoundError):
            parse_claim(missing_path)

    def test_parse_claim_computes_sha256(self, temp_claim_file):
        """Parse computes SHA256 hash of file content."""
        claim = parse_claim(temp_claim_file)
        assert claim.sha256
        assert len(claim.sha256) == 64  # SHA256 hex string length

    def test_validate_claim_blank_kill_condition(self, tmp_path):
        """AC-03: blank kill_condition raises ERROR."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = ""

[[hypotheses]]
id = "H1"
label = "Test"

[[hypotheses]]
id = "H2"
label = "Test2"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("kill_condition" in e.message for e in result.errors)

    def test_validate_claim_missing_headline(self, tmp_path):
        """AC-03: missing headline raises ERROR."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H1"
label = "Test"

[[hypotheses]]
id = "H2"
label = "Test2"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("headline" in e.message for e in result.errors)

    def test_validate_claim_fewer_than_2_hypotheses(self, tmp_path):
        """AC-03: fewer than 2 hypotheses raises ERROR."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H1"
label = "Only one hypothesis"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("2" in e.message for e in result.errors)

    def test_validate_claim_no_null_or_misspec(self, tmp_path):
        """AC-03: no null/misspec hypothesis raises WARNING."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_alternative"
label = "Alternative"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("null" in e.message.lower() for e in result.errors)

    def test_validate_claim_opaque_id_without_label(self, tmp_path):
        """AC-03: opaque ID (matching /^[A-Z][0-9]+$/) without label raises WARNING."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H1"

[[confounds]]
id = "C1"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        # Should have errors for opaque IDs without labels
        assert not result.ok

    def test_validate_claim_missing_predicted_outcome(self, tmp_path):
        """AC-03: discriminability entry missing predicted_outcome raises ERROR."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("predicted_outcome" in e.message for e in result.errors)

    def test_validate_claim_valid(self, temp_claim_file):
        """AC-03: valid claim passes validation."""
        claim = parse_claim(temp_claim_file)
        result = validate_claim(claim)
        assert result.ok


class TestRegisterClaim:
    """Tests for claim registration."""

    def test_register_claim_success(
        self,
        temp_claim_file,  # noqa: ARG002 - pytest fixture
        temp_db,
        tmp_path,
    ):
        """AC-02: register claim writes path and SHA256 to campaigns table."""
        campaign_id = "test_campaign_id"

        # Insert campaign
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                campaign_id,
                "test",
                "test_campaign",
                "confirmation",
                "open",
                datetime.now(UTC).isoformat(),
            ],
        )
        temp_db.commit()

        # Register claim with relative path
        relative_path = Path("test.claim.toml")
        register_claim(relative_path, campaign_id, temp_db, tmp_path, force=False)

        # Verify stored
        row = temp_db.execute(
            "SELECT claim_path, claim_sha256 FROM campaigns WHERE id=?", [campaign_id]
        ).fetchone()
        assert row is not None
        assert row[0] == str(relative_path)
        assert len(row[1]) == 64  # SHA256

    def test_register_claim_rejects_absolute_path(
        self,
        temp_claim_file,  # noqa: ARG002 - pytest fixture
        temp_db,
        tmp_path,
    ):
        """AC-02: register rejects absolute paths that escape workspace."""
        campaign_id = "test_campaign_id"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                campaign_id,
                "test",
                "test_campaign",
                "confirmation",
                "open",
                datetime.now(UTC).isoformat(),
            ],
        )
        temp_db.commit()

        # Create a file outside workspace
        other_dir = Path("/tmp/outside_workspace")
        other_dir.mkdir(exist_ok=True)
        outside_file = other_dir / "outside.claim.toml"
        outside_file.write_text("[claim]\nheadline='test'")

        # Try to register with absolute path that escapes workspace
        with pytest.raises(RuntimeError, match="escapes"):
            register_claim(outside_file, campaign_id, temp_db, tmp_path, force=False)

    def test_register_claim_file_not_found(self, temp_db, tmp_path):
        """register raises FileNotFoundError for missing file."""
        campaign_id = "test_campaign_id"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                campaign_id,
                "test",
                "test_campaign",
                "confirmation",
                "open",
                datetime.now(UTC).isoformat(),
            ],
        )
        temp_db.commit()

        with pytest.raises(FileNotFoundError):
            register_claim(Path("missing.claim.toml"), campaign_id, temp_db, tmp_path, force=False)


class TestCheckSha:
    """Tests for SHA256 integrity checks."""

    def test_check_sha_match(self, temp_claim_file, tmp_path):
        """AC-11: check_sha passes when SHA256 matches."""
        claim = parse_claim(temp_claim_file)
        relative_path = temp_claim_file.relative_to(tmp_path)
        check_sha(str(relative_path), claim.sha256, tmp_path)  # Should not raise

    def test_check_sha_mismatch(self, temp_claim_file, tmp_path):
        """AC-11: check_sha raises ValueError on mismatch."""
        relative_path = temp_claim_file.relative_to(tmp_path)
        wrong_sha = "0" * 64
        with pytest.raises(ValueError, match="modified"):
            check_sha(str(relative_path), wrong_sha, tmp_path)

    def test_check_sha_file_not_found(self, tmp_path):
        """check_sha raises FileNotFoundError for missing file."""
        with pytest.raises(FileNotFoundError):
            check_sha("missing.claim.toml", "0" * 64, tmp_path)


class TestUnionGate:
    """Tests for Union Gate discriminability checking."""

    def test_run_union_gate_all_covered(self, temp_claim_file, temp_db):
        """Union Gate returns covered when all clauses have covering runs."""
        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"

        # Insert runs with discriminates covering the clause hypotheses
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, status, outcome, epistemic_class) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ["run1", campaign_id, json.dumps(["H_primary", "H_null"]), "completed", "pass", "confirmatory"],
        )
        # Add to campaign_runs
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.commit()

        verdict, uncovered = run_union_gate(temp_db, campaign_id, claim)
        assert verdict == "covered"
        assert uncovered == []

    def test_run_union_gate_uncovered(self, temp_claim_file, temp_db):
        """Union Gate returns confounded when clause is not covered."""
        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"

        # Insert run without the required hypothesis IDs
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates) VALUES (?, ?, ?)",
            ["run1", campaign_id, json.dumps(["H_primary"])],  # Missing H_null
        )
        # Add to campaign_runs
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.commit()

        verdict, uncovered = run_union_gate(temp_db, campaign_id, claim)
        assert verdict == "confounded"
        assert len(uncovered) > 0

    def test_run_union_gate_no_runs(self, temp_claim_file, temp_db):
        """Union Gate returns confounded when no runs exist."""
        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"

        verdict, uncovered = run_union_gate(temp_db, campaign_id, claim)
        assert verdict == "confounded"
        assert len(uncovered) > 0


def _write_ac23_claim(
    tmp_path,
    *,
    kill_condition_satisfiable_by_null,
    positive_control_clause=True,
):
    """Claim fixture for AC-23 / positive-control tests (debt #1071).

    `kill_condition_satisfiable_by_null` is emitted verbatim as TOML (True/False/None ->
    omitted entirely, to test the "field absent" case). `positive_control_clause` controls
    whether the C_main clause is tagged positive_control = true.
    """
    claim_path = tmp_path / "test.claim.toml"
    field_line = (
        ""
        if kill_condition_satisfiable_by_null is None
        else f"kill_condition_satisfiable_by_null = {str(kill_condition_satisfiable_by_null).lower()}\n"
    )
    pc_line = "positive_control = true\n" if positive_control_clause else ""
    content = f"""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"
{field_line}
[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null_misspec"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null_misspec"
planned_run_label = "main"
predicted_outcome = "discriminates"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null_misspec"]
{pc_line}"""
    claim_path.write_text(content)
    return claim_path


class TestAC23PositiveControl:
    """AC-23: kill_condition_satisfiable_by_null + positive_control clause requirement (debt #1071)."""

    def test_field_absent_errors(self, tmp_path):
        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=None)
        claim = parse_claim(path)
        result = validate_claim(claim)
        assert result.ok is False
        assert any("kill_condition_satisfiable_by_null" in e.message for e in result.errors)

    def test_true_without_positive_control_clause_errors(self, tmp_path):
        path = _write_ac23_claim(
            tmp_path, kill_condition_satisfiable_by_null=True, positive_control_clause=False
        )
        claim = parse_claim(path)
        result = validate_claim(claim)
        assert result.ok is False
        assert any("positive_control" in e.message for e in result.errors)

    def test_true_with_positive_control_clause_passes(self, tmp_path):
        path = _write_ac23_claim(
            tmp_path, kill_condition_satisfiable_by_null=True, positive_control_clause=True
        )
        claim = parse_claim(path)
        result = validate_claim(claim)
        assert result.ok is True

    def test_false_passes_unconditionally(self, tmp_path):
        path = _write_ac23_claim(
            tmp_path, kill_condition_satisfiable_by_null=False, positive_control_clause=False
        )
        claim = parse_claim(path)
        result = validate_claim(claim)
        assert result.ok is True


class TestDifferentialConfoundCheck:
    """Tests for differential_confound_check() (debt #1071)."""

    @staticmethod
    def _seed_covering_run(
        temp_db, campaign_id, run_id, *, differential_status, dependency_lock_sha256
    ):
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, differential_status, "
            "dependency_lock_sha256) VALUES (?, ?, ?, ?, ?)",
            [
                run_id,
                campaign_id,
                json.dumps(["H_primary", "H_null_misspec"]),
                differential_status,
                dependency_lock_sha256,
            ],
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [campaign_id, run_id],
        )
        temp_db.commit()

    def test_no_covering_run_uncontrolled(self, tmp_path, temp_db):
        from bathos.claim import differential_confound_check

        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)

        result = differential_confound_check(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert result["clauses"] == [
            {"id": "C_main", "label": "Main clause (C_main)", "status": "uncontrolled"}
        ]

    def test_covering_run_passed_and_lock_matches_controlled(self, tmp_path, temp_db):
        from bathos.checker import hash_dependency_lock
        from bathos.claim import differential_confound_check

        (tmp_path / "uv.lock").write_text("version = 1\n")
        lock_hash = hash_dependency_lock(tmp_path)

        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)
        self._seed_covering_run(
            temp_db, "camp1", "run1", differential_status="passed", dependency_lock_sha256=lock_hash
        )

        result = differential_confound_check(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert result["clauses"][0]["status"] == "controlled"

    def test_covering_run_invalid_measurement_uncontrolled(self, tmp_path, temp_db):
        from bathos.checker import hash_dependency_lock
        from bathos.claim import differential_confound_check

        (tmp_path / "uv.lock").write_text("version = 1\n")
        lock_hash = hash_dependency_lock(tmp_path)

        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)
        self._seed_covering_run(
            temp_db,
            "camp1",
            "run1",
            differential_status="invalid_measurement",
            dependency_lock_sha256=lock_hash,
        )

        result = differential_confound_check(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert result["clauses"][0]["status"] == "uncontrolled"

    def test_covering_run_dependency_drift_uncontrolled(self, tmp_path, temp_db):
        from bathos.checker import hash_dependency_lock
        from bathos.claim import differential_confound_check

        (tmp_path / "uv.lock").write_text("version = 1\n")
        lock_hash = hash_dependency_lock(tmp_path)

        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)
        self._seed_covering_run(
            temp_db, "camp1", "run1", differential_status="passed", dependency_lock_sha256=lock_hash
        )

        # Dependency environment changes after the run -- the recorded hash is now stale.
        (tmp_path / "uv.lock").write_text("version = 2\n")

        result = differential_confound_check(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert result["clauses"][0]["status"] == "uncontrolled"

    def test_ignores_clauses_not_tagged_positive_control(self, tmp_path, temp_db):
        from bathos.claim import differential_confound_check

        path = _write_ac23_claim(
            tmp_path, kill_condition_satisfiable_by_null=False, positive_control_clause=False
        )
        claim = parse_claim(path)

        result = differential_confound_check(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert result["clauses"] == []


class TestRunUnionGatePositiveControl:
    """run_union_gate()'s positive_control clause branch (debt #1071)."""

    def test_uncovered_when_positive_control_uncontrolled(self, tmp_path, temp_db):
        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)

        verdict, uncovered = run_union_gate(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert verdict == "confounded"
        assert "C_main" in uncovered

    def test_covered_when_positive_control_controlled(self, tmp_path, temp_db):
        from bathos.checker import hash_dependency_lock

        (tmp_path / "uv.lock").write_text("version = 1\n")
        lock_hash = hash_dependency_lock(tmp_path)

        path = _write_ac23_claim(tmp_path, kill_condition_satisfiable_by_null=True)
        claim = parse_claim(path)

        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, status, outcome, epistemic_class, "
            "differential_status, dependency_lock_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "run1",
                "camp1",
                json.dumps(["H_primary", "H_null_misspec"]),
                "completed",
                "pass",
                "confirmatory",
                "passed",
                lock_hash,
            ],
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", ["camp1", "run1"]
        )
        temp_db.commit()

        verdict, uncovered = run_union_gate(temp_db, "camp1", claim, workspace_root=tmp_path)
        assert verdict == "covered"
        assert uncovered == []

    @pytest.mark.parametrize(
        ("bad_status", "bad_outcome", "bad_class"),
        [
            ("running", "pass", "confirmatory"),
            ("completed", "pass", "exploratory"),
            ("completed", "unknown", "confirmatory"),
        ],
    )
    def test_multiple_positive_control_clauses_do_not_leak_exclusions(
        self,
        tmp_path: Path,
        temp_db: duckdb.DuckDBPyConnection,
        bad_status: str,
        bad_outcome: str,
        bad_class: str,
    ) -> None:
        """NC: extra_excl from C_pos1 must not leak cached differential_confound_check status onto C_pos2."""
        from bathos.checker import hash_dependency_lock
        from bathos.claim import run_union_gate_detailed

        (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        lock_hash = hash_dependency_lock(tmp_path)

        claim_path = tmp_path / "multi_pos.claim.toml"
        claim_path.write_text(
            """[claim]
headline = "Multi positive control"
kill_condition = "Either positive control fails"
kill_condition_satisfiable_by_null = true
regime = "seed=1..3"

[[hypotheses]]
id = "H1"
label = "H1"

[[hypotheses]]
id = "H2"
label = "H2"

[[hypotheses]]
id = "H_null_misspec"
label = "Null misspec"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_pos1"
description = "First positive control"
hypothesis_ids = ["H1"]
positive_control = true

[[claim.union_gate.clauses]]
id = "C_pos2"
description = "Second positive control"
hypothesis_ids = ["H2"]
positive_control = true
""",
            encoding="utf-8",
        )
        claim = parse_claim(claim_path)

        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, status, outcome, epistemic_class, "
            "differential_status, dependency_lock_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "run_pos1_ok",
                "camp_multi",
                json.dumps(["H1"]),
                "completed",
                "pass",
                "confirmatory",
                "passed",
                lock_hash,
            ],
        )
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, status, outcome, epistemic_class, "
            "differential_status, dependency_lock_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "run_pos2_bad",
                "camp_multi",
                json.dumps(["H2"]),
                bad_status,
                bad_outcome,
                bad_class,
                "passed",
                lock_hash,
            ],
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            ["camp_multi", "run_pos1_ok"],
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            ["camp_multi", "run_pos2_bad"],
        )
        temp_db.commit()

        detail = run_union_gate_detailed(temp_db, "camp_multi", claim, workspace_root=tmp_path)
        assert detail.verdict == "confounded"
        assert detail.clause_verdicts["C_pos1"] == "covered"
        assert detail.clause_verdicts["C_pos2"] == "uncovered"
        assert detail.uncovered_clauses == ["C_pos2"]


class TestClaimCoverageReport:
    """Tests for AC-12: claim-coverage JSON report emission."""

    def test_ac12_coverage_report_emitted(self, temp_claim_file, tmp_path):
        """AC-12: emit_claim_coverage_report writes JSON to correct path."""
        from bathos.campaigns import emit_claim_coverage_report

        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")
        uncovered_clauses = []
        verdict = "covered"
        bypass_reason = None

        # Create report
        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict=verdict,
            uncovered_clauses=uncovered_clauses,
            claim=claim,
            bypass_reason=bypass_reason,
        )

        # Verify file exists at correct path
        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        assert report_path.exists()

        # Verify JSON structure
        with open(report_path) as f:
            data = json.load(f)
        assert "coverage_fraction" in data
        assert "covered_clauses" in data
        assert "uncovered_clauses" in data
        assert "verdict_blocked" in data
        assert "bypass_reason" in data

    def test_ac12_coverage_fraction_full(self, temp_claim_file, tmp_path):
        """AC-12: coverage_fraction == 1.0 when all clauses covered."""
        from bathos.campaigns import emit_claim_coverage_report

        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")
        uncovered_clauses = []  # No uncovered clauses

        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict="covered",
            uncovered_clauses=uncovered_clauses,
            claim=claim,
            bypass_reason=None,
        )

        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        with open(report_path) as f:
            data = json.load(f)

        # With 1 clause and 0 uncovered, coverage should be 1.0
        assert data["coverage_fraction"] == 1.0

    def test_ac12_coverage_fraction_half(
        self,
        temp_claim_file,  # noqa: ARG002 - pytest fixture
        tmp_path,
    ):
        """AC-12: coverage_fraction == 0.5 when 1 of 2 clauses uncovered."""
        from bathos.campaigns import emit_claim_coverage_report

        # Create claim with 2 clauses
        claim_path = tmp_path / "test_2clause.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "pass"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary"]

[[claim.union_gate.clauses]]
id = "C_secondary"
description = "Secondary clause"
hypothesis_ids = ["H_null"]
""")
        claim = parse_claim(claim_path)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")
        uncovered_clauses = ["C_secondary"]  # 1 of 2 uncovered

        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict="confounded",
            uncovered_clauses=uncovered_clauses,
            claim=claim,
            bypass_reason=None,
        )

        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        with open(report_path) as f:
            data = json.load(f)

        assert data["coverage_fraction"] == 0.5
        assert len(data["uncovered_clauses"]) == 1
        assert "C_secondary" in data["uncovered_clauses"]

    def test_ac12_no_clauses_fraction_one(self, tmp_path):
        """AC-12: coverage_fraction == 1.0 when claim has no union_gate clauses."""
        from bathos.campaigns import emit_claim_coverage_report

        # Create claim with no clauses
        claim_path = tmp_path / "no_clauses.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test claim"
kill_condition = "Outcome != expected"

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
""")
        claim = parse_claim(claim_path)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")

        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict="covered",
            uncovered_clauses=[],
            claim=claim,
            bypass_reason=None,
        )

        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        with open(report_path) as f:
            data = json.load(f)

        assert data["coverage_fraction"] == 1.0

    def test_ac12_bypass_reason_in_report(self, temp_claim_file, tmp_path):
        """AC-12: bypass_reason appears in JSON when provided."""
        from bathos.campaigns import emit_claim_coverage_report

        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")
        bypass_reason = "force_verdict flag"

        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict="confounded",
            uncovered_clauses=["C_main"],
            claim=claim,
            bypass_reason=bypass_reason,
        )

        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        with open(report_path) as f:
            data = json.load(f)

        assert data["bypass_reason"] == bypass_reason


class TestBaselineParity:
    """Tests for AC-13: [baseline_parity] sub-block validation."""

    def test_ac13_parity_run_id_empty_warning(
        self,
        tmp_path,
        temp_db,  # noqa: ARG002 - pytest fixture
    ):
        """AC-13: confound with empty parity_run_id → WARNING."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Test confound"
[confounds.reference_parity]
parity_run_id = ""
reference_metric = "metric1"
reference_value = 100.0
equivalence_bound = 5.0
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim, db=None)

        # Should have error/warning
        assert not result.ok
        assert any("baseline admissibility" in str(e.message).lower() for e in result.errors)

    def test_ac13_metric_missing_is_error(self, tmp_path, temp_db):
        """AC-13: parity_run_id set but metric key missing from metadata → ERROR."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Test confound"
[confounds.reference_parity]
parity_run_id = "run_12345"
reference_metric = "nonexistent_metric"
reference_value = 100.0
equivalence_bound = 5.0
""")
        claim = parse_claim(claim_path)

        # Create a run in the DB without the parity_metric in metadata.
        # Include outcome and parity_run_type columns (v9 schema) so the graded-path
        # query succeeds; parity_run_type=NULL means this is a legacy run → graded path
        # skips and the legacy equivalence-bound path fires.
        temp_db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                outcome TEXT,
                parity_run_type TEXT,
                metadata TEXT
            )
        """)
        temp_db.execute(
            "INSERT INTO runs (id, outcome, parity_run_type, metadata) VALUES (?, ?, ?, ?)",
            ["run_12345", "pass", None, json.dumps({"other_metric": 50.0})],
        )
        temp_db.commit()

        result = validate_claim(claim, db=temp_db)

        # Should have error for missing metric key
        assert not result.ok
        assert any("parity_metric key" in str(e.message) for e in result.errors)

    def test_ac13_parity_run_not_compacted(self, tmp_path, temp_db):
        """AC-13: parity_run_id set but run not in DB → WARNING."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Test confound"
[confounds.reference_parity]
parity_run_id = "run_not_in_db"
reference_metric = "metric1"
reference_value = 100.0
equivalence_bound = 5.0
""")
        claim = parse_claim(claim_path)

        result = validate_claim(claim, db=temp_db)

        # Should have error/warning about not being compacted
        assert not result.ok
        assert any("bth compact" in str(e.message) for e in result.errors)

    def test_ac13_parity_pass(self, tmp_path, temp_db):
        """AC-13: parity check passes when |result - ref| < bound."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Test confound"
[confounds.reference_parity]
parity_run_id = "baseline_run"
reference_metric = "metric1"
reference_value = 100.0
equivalence_bound = 10.0
""")
        claim = parse_claim(claim_path)

        # Create baseline run with matching metric within bound.
        # Include outcome and parity_run_type (v9 schema); NULL parity_run_type → legacy path.
        temp_db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                outcome TEXT,
                parity_run_type TEXT,
                metadata TEXT
            )
        """)
        temp_db.execute(
            "INSERT INTO runs (id, outcome, parity_run_type, metadata) VALUES (?, ?, ?, ?)",
            ["baseline_run", "pass", None, json.dumps({"metric1": 102.0})],
        )
        temp_db.commit()

        result = validate_claim(claim, db=temp_db)

        # Should pass (have PASS in output) or be ok
        assert any("PASS" in str(e.message) for e in result.errors) or result.ok

    def test_ac13_parity_fail(self, tmp_path, temp_db):
        """AC-13: parity check fails when |result - ref| >= bound → WARNING."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Test confound"
[confounds.reference_parity]
parity_run_id = "baseline_run"
reference_metric = "metric1"
reference_value = 100.0
equivalence_bound = 5.0
""")
        claim = parse_claim(claim_path)

        # Create baseline run with metric outside bound.
        # Include outcome and parity_run_type (v9 schema); NULL parity_run_type → legacy path.
        temp_db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                outcome TEXT,
                parity_run_type TEXT,
                metadata TEXT
            )
        """)
        temp_db.execute(
            "INSERT INTO runs (id, outcome, parity_run_type, metadata) VALUES (?, ?, ?, ?)",
            ["baseline_run", "pass", None, json.dumps({"metric1": 110.0})],
        )
        temp_db.commit()

        result = validate_claim(claim, db=temp_db)

        # Should have error/warning about equivalence bound
        assert not result.ok
        assert any("equivalence bound" in str(e.message) for e in result.errors)


class TestSyntheticRecovery:
    """Tests for BP-2: [confounds.synthetic_recovery] sub-block validation."""

    def _claim_with_synth(self, tmp_path, gate_name="g", guards=None):
        guards = guards if guards is not None else ["src/component.py"]
        guards_toml = ", ".join(f'"{g}"' for g in guards)
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text(f"""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Pipeline soundness"
[confounds.synthetic_recovery]
gate_name = "{gate_name}"
guards = [{guards_toml}]
""")
        return claim_path

    def test_missing_gate_name_is_error(self, tmp_path):
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Pipeline soundness"
[confounds.synthetic_recovery]
guards = ["src/component.py"]
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim, db=None)
        assert not result.ok
        assert any("gate_name" in str(e.message) for e in result.errors)

    def test_missing_guards_is_error(self, tmp_path):
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C_1"
label = "Pipeline soundness"
[confounds.synthetic_recovery]
gate_name = "g"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim, db=None)
        assert not result.ok
        assert any("guards" in str(e.message) for e in result.errors)

    def test_no_workspace_root_skips_gate_state_with_info(self, tmp_path):
        claim_path = self._claim_with_synth(tmp_path)
        claim = parse_claim(claim_path)
        result = validate_claim(claim, db=None, workspace_root=None)
        assert result.ok
        assert any("skipping synthetic_recovery" in i for i in result.infos)

    def test_unknown_gate_warns(self, tmp_path):
        claim_path = self._claim_with_synth(tmp_path)
        claim = parse_claim(claim_path)
        result = validate_claim(claim, db=None, workspace_root=tmp_path)
        assert result.ok  # warning, not error
        assert any("UNKNOWN" in w for w in result.warnings)

    def test_green_gate_infos(self, tmp_path):
        import subprocess

        from bathos.gate import stamp_gate

        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
        guarded = tmp_path / "src" / "component.py"
        guarded.parent.mkdir(parents=True)
        guarded.write_text("x = 1\n")
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
        subprocess.run(
            ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True
        )
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

        claim_path = self._claim_with_synth(tmp_path)
        claim = parse_claim(claim_path)
        stamp_gate(tmp_path, "g", "pass", sha)

        result = validate_claim(claim, db=None, workspace_root=tmp_path)
        assert result.ok
        assert any("GREEN" in i for i in result.infos)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestAdvisoryLints:
    """Tests for AC-04, AC-05, AC-06 advisory lint checks."""

    def test_ac04_zero_power_single_label_warns(self, tmp_path):
        """AC-04: warn when all entries for a label have same predicted_outcome."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "same_result"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "same_result"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert len(result.warnings) >= 1
        assert any("zero discriminative power" in w for w in result.warnings)

    def test_ac04_zero_power_no_fire_with_different_outcomes(self, tmp_path):
        """AC-04: no warn when entries for same label have different outcomes."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "outcome_a"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "outcome_b"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert not any("zero discriminative power" in w for w in result.warnings)

    def test_ac04_zero_power_no_fire_single_entry_per_label(self, tmp_path):
        """AC-04: no warn when only 1 entry per label (guard fires)."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "outcome_a"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert not any("zero discriminative power" in w for w in result.warnings)

    def test_ac05_positive_bias_warns(self, tmp_path):
        """AC-05: warn when all entries predict same outcome."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "supports_primary"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run2"
predicted_outcome = "supports_primary"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run3"
predicted_outcome = "supports_primary"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert len(result.warnings) >= 1
        assert any("positive-testing bias" in w for w in result.warnings)

    def test_ac05_positive_bias_no_fire_single_entry(self, tmp_path):
        """AC-05: no warn with only 1 entry."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "supports_primary"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert not any("positive-testing bias" in w for w in result.warnings)

    def test_ac05_no_fire_mixed_outcomes(self, tmp_path):
        """AC-05: no warn when entries have different outcomes."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "outcome_a"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run2"
predicted_outcome = "outcome_b"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert not any("positive-testing bias" in w for w in result.warnings)

    def test_ac06_single_cell_gate_warns(self, temp_db):
        """AC-06: warn if all runs in campaign share identical metadata values."""
        from bathos.linter import check_single_cell_gate

        campaign_id = "test_campaign"

        # Insert campaign
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_campaign", "confirmation", "open", "2026-01-01T00:00:00Z"],
        )

        # Insert 2 runs with identical metadata
        metadata = json.dumps({"temperature": "300K", "pressure": "1atm"})
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, metadata],
        )
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run2", campaign_id, metadata],
        )

        # Link to campaign
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        claim_disc = []
        issues = check_single_cell_gate(claim_disc, campaign_id, temp_db)
        assert len(issues) >= 1
        assert any("single-cell-gate" in i.issue for i in issues)

    def test_ac06_no_fire_different_metadata(self, temp_db):
        """AC-06: no warn when runs have differing metadata values."""
        from bathos.linter import check_single_cell_gate

        campaign_id = "test_campaign"

        # Insert campaign
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_campaign", "confirmation", "open", "2026-01-01T00:00:00Z"],
        )

        # Insert 2 runs with different metadata values
        metadata1 = json.dumps({"temperature": "300K", "pressure": "1atm"})
        metadata2 = json.dumps({"temperature": "310K", "pressure": "1atm"})
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, metadata1],
        )
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run2", campaign_id, metadata2],
        )

        # Link to campaign
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        claim_disc = []
        issues = check_single_cell_gate(claim_disc, campaign_id, temp_db)
        assert not any("single-cell-gate" in i.issue for i in issues)

    def test_ac06_no_fire_single_run(self, temp_db):
        """AC-06: no warn with only 1 run."""
        from bathos.linter import check_single_cell_gate

        campaign_id = "test_campaign"

        # Insert campaign
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_campaign", "confirmation", "open", "2026-01-01T00:00:00Z"],
        )

        # Insert only 1 run
        metadata = json.dumps({"temperature": "300K", "pressure": "1atm"})
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, metadata],
        )

        # Link to campaign
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.commit()

        claim_disc = []
        issues = check_single_cell_gate(claim_disc, campaign_id, temp_db)
        assert not any("single-cell-gate" in i.issue for i in issues)

    def test_warnings_dont_set_ok_false(self, tmp_path):
        """CRITICAL: AC-04 or AC-05 warnings must NOT set ok=False."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "same"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "same"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert len(result.warnings) > 0
        assert len(result.errors) == 0

    def test_ac04_three_plus_entries_warns(self, tmp_path):
        """AC-04: warn with 3+ entries all same outcome (not just 2)."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_alt"
label = "Alternative"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "all_same"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_alt"
planned_run_label = "main"
predicted_outcome = "all_same"

[[claim.discriminability]]
hypothesis_a = "H_alt"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "all_same"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert any("zero discriminative power" in w for w in result.warnings)
        assert any("all 3" in w for w in result.warnings)

    def test_ac04_ac05_simultaneous(self, tmp_path):
        """AC-04 and AC-05 fire simultaneously on same claim."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "same"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "same"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run2"
predicted_outcome = "same"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        # Both AC-04 and AC-05 should fire
        assert any("zero discriminative power" in w for w in result.warnings)
        assert any("positive-testing bias" in w for w in result.warnings)
        assert len(result.warnings) >= 2

    def test_ac05_boundary_two_entries(self, tmp_path):
        """AC-05: boundary test with exactly 2 entries, same outcome."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run1"
predicted_outcome = "outcome_x"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run2"
predicted_outcome = "outcome_x"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        assert any("positive-testing bias" in w for w in result.warnings)

    def test_ac06_single_cell_db_exception_returns_empty(
        self,
        temp_db,  # noqa: ARG002 - pytest fixture
        tmp_path,  # noqa: ARG002 - pytest fixture
    ):
        """AC-06: DB exception returns empty list, doesn't crash."""
        campaign_id = "test_campaign_001"

        # Create broken DB without campaign_runs table
        bad_db = duckdb.connect(":memory:")
        bad_db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, metadata TEXT)")

        claim_disc = []
        issues = check_single_cell_gate(claim_disc, campaign_id, bad_db)
        assert issues == []

    def test_ac06_single_cell_zero_metadata_runs(self, temp_db):
        """AC-06: no issue when runs have no metadata."""
        campaign_id = "test_campaign_002"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_camp", "confirmation", "concluded", "2026-01-01T00:00:00"],
        )

        # Add runs with NULL metadata
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, metadata) VALUES (?, ?, ?, ?)",
            ["run1", campaign_id, None, None],
        )
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, claim_discriminates, metadata) VALUES (?, ?, ?, ?)",
            ["run2", campaign_id, None, None],
        )

        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        claim_disc = []
        issues = check_single_cell_gate(claim_disc, campaign_id, temp_db)
        # Should not flag as issue since metadata is missing
        assert not any("single-cell-gate" in i.issue for i in issues)

    def test_ac06_partial_metadata_coverage(self, temp_db):
        """AC-06: some runs have metadata, some don't."""
        campaign_id = "test_campaign_003"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_camp3", "confirmation", "concluded", "2026-01-01T00:00:00"],
        )

        # Run 1 with metadata
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, json.dumps({"param": 1.0, "metric": 100.0})],
        )
        # Run 2 without metadata
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run2", campaign_id, None],
        )

        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        issues = check_single_cell_gate([], campaign_id, temp_db)
        # Only 1 run with metadata, so shouldn't detect single-cell (need >= 2)
        assert not any("single-cell-gate" in i.issue for i in issues)

    def test_ac04_multiple_labels_different_outcomes(self, tmp_path):
        """AC-04: different labels with different outcomes should not warn."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "label_a"
predicted_outcome = "outcome_1"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "label_b"
predicted_outcome = "outcome_2"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert result.ok is True
        # Each label has only 1 entry, so no zero-power warning
        assert not any("zero discriminative power" in w for w in result.warnings)
        # Only 2 entries total with different outcomes, so no positive-bias
        assert not any("positive-testing bias" in w for w in result.warnings)

    def test_ac06_differing_metadata_values(self, temp_db):
        """AC-06: runs with differing metadata values should not flag."""
        campaign_id = "test_campaign_004"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_camp4", "confirmation", "concluded", "2026-01-01T00:00:00"],
        )

        # Run 1
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, json.dumps({"param": 1.0, "metric": 100.0})],
        )
        # Run 2 with different param value
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run2", campaign_id, json.dumps({"param": 2.0, "metric": 100.0})],
        )

        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        issues = check_single_cell_gate([], campaign_id, temp_db)
        # param differs, so not single-cell
        assert not any("single-cell-gate" in i.issue for i in issues)

    def test_ac03_opaque_id_requires_label(self, tmp_path):
        """AC-03: opaque hypothesis IDs like 'H1' require descriptive label."""
        claim_path = tmp_path / "test.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H1"
label = ""

[[hypotheses]]
id = "H_null"
label = "Null"
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        assert any("Opaque hypothesis id" in str(e.message) for e in result.errors)

    def test_ac06_all_identical_metadata_warns(self, temp_db):
        """AC-06: single-cell-gate warns when all runs have identical metadata values."""
        campaign_id = "test_campaign_005"
        temp_db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, "test", "test_camp5", "confirmation", "concluded", "2026-01-01T00:00:00"],
        )

        # Both runs with identical metadata
        metadata_same = json.dumps({"param": 1.0, "metric": 100.0})
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run1", campaign_id, metadata_same],
        )
        temp_db.execute(
            "INSERT INTO runs (id, campaign_id, metadata) VALUES (?, ?, ?)",
            ["run2", campaign_id, metadata_same],
        )

        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run1"]
        )
        temp_db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [campaign_id, "run2"]
        )
        temp_db.commit()

        issues = check_single_cell_gate([], campaign_id, temp_db)
        # Should flag single-cell-gate smell when all metadata values are identical
        assert any("single-cell-gate" in i.issue for i in issues)
        assert any(i.severity.value == "warning" for i in issues)


class TestClaimDisplayLabels:
    """Tests for display_label / format_hypothesis_ref helpers (#2604)."""

    def test_display_label_prefers_label(self):
        from bathos.claim import display_label

        assert display_label({"id": "H1", "label": "Main effect"}) == "Main effect"

    def test_display_label_falls_back_to_id(self):
        from bathos.claim import display_label

        assert display_label({"id": "H_main", "label": ""}) == "H_main"

    def test_format_hypothesis_ref_unknown_id(self, temp_claim_file):
        from bathos.claim import format_hypothesis_ref

        claim = parse_claim(temp_claim_file)
        assert format_hypothesis_ref(claim, "H_missing") == "H_missing"

    def test_format_hypothesis_ref_includes_label(self, tmp_path):

        claim_path = tmp_path / "labels.claim.toml"
        claim_path.write_text("""[claim]
headline = "Test"
kill_condition = "test"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary mechanism"

[[hypotheses]]
id = "H_null"
label = "Null"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "run_a"
predicted_outcome = ""
""")
        claim = parse_claim(claim_path)
        result = validate_claim(claim)
        assert not result.ok
        msg = str(result.errors[0].message)
        assert "Primary mechanism (H_primary)" in msg
        assert "Null (H_null)" in msg

    def test_ac12_coverage_report_includes_clause_labels(self, temp_claim_file, tmp_path):
        from bathos.campaigns import emit_claim_coverage_report

        claim = parse_claim(temp_claim_file)
        campaign_id = "test_campaign"
        catalog_dir = str(tmp_path / "catalog")

        emit_claim_coverage_report(
            db=None,
            catalog_dir=catalog_dir,
            campaign_id=campaign_id,
            verdict="covered",
            uncovered_clauses=[],
            claim=claim,
            bypass_reason=None,
        )

        report_path = (
            Path(catalog_dir) / "sidecars" / campaign_id / f"claim_coverage_{campaign_id}.json"
        )
        with open(report_path) as f:
            data = json.load(f)

        assert "clause_labels" in data
        assert data["clause_labels"]["C_main"]


# ---------------------------------------------------------------------------
# AC-25: register_claim's two runlog write sites (delivery step 2b, wave ii):
# campaign.created (the recovery insert, tested in tests/test_campaigns.py's
# analogous conclude_campaign case) and campaign.claim_bound (this one).
# ---------------------------------------------------------------------------


def _read_jsonl_dir(log_dir):
    import json as _json

    lines = []
    if not log_dir.exists():
        return lines
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                lines.append(_json.loads(line))
    return lines


def test_register_claim_flag_off_is_legacy_only(
    temp_claim_file, temp_db, tmp_path  # noqa: ARG001 - pytest fixture
):
    from bathos.runlog.writer import reset_writers_for_test

    campaign_id = "flagoff_campaign"
    temp_db.execute(
        "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
        "VALUES (?, 'test', 'test_campaign', 'confirmation', 'open', ?)",
        [campaign_id, datetime.now(UTC).isoformat()],
    )
    temp_db.commit()

    register_claim(Path("test.claim.toml"), campaign_id, temp_db, tmp_path, force=False)

    row = temp_db.execute(
        "SELECT claim_path, claim_sha256 FROM campaigns WHERE id=?", [campaign_id]
    ).fetchone()
    assert row is not None
    assert row[0] == "test.claim.toml"
    assert row[1]
    assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    reset_writers_for_test()


def test_register_claim_flag_on_emits_claim_bound_event_only(
    temp_claim_file, temp_db, tmp_path, monkeypatch  # noqa: ARG001 - pytest fixture
):
    from bathos.runlog.writer import reset_writers_for_test

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

    campaign_id = "flagon_campaign"
    temp_db.execute(
        "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
        "VALUES (?, 'test', 'test_campaign', 'confirmation', 'open', ?)",
        [campaign_id, datetime.now(UTC).isoformat()],
    )
    temp_db.commit()

    register_claim(
        Path("test.claim.toml"), campaign_id, temp_db, tmp_path, force=False, catalog_dir=catalog_dir
    )

    row = temp_db.execute(
        "SELECT claim_path, claim_sha256 FROM campaigns WHERE id=?", [campaign_id]
    ).fetchone()
    assert row == (None, None)  # no legacy UPDATE

    lines = _read_jsonl_dir(Path.home() / ".bth" / "log" / "unaffiliated")
    bound = [line for line in lines if line["kind"] == "campaign.claim_bound"]
    assert len(bound) == 1
    assert bound[0]["entity"] == [campaign_id]
    assert bound[0]["data"]["claim_path"] == "test.claim.toml"
    assert bound[0]["data"]["claim_sha256"]
    reset_writers_for_test()


class TestPortableSidecarResolutionInClaim:
    """#2225: review_coverage_check and contradicted_citations use resolve_sidecar_for_run."""

    def test_resolves_relative_frozen_and_legacy_remote_sidecars(self, tmp_path, monkeypatch):
        import hashlib

        import duckdb

        from bathos.claim import contradicted_citations, review_coverage_check
        from bathos.sidecar import snapshot_sidecar_file

        class _Claim:
            hypotheses = [{"id": "H1"}, {"id": "H2"}, {"id": "H3"}]
            confounds = []
            discriminability = [
                {
                    "hypothesis_a": "H1",
                    "hypothesis_b": "H2",
                    "planned_run_label": "fail",
                    "predicted_outcome": "H2",
                }
            ]

        def _sc(bears_on: str) -> str:
            return (
                '[experiment]\nhypothesis = "h"\n'
                f'[[review.literature]]\nref = "10.1/{bears_on}"\nclaim = "c"\n'
                f'bears_on = "{bears_on}"\ndisposition = "supports"\n'
                '[outcomes.pass]\ncondition = "x < 5"\ndecision = "go"\nreasoning = "r"\n'
                '[outcomes.fail]\ncondition = "x >= 5"\ndecision = "stop"\nreasoning = "r"\n'
                'is_residual = true\n[result_schema]\nx = "float"\n'
            )

        ws = tmp_path / "workspace"
        (ws / "scripts" / "experiments").mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        cat_dir = tmp_path / "catalog"
        cat_dir.mkdir()
        db = duckdb.connect(":memory:")
        db.execute(
            "CREATE TABLE runs (id VARCHAR, sidecar_path VARCHAR, sidecar_sha256 VARCHAR, outcome VARCHAR)"
        )
        db.execute("CREATE TABLE campaign_runs (campaign_id VARCHAR, run_id VARCHAR)")

        # 1. Relative sidecar_path resolved under workspace_root
        rel_sc = ws / "scripts" / "experiments" / "r1.bth.toml"
        rel_sc.write_text(_sc("H1"), encoding="utf-8")
        rel_sha = hashlib.sha256(rel_sc.read_bytes()).hexdigest()
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?)",
            ["r1", "scripts/experiments/r1.bth.toml", rel_sha, "fail"],
        )
        db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "r1"])

        # 2. Disappeared /tmp worktree sidecar recovered from catalog frozen snapshot
        gone_sc = tmp_path / "tmp_wt" / "r2.bth.toml"
        gone_sc.parent.mkdir()
        gone_sc.write_text(_sc("H2"), encoding="utf-8")
        gone_sha = hashlib.sha256(gone_sc.read_bytes()).hexdigest()
        snapshot_sidecar_file(gone_sc, cat_dir, sha256=gone_sha, run_id="r2")
        gone_sc.unlink()
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?)", ["r2", str(gone_sc), gone_sha, "pass"])
        db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "r2"])

        # 3. Legacy remote cluster absolute path matched by workspace suffix + sha256
        local_h3 = ws / "scripts" / "experiments" / "r3.bth.toml"
        local_h3.write_text(_sc("H3"), encoding="utf-8")
        h3_sha = hashlib.sha256(local_h3.read_bytes()).hexdigest()
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?)",
            ["r3", "/remote/cluster/proj/scripts/experiments/r3.bth.toml", h3_sha, "pass"],
        )
        db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "r3"])

        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        cov = review_coverage_check(db, "camp", _Claim(), workspace_root=ws)
        assert cov["verdict"] == "covered"
        assert cov["sidecars_read"] == 3
        assert cov["sidecars_unreadable"] == 0

        cc = contradicted_citations(db, "camp", _Claim(), workspace_root=ws)
        assert cc["supports_seen"] == 3
        assert len(cc["contradicted"]) == 1
        assert cc["contradicted"][0]["run_id"] == "r1"

    def test_missing_sidecar_without_snapshot_reports_unreadable(self, tmp_path):
        import duckdb

        from bathos.claim import review_coverage_check

        class _Claim:
            hypotheses = [{"id": "H1"}]
            confounds = []

        db = duckdb.connect(":memory:")
        db.execute(
            "CREATE TABLE runs (id VARCHAR, sidecar_path VARCHAR, sidecar_sha256 VARCHAR, outcome VARCHAR)"
        )
        db.execute("CREATE TABLE campaign_runs (campaign_id VARCHAR, run_id VARCHAR)")
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?)",
            ["missing", "/no/such/host/scripts/missing.bth.toml", "deadbeef", "pass"],
        )
        db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "missing"])

        res = review_coverage_check(db, "camp", _Claim(), workspace_root=tmp_path)
        assert res["verdict"] == "uncovered"
        assert res["sidecars_unreadable"] == 1
        assert res["sidecars_read"] == 0

    def test_citation_contradicted_matches_run_label_and_outcome_vocabulary(self, tmp_path):
        """#2220: planned_run_label naming a script/sidecar stem or tag fires with runs.outcome."""
        import hashlib

        import duckdb

        from bathos.claim import citation_contradicted, contradicted_citations, parse_claim

        claim_path = tmp_path / "claim.bth.toml"
        claim_path.write_text(
            """[claim]
headline = "Sparse attention holds at 2k"
kill_condition = "Sparse fails at 2k"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Sparse parity"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "ctx_2k"
predicted_outcome = "pass"
""",
            encoding="utf-8",
        )
        claim = parse_claim(claim_path)

        # Direct helper: matching run label + failed outcome contradicts H_primary
        assert citation_contradicted(claim, "H_primary", "fail", run_labels=["ctx_2k"]) == "contradicted"
        assert citation_contradicted(claim, "H_primary", "pass", run_labels=["ctx_2k"]) == "consistent"
        assert citation_contradicted(claim, "H_primary", "unknown", run_labels=["ctx_2k"]) == "indeterminate"
        assert citation_contradicted(claim, "H_primary", "fail", run_labels=["ctx_8k"]) == "indeterminate"

        # End-to-end DB query using sidecar stem ("ctx_2k") against runs.outcome ("fail")
        sidecar_path = tmp_path / "ctx_2k.bth.toml"
        sidecar_path.write_text(
            '[experiment]\nhypothesis = "h"\n'
            '[[review.literature]]\nref = "10.1/sparse"\nclaim = "c"\n'
            'bears_on = "H_primary"\ndisposition = "supports"\n'
            '[outcomes.pass]\ncondition = "x < 5"\ndecision = "go"\nreasoning = "r"\n'
            '[outcomes.fail]\ncondition = "x >= 5"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
            '[result_schema]\nx = "float"\n',
            encoding="utf-8",
        )
        sc_sha = hashlib.sha256(sidecar_path.read_bytes()).hexdigest()

        db = duckdb.connect(":memory:")
        db.execute(
            "CREATE TABLE runs (id VARCHAR, sidecar_path VARCHAR, sidecar_sha256 VARCHAR, "
            "outcome VARCHAR, command VARCHAR, argv VARCHAR, tags VARCHAR, metadata VARCHAR)"
        )
        db.execute("CREATE TABLE campaign_runs (campaign_id VARCHAR, run_id VARCHAR)")
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ["r1", str(sidecar_path), sc_sha, "fail", "python ctx_2k.py", '["python", "ctx_2k.py"]', "[]", "{}"],
        )
        db.execute("INSERT INTO campaign_runs VALUES (?, ?)", ["camp", "r1"])

        res = contradicted_citations(db, "camp", claim, workspace_root=tmp_path)
        assert res["supports_seen"] == 1
        assert res["evaluable"] == 1
        assert len(res["contradicted"]) == 1
        assert res["contradicted"][0]["run_id"] == "r1"


# ── Scope premises & sensitivity gating (#3711) ───────────────────────────────


def _setup_premise_campaign_fixture(
    tmp_path: Path,
    *,
    mode: str = "confirmation",
    parent_premises_toml: str = "",
    member_premises_toml: str = "",
    member_excluded_levels_toml: str = "",
    sens_runs: list[dict] | None = None,
):
    import hashlib

    from bathos.campaigns import add_run_to_campaign, create_campaign
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)
    (tmp_path / ".bth.toml").write_text(
        f'[project]\nslug = "premproj"\nroot = "."\ncatalog_dir = "{cat}"\n',
        encoding="utf-8",
    )
    claim_path = tmp_path / "claim.bth.toml"
    claim_path.write_text(
        """
[claim]
headline = "Premise gated claim"
kill_condition = "H1 fails"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H1"
label = "Primary hypothesis"

[[hypotheses]]
id = "H2"
label = "Rival hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "c1"
hypothesis_ids = ["H1"]
""",
        encoding="utf-8",
    )

    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)

    runs_to_write: list[Run] = []
    parent_id = ""
    if parent_premises_toml:
        p_sc = exp_dir / "parent.bth.toml"
        p_sc.write_text(
            '[experiment]\nhypothesis = "h"\nstage_name = "exploration"\n'
            '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
            '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
            '[result_schema]\nx = "float"\n'
            + parent_premises_toml,
            encoding="utf-8",
        )
        p_sha = hashlib.sha256(p_sc.read_bytes()).hexdigest()
        parent_id = "run-parent-prem-1"
        runs_to_write.append(
            Run(
                id=parent_id,
                project_slug="premproj",
                command="python parent.py",
                argv=["python", "parent.py"],
                git_hash="abc",
                git_branch="main",
                git_dirty=False,
                status="completed",
                exit_code=0,
                outcome="pass",
                sidecar_path=str(p_sc),
                sidecar_sha256=p_sha,
            )
        )

    for sr in sens_runs or []:
        s_sc = exp_dir / f"{sr['id']}.bth.toml"
        s_sc.write_text(
            '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
            '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
            '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
            '[result_schema]\nx = "float"\n'
            + sr.get("premises_toml", ""),
            encoding="utf-8",
        )
        s_sha = hashlib.sha256(s_sc.read_bytes()).hexdigest()
        runs_to_write.append(
            Run(
                id=sr["id"],
                project_slug=sr.get("project_slug", "premproj"),
                command=f"python {sr['id']}.py",
                argv=["python", f"{sr['id']}.py"],
                git_hash="abc",
                git_branch="main",
                git_dirty=False,
                status=sr.get("status", "completed"),
                exit_code=0 if sr.get("status", "completed") == "completed" else 1,
                outcome=sr.get("outcome", "pass"),
                sidecar_path=str(s_sc),
                sidecar_sha256=s_sha,
            )
        )

    m_sc = exp_dir / "member.bth.toml"
    m_sc.write_text(
        '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
        'claim_discriminates = ["H1"]\n'
        + member_excluded_levels_toml
        + '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
        + member_premises_toml,
        encoding="utf-8",
    )
    from datetime import datetime, timedelta

    db = duckdb.connect(str(cat / "bathos.db"))
    camp = create_campaign(db, name="PremCamp", project_slug="premproj", mode=mode, catalog_dir=cat)
    run_ts = datetime.fromisoformat(camp.started_at) + timedelta(minutes=1)
    db.close()

    m_sha = hashlib.sha256(m_sc.read_bytes()).hexdigest()
    member_run = Run(
        id="run-member-prem-1",
        project_slug="premproj",
        command="python member.py",
        argv=["python", "member.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=run_ts,
        status="completed",
        exit_code=0,
        outcome="pass",
        epistemic_class="confirmatory",
        stage_name="validation",
        sidecar_path=str(m_sc),
        sidecar_sha256=m_sha,
        parent_run_id=parent_id,
        claim_discriminates=json.dumps(["H1"]),
    )
    runs_to_write.append(member_run)

    for r in runs_to_write:
        write_run(r, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    add_run_to_campaign(db, camp.id, member_run.id, catalog_dir=cat)
    return cat, db, camp, claim_path, member_run


def test_claim_register_and_union_gate_fail_closed_on_unrun_or_invalid_sensitivity(
    tmp_path: Path,
):
    """FR-2 / Negative Control #3: register_claim, _claim_register_sync, and run_union_gate fail closed."""
    from bathos.errors import PremiseSensitivityUnrunError
    from bathos.mcp import _claim_register_sync

    # 1. sensitivity_check = "not run" -> PremiseSensitivityUnrunError + error_code == "premise_sensitivity_unrun"
    cat, db, camp, claim_path, _m = _setup_premise_campaign_fixture(
        tmp_path / "not_run",
        member_premises_toml=(
            '\n[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\n'
            'decided_by = "agent_default"\nsensitivity_check = "not run"\n'
        ),
    )
    try:
        with pytest.raises(PremiseSensitivityUnrunError) as exc_info:
            register_claim(claim_path, camp.id, db, tmp_path / "not_run", catalog_dir=cat)
        assert exc_info.value.code == "premise_sensitivity_unrun"

        claim_obj = parse_claim(claim_path)
        verdict, uncovered = run_union_gate(
            db, camp.id, claim_obj, workspace_root=tmp_path / "not_run", catalog_dir=cat
        )
        assert verdict == "confounded"
        assert uncovered == ["c1"]
    finally:
        db.close()

    sync_res = _claim_register_sync(
        "claim.bth.toml", camp.id, cat, tmp_path / "not_run"
    )
    assert sync_res["ok"] is False
    assert sync_res["error_code"] == "premise_sensitivity_unrun"

    # 2. Omitted sensitivity_check (None) on agent_default AND conditional_owner_ruling fails closed
    cat2, db2, camp2, claim2, _m2 = _setup_premise_campaign_fixture(
        tmp_path / "omitted",
        member_premises_toml=(
            '\n[[premises]]\nid = "p_agent"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\n'
            'decided_by = "agent_default"\n'
            '[[premises]]\nid = "p_cond"\nscope_restriction = "s"\nreason = "r"\nconsequence = "c"\n'
            'decided_by = "owner_ruling"\nquote = "If p_agent."\ndate = "2026-11-30"\n'
            'assumes_premises = ["p_agent"]\n'
        ),
    )
    try:
        with pytest.raises(PremiseSensitivityUnrunError):
            register_claim(claim2, camp2.id, db2, tmp_path / "omitted", catalog_dir=cat2)
    finally:
        db2.close()

    # 3. Inherited "not run" from parent_run_id fails closed
    cat3, db3, camp3, claim3, _m3 = _setup_premise_campaign_fixture(
        tmp_path / "inherited_not_run",
        parent_premises_toml=(
            '\n[[premises]]\nid = "p_up"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\n'
            'decided_by = "agent_default"\nsensitivity_check = "not run"\n'
        ),
    )
    try:
        with pytest.raises(PremiseSensitivityUnrunError):
            register_claim(claim3, camp3.id, db3, tmp_path / "inherited_not_run", catalog_dir=cat3)
    finally:
        db3.close()

    # 4. Unbacked [excluded_levels] without [[premises]] fails closed
    cat4, db4, camp4, claim4, _m4 = _setup_premise_campaign_fixture(
        tmp_path / "unbacked_excl",
        member_excluded_levels_toml='[factors.excluded_levels]\n"temp.400K" = "unstable"\n',
    )
    try:
        with pytest.raises(PremiseSensitivityUnrunError):
            register_claim(claim4, camp4.id, db4, tmp_path / "unbacked_excl", catalog_dir=cat4)
    finally:
        db4.close()


@pytest.mark.parametrize(
    ("case_name", "sens_ref", "sens_runs"),
    [
        ("self_ref", "run-member-prem-1", []),
        ("missing_run", "run-does-not-exist", []),
        ("foreign_project", "run-foreign-1", [{"id": "run-foreign-1", "project_slug": "other"}]),
        ("running_status", "run-running-1", [{"id": "run-running-1", "status": "running", "outcome": ""}]),
        ("failed_outcome", "run-fail-1", [{"id": "run-fail-1", "status": "completed", "outcome": "fail"}]),
        (
            "nested_unrun_sens",
            "run-nested-1",
            [
                {
                    "id": "run-nested-1",
                    "premises_toml": (
                        '\n[[premises]]\nid = "inner"\nexclusion = "e"\nreason = "r"\n'
                        'consequence = "c"\ndecided_by = "agent_default"\nsensitivity_check = "not run"\n'
                    ),
                }
            ],
        ),
    ],
)
def test_claim_register_rejects_invalid_sensitivity_run_targets(
    tmp_path: Path, case_name: str, sens_ref: str, sens_runs: list[dict]
):
    """FR-2/D4: self, missing, foreign-project, non-terminal, failed, and nested-unrun sensitivity runs fail closed."""
    from bathos.errors import PremiseSensitivityUnrunError

    ws = tmp_path / case_name
    cat, db, camp, claim_path, _m = _setup_premise_campaign_fixture(
        ws,
        member_premises_toml=(
            f'\n[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\n'
            f'decided_by = "agent_default"\nsensitivity_check = "{sens_ref}"\n'
        ),
        sens_runs=sens_runs,
    )
    try:
        with pytest.raises(PremiseSensitivityUnrunError):
            register_claim(claim_path, camp.id, db, ws, catalog_dir=cat)
    finally:
        db.close()


def test_claim_register_and_union_gate_pass_when_sensitivity_run_passes(tmp_path: Path):
    """Positive control: valid same-project completed outcome='pass' sensitivity run passes claim register & Union Gate."""
    ws = tmp_path / "passing"
    cat, db, camp, claim_path, _m = _setup_premise_campaign_fixture(
        ws,
        member_premises_toml=(
            '\n[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\n'
            'decided_by = "agent_default"\nsensitivity_check = "run-sens-pass-1"\n'
        ),
        sens_runs=[{"id": "run-sens-pass-1", "status": "completed", "outcome": "pass"}],
    )
    try:
        register_claim(claim_path, camp.id, db, ws, catalog_dir=cat)
        verdict, uncovered = run_union_gate(
            db, camp.id, parse_claim(claim_path), workspace_root=ws, catalog_dir=cat
        )
        assert verdict == "covered"
        assert uncovered == []
    finally:
        db.close()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
