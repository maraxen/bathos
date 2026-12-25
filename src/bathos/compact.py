from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import os
import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from bathos.catalog import CorruptFragment, iter_run_fragments, read_runs_report
from bathos.output_tiers.reference import with_run_end
from bathos.schema import CURRENT_SCHEMA_VERSION, Run
from bathos.telemetry import event
from bathos.walk import iter_project_files

# DE-RISK SPIKE (gate 2b-A, #3485, branch figure-eda-2bA-durability-spike — NOT on
# main): anchor cool-tier schema, imported lazily inside _ingest_anchor_fragments to
# avoid a hard import-time dependency of compact.py on anchor.py for callers that
# never anchor anything. See bathos.anchor module docstring "UPDATE" section.

logger = logging.getLogger(__name__)


class CorruptDatabaseError(RuntimeError):
    """Raised when bathos.db cannot be opened or fails a post-connect check.

    Attributes:
        db_path: Path to the database file that failed the check.
    """

    def __init__(self, message: str, db_path: Path | None = None) -> None:
        super().__init__(message)
        self.db_path = db_path


class CompactionLockedError(RuntimeError):
    """Raised when compact() cannot acquire the advisory lock."""

    pass


def _backup_warm_db(db_path: Path) -> None:
    """Create a timestamped backup of bathos.db before force_rebuild deletion.

    Copies bathos.db to bathos.db.bak-<YYYYMMDD_HHMMSS>. Rotates old backups,
    keeping at most 3 files. Deletes older backups beyond the limit.

    Best-effort: logs warning on failure but does not raise (compaction continues).
    """
    if not db_path.exists():
        return

    try:
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup_path = db_path.parent / f"bathos.db.bak-{timestamp}"

        # Copy the file
        shutil.copy2(db_path, backup_path)
        logger.info(f"Created backup: {backup_path}")

        # Rotate: keep at most 3 backups
        # List all .bak-* files, sorted by modification time (oldest first)
        bak_files = sorted(
            db_path.parent.glob("bathos.db.bak-*"),
            key=lambda p: p.stat().st_mtime,
        )

        MAX_WARM_BACKUPS = 3
        if len(bak_files) > MAX_WARM_BACKUPS:
            for old_backup in bak_files[:-MAX_WARM_BACKUPS]:
                old_backup.unlink()
                logger.info(f"Rotated out old backup: {old_backup}")

    except Exception as e:
        logger.warning(f"Failed to backup bathos.db before force_rebuild: {e}")


#: DuckDB error classes that indicate the warm DB's own state (a stale ART/PK index,
#: or a row that violates a constraint) is blocking compaction, as opposed to a lock
#: conflict (IOException) or a bug in a query. Debt #2010.
_WARM_INDEX_ERRORS = (duckdb.ConstraintException, duckdb.InternalException)

# Columns the runner rewrites in the cool fragment when a run finishes, beyond the
# status/outcome/metadata core; the compact refresh must carry them too (debt #2689).
_REFRESH_FINISH_COLS = (
    "outcome_is_residual",
    "adversarial_check_status",
    "adversarial_check_result",
    "output_paths",
    "parity_run_type",
    "coverage_run_type",
    "differential_status",
    "differential_off_value",
    "differential_on_value",
    "tentative_outcome",
)

# Classes whose runs record an observation, not a verdict (spec 261015 §3.2): a postmortem
# verdict override is a tentative label for them and never replaces `outcome`.
_OBSERVATION_CLASSES = ("exploratory", "calibrating")


def _cool_finish_value(run: Run, col: str):
    """A cool finish-time value, normalised the way the warm comparison sees it."""
    value = getattr(run, col, None)
    if col == "output_paths":
        return list(value or [])
    if col == "outcome_is_residual":
        return bool(value)
    return value if value != "" else None


def _warm_finish_value(col: str, value):
    """A warm finish-time value, normalised to match `_cool_finish_value`."""
    if col == "output_paths":
        return list(value or [])
    if col == "outcome_is_residual":
        return bool(value)
    return value if value != "" else None


def _warm_index_error(exc: Exception, db_path: Path) -> CorruptDatabaseError:
    """Build the actionable error for a stale-index / constraint failure in compact().

    Deliberately does NOT auto-rebuild: `force_rebuild` deletes bathos.db, and rebuild
    paths have wiped warm-only tables before (debt #2196). The warm tier is a cache
    re-derivable from the cool fragments, but that is the operator's call. The message
    names both remedies; the original DuckDB error is chained and quoted.
    """
    message = (
        f"compact failed: DuckDB reported an index/constraint error on {db_path} "
        f"({type(exc).__name__}: {exc}). This usually means a stale index in the warm "
        "catalog, or a row that violates a constraint, and it will block every compact "
        "until fixed. It can also come from a malformed cool fragment (e.g. a campaign "
        "row failing a CHECK) -- read the quoted error first, because a rebuild re-ingests "
        "the same fragments and will fail the same way. Rows ingested earlier in this "
        "compact are kept; nothing is deleted or rebuilt automatically. "
        "Remedy for a stale index: back up and rebuild the warm tier from the cool fragments with "
        "`bth compact --force-rebuild` (a bathos.db.bak-<timestamp> copy is kept), or "
        "run `bth repair --tier warm` to see the planned repair (add `--no-dry-run "
        "--acknowledge-warm-loss` to apply)."
    )
    logger.error(message)
    return CorruptDatabaseError(message, db_path=db_path)


def _collect_output_metadata(output_path: str) -> dict:
    """Collect metadata about an output file.

    Returns dict with:
    - status: "present", "missing", or "unreadable"
    - size_bytes: file size (0 if missing/unreadable)
    - mtime_unix: modification time (Unix timestamp)
    - sha256: file hash (None for a directory or an unreadable file; no size cap since the
      output-tiering standard, spec 261023 section 3.1 -- `hash_file` streams)
    """
    from bathos.output_tiers.reference import file_metadata

    return file_metadata(output_path)


@dataclass
class CompactResult:
    """Result of a compact operation."""

    ingested: int
    skipped: int
    duration_s: float
    corrupt_fragments: list[CorruptFragment] = field(default_factory=list)
    # Already-ingested runs (counted in `skipped`) whose warm row was updated because
    # the cool fragment had changed -- e.g. a run rewritten running -> completed
    # (debt #2689 / #1647).
    refreshed: int = 0
    # Log mode (post-cutover): compact is the explicit ingest trigger, not a cool->warm
    # fold. `ingested`/`skipped`/`refreshed` then count new events / known events /
    # re-folded entities; `ingest_ran` is False when ingest was skipped (SLURM node
    # or BTH_NO_INGEST=1), in which case the index was NOT refreshed.
    log_mode: bool = False
    ingest_ran: bool = True
    quarantined: int = 0


# Migration registry: transforms Run objects from older schema versions to current
MIGRATIONS: dict[str, Callable[[dict], dict]] = {}


def _migrate_v0(run_dict: dict) -> dict:
    """Migrate v0 fragment (missing schema_version) to v1."""
    # v0 runs have no schema_version; set to "1" for compatibility
    run_dict["schema_version"] = "1"
    return run_dict


def _migrate_v1(run_dict: dict) -> dict:
    """Migrate v1 fragment (no hostname) to v2.

    v1 fragments have schema_version='1' but no hostname field.
    This migration adds hostname (defaults to "") and updates version.
    """
    run_dict["hostname"] = ""
    run_dict["schema_version"] = "2"  # hardcoded: v1→v2 always
    return run_dict


def _migrate_v2(run_dict: dict) -> dict:
    """Migrate v2 fragment (no agentic integrity fields) to v3."""
    run_dict["sidecar_sha256"] = ""
    run_dict["sidecar_path"] = ""
    run_dict["parent_run_id"] = ""
    run_dict["agent_mode"] = ""
    run_dict["sidecar_mode"] = ""
    run_dict["outcome_is_residual"] = False
    run_dict["skill_sha256"] = ""
    run_dict["campaign_id"] = ""
    run_dict["schema_version"] = "3"
    return run_dict


def _migrate_v3(run_dict: dict) -> dict:
    """Migrate v3 fragment to v4 by adding postmortem fields."""
    run_dict["script_sha256"] = ""
    run_dict["postmortem_status"] = "unassigned"
    run_dict["postmortem_override"] = "none"
    run_dict["postmortem_verdict_override"] = "none"
    run_dict["postmortem_author"] = ""
    run_dict["postmortem_path"] = ""
    run_dict["postmortem_hypothesis_status"] = "unassigned"
    run_dict["postmortem_has_anomalies"] = False
    run_dict["postmortem_summary"] = ""
    run_dict["postmortem_asset_links"] = "{}"
    run_dict["schema_version"] = "4"
    return run_dict


def _migrate_v4(run_dict: dict) -> dict:
    """Migrate v4 fragment to v5 by adding manifest and outcome_error fields."""
    run_dict["manifest_sha256"] = ""
    run_dict["manifest_path"] = ""
    run_dict["outcome_error_reason"] = ""
    run_dict["adversarial_check_status"] = ""
    run_dict["schema_version"] = "5"
    return run_dict


def _migrate_v5(run_dict: dict) -> dict:
    """Migrate v5 fragment to v6 — no new run-level fields; version stamp only."""
    run_dict["schema_version"] = "6"
    return run_dict


def _migrate_v6(run_dict: dict) -> dict:
    """Migrate v6 fragment to v7 by adding stage_name field.

    stage_name is an optional field that defaults to None for existing runs.
    Validation (regex + length) is applied at set-time (run capture), not backfill.
    """
    run_dict["stage_name"] = None
    run_dict["schema_version"] = "7"
    return run_dict


def _migrate_v7(run_dict: dict) -> dict:
    """Migrate v7 fragment to v8 by adding claim_discriminates and claim_isolates fields.

    claim_discriminates and claim_isolates are optional fields (JSON array strings)
    that default to None for existing runs.
    """
    run_dict["claim_discriminates"] = None
    run_dict["claim_isolates"] = None
    run_dict["schema_version"] = "8"
    return run_dict


def _migrate_v8(run_dict: dict) -> dict:
    """Migrate v8 fragment to v9 by adding parity_run_type field.

    parity_run_type is an optional field that defaults to None for existing runs.
    """
    run_dict["parity_run_type"] = None
    run_dict["schema_version"] = "9"
    return run_dict


def _migrate_v9(run_dict: dict) -> dict:
    """Migrate v9 fragment to v10 by adding seed, baseline_hpo_trials, and
    baseline_hpo_compute_budget fields (B2-02, AC-16).

    All three are optional and default to None (not 0) for existing runs — a run with
    no recorded seed is a different fact from a run that used seed 0.
    """
    run_dict["seed"] = None
    run_dict["baseline_hpo_trials"] = None
    run_dict["baseline_hpo_compute_budget"] = None
    run_dict["schema_version"] = "10"
    return run_dict


def _migrate_v10(run_dict: dict) -> dict:
    """Migrate v10 fragment to v11 by adding stdout_sha256 field (B2-07, AC-19).

    Optional, defaults to None for existing runs — no captured stdout hash is a
    different fact from an empty-string hash.
    """
    run_dict["stdout_sha256"] = None
    run_dict["schema_version"] = "11"
    return run_dict


def _migrate_v11(run_dict: dict) -> dict:
    """Migrate v11 fragment to v12 by adding component_id and component_sidecar_sha256
    fields (B2-08, AC-8).

    Both optional, default to None for existing runs -- a run predating the xtrax<->bathos
    bridge has no component binding, a different fact from an empty-string binding.
    """
    run_dict["component_id"] = None
    run_dict["component_sidecar_sha256"] = None
    run_dict["schema_version"] = "12"
    return run_dict


def _migrate_v12(run_dict: dict) -> dict:
    """Migrate v12 fragment to v13 by adding differential-preflight and
    dependency-lock-provenance fields (debt #1071).

    All optional, default to None for existing runs -- a run predating the
    [differential] pre-flight gate has no recorded differential status or
    dependency-lock hash, a different fact from an empty-string/zero value.
    """
    run_dict["differential_status"] = None
    run_dict["differential_off_value"] = None
    run_dict["differential_on_value"] = None
    run_dict["differential_effect"] = None
    run_dict["dependency_lock_sha256"] = None
    run_dict["schema_version"] = "13"
    return run_dict


def _migrate_v13(run_dict: dict) -> dict:
    """Migrate v13 fragment to v14 by adding adversarial_check_result.

    Defaults to None, not "passed" -- a run predating adversarial-check EVALUATION never had
    its check evaluated, which is a different fact from having been evaluated and cleared.
    Defaulting to "passed" would retroactively certify every historical run against a gate
    that did not exist when it ran.
    """
    run_dict["adversarial_check_result"] = None
    run_dict["schema_version"] = "14"
    return run_dict


def _migrate_v14(run_dict: dict) -> dict:
    """Migrate v14 fragment to v15 by adding git provenance fields.

    git_dirty_content_id and git_provenance_source default to None -- a run predating the
    myxcel provenance capture feature has no recorded content ID or provenance source,
    which is a different fact from "captured as empty string".
    """
    run_dict["git_dirty_content_id"] = None
    run_dict["git_provenance_source"] = None
    run_dict["schema_version"] = "15"
    return run_dict


def _migrate_v15(run_dict: dict) -> dict:
    """Migrate v15 fragment to v16 by adding metadata/output_metadata cool columns.

    Debt #1940: these fields existed on the Run dataclass but were never written to
    the cool Parquet fragment (Run.to_arrow() silently omitted both), so runs.metadata
    was always "{}" after bth compact regardless of what the script emitted. A v15
    fragment predates that fix and never captured them, so default to the same
    empty-JSON sentinels the Run dataclass itself defaults to -- "{}" and "[]" --
    rather than None, since every pre-v16 run's actual metadata is genuinely
    unrecoverable, not merely unrecorded.
    """
    run_dict["metadata"] = "{}"
    run_dict["output_metadata"] = "[]"
    run_dict["schema_version"] = "16"
    return run_dict


def _migrate_v16(run_dict: dict) -> dict:
    """Migrate v16 fragment to v17 by adding the exploratory-mode run columns.

    epistemic_class, tentative_outcome and agent_session (spec 261015 §3.1) are written at
    run time and are immutable. A v16 fragment predates them, so they default to None:
    the run's class is genuinely unrecorded, not an empty string.
    """
    run_dict["epistemic_class"] = None
    run_dict["tentative_outcome"] = None
    run_dict["agent_session"] = None
    run_dict["schema_version"] = "17"
    return run_dict


def _migrate_v17(run_dict: dict) -> dict:
    """Migrate v17 fragment to v18 by adding dependency_provenance (debt #2946).

    A v17 run predates per-package provenance, so it is None: nothing was recorded,
    which is a different fact from a tracked package recorded as "unknown".
    """
    run_dict["dependency_provenance"] = None
    run_dict["schema_version"] = "18"
    return run_dict


def _migrate_v18(run_dict: dict) -> dict:
    """Migrate v18 fragment to v19 (warm stepback_reviews/stepback_escalations tables).

    Schema v19 introduces warm DuckDB tables for step-back reviews and escalations
    re-derived from cool-tier JSON fragments. No new run-level Parquet columns are
    added; this migration stamps the version upgrade.
    """
    run_dict["schema_version"] = "19"
    return run_dict


def _migrate_v19(run_dict: dict) -> dict:
    """Migrate v19 fragment to v20 by adding nullable toolchain_version_source."""
    run_dict["toolchain_version_source"] = None
    run_dict["schema_version"] = "20"
    return run_dict


def _migrate_v20(run_dict: dict) -> dict:
    """Migrate v20 fragment to v21 by adding the nullable WP12a env-capture columns.

    Null is the honest backfill: a pre-v21 run was never env-captured, so its completeness is
    unknown, not "" or "off".
    """
    for key in _V21_NULLABLE_COLUMNS:
        run_dict.setdefault(key, None)
    run_dict["schema_version"] = "21"
    return run_dict


def _migrate_v21(run_dict: dict) -> dict:
    """Migrate v21 fragment to v22 by adding nullable coverage_run_type (#2677)."""
    run_dict.setdefault("coverage_run_type", None)
    run_dict["schema_version"] = "22"
    return run_dict


_V21_NULLABLE_COLUMNS = (
    "env_blob_sha256",
    "env_completeness",
    "env_blob_inline",
    "input_digests",
    "prereg_status",
    "declaration_blob_sha256",
)


MIGRATIONS["0"] = _migrate_v0
MIGRATIONS["1"] = _migrate_v1
MIGRATIONS["2"] = _migrate_v2
MIGRATIONS["3"] = _migrate_v3
MIGRATIONS["4"] = _migrate_v4
MIGRATIONS["5"] = _migrate_v5
MIGRATIONS["6"] = _migrate_v6
MIGRATIONS["7"] = _migrate_v7
MIGRATIONS["8"] = _migrate_v8
MIGRATIONS["9"] = _migrate_v9
MIGRATIONS["10"] = _migrate_v10
MIGRATIONS["11"] = _migrate_v11
MIGRATIONS["12"] = _migrate_v12
MIGRATIONS["13"] = _migrate_v13
MIGRATIONS["14"] = _migrate_v14
MIGRATIONS["15"] = _migrate_v15
MIGRATIONS["16"] = _migrate_v16
MIGRATIONS["17"] = _migrate_v17
MIGRATIONS["18"] = _migrate_v18
MIGRATIONS["19"] = _migrate_v19
MIGRATIONS["20"] = _migrate_v20
MIGRATIONS["21"] = _migrate_v21


_RUNS_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project_slug TEXT,
    command TEXT,
    argv TEXT[],
    git_hash TEXT,
    git_branch TEXT,
    git_dirty BOOLEAN,
    timestamp TIMESTAMP WITH TIME ZONE,
    duration_s DOUBLE,
    exit_code INTEGER,
    status TEXT,
    output_paths TEXT[],
    tags TEXT[],
    schema_version TEXT,
    slurm_job_id TEXT,
    hostname TEXT,
    metadata TEXT,
    outcome TEXT,
    output_metadata TEXT,
    sidecar_sha256 TEXT,
    sidecar_path TEXT,
    parent_run_id TEXT,
    agent_mode TEXT,
    sidecar_mode TEXT,
    outcome_is_residual BOOLEAN,
    skill_sha256 TEXT,
    campaign_id TEXT,
    script_sha256 TEXT,
    postmortem_status TEXT,
    postmortem_override TEXT,
    postmortem_verdict_override TEXT,
    postmortem_author TEXT,
    postmortem_path TEXT,
    postmortem_hypothesis_status TEXT,
    postmortem_has_anomalies BOOLEAN,
    postmortem_summary TEXT,
    postmortem_asset_links TEXT,
    manifest_sha256 TEXT,
    manifest_path TEXT,
    outcome_error_reason TEXT,
    adversarial_check_status TEXT,
    stage_name TEXT,
    claim_discriminates TEXT,
    claim_isolates TEXT,
    parity_run_type TEXT,
    seed BIGINT,
    baseline_hpo_trials BIGINT,
    baseline_hpo_compute_budget DOUBLE,
    stdout_sha256 TEXT,
    component_id TEXT,
    component_sidecar_sha256 TEXT,
    differential_status TEXT,
    differential_off_value TEXT,
    differential_on_value TEXT,
    differential_effect DOUBLE,
    dependency_lock_sha256 TEXT,
    adversarial_check_result TEXT,
    git_dirty_content_id TEXT,
    git_provenance_source TEXT,
    epistemic_class TEXT,
    tentative_outcome TEXT,
    agent_session TEXT,
    dependency_provenance TEXT,
    env_blob_sha256 TEXT,
    env_completeness TEXT,
    env_blob_inline TEXT,
    input_digests TEXT,
    prereg_status TEXT,
    declaration_blob_sha256 TEXT,
    coverage_run_type TEXT
)
"""

_CAMPAIGNS_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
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
"""

_CAMPAIGN_RUNS_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign_runs (
    campaign_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    evalue REAL CHECK (evalue IS NULL OR evalue > 0),
    seq_position INTEGER,
    PRIMARY KEY (campaign_id, run_id)
)
"""

_AMENDMENTS_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS amendments (
    run_id TEXT NOT NULL,
    amended_at TEXT NOT NULL,
    old_sidecar_sha256 TEXT,
    new_sidecar_sha256 TEXT,
    reason TEXT NOT NULL
)
"""

_CAMPAIGN_EDGES_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign_edges (
    child_campaign_id TEXT NOT NULL,
    parent_campaign_id TEXT NOT NULL,
    PRIMARY KEY (child_campaign_id, parent_campaign_id)
)
"""

_RUN_EDGES_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_edges (
    child_run_id TEXT NOT NULL,
    parent_run_id TEXT NOT NULL,
    PRIMARY KEY (child_run_id, parent_run_id)
)
"""


COMPACTION_THRESHOLD = 50  # Public constant for compaction trigger threshold


def _fragment_count(catalog_dir: Path) -> int:
    """Count cool fragments in catalog directory."""
    runs_dir = catalog_dir / "runs"
    if not runs_dir.exists():
        return 0
    return len(iter_run_fragments(runs_dir))


def should_compact(catalog_dir: Path) -> bool:
    """Return True if fragment count > COMPACTION_THRESHOLD and warm DB missing.

    This indicates the user should run `bth compact` to improve query performance.

    Args:
        catalog_dir: Path to catalog root

    Returns:
        True if compaction is recommended, False otherwise
    """
    if (catalog_dir / "bathos.db").exists():
        return False
    return _fragment_count(catalog_dir) > COMPACTION_THRESHOLD


def _apply_migrations(run: Run) -> Run:
    """Apply schema migrations to a run, chaining through all versions.

    Migrations are applied sequentially: v0→v1→v2→...
    Each migration updates the schema_version field, which determines
    the next migration to apply.
    """
    run_dict = asdict(run)

    # Default v0 fragments (pre-schema_version) to "0"
    current_version = run_dict.get("schema_version") or "0"

    # Chain migrations until we reach the latest version
    while current_version in MIGRATIONS:
        run_dict = MIGRATIONS[current_version](run_dict)
        current_version = run_dict.get("schema_version")

    return Run(**run_dict)


def _open_db(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open bathos.db, detecting corruption at connect and post-connect.

    Raises:
        CorruptDatabaseError: If the file header is unreadable (IOException at
            connect time) or if _schema_meta is inaccessible after a successful
            connect (structural corruption).
    """
    try:
        con = duckdb.connect(str(db_path))
    except duckdb.IOException as exc:
        raise CorruptDatabaseError(
            f"DuckDB could not open {db_path}: {exc}",
            db_path=db_path,
        ) from exc

    # Post-connect structural check: _schema_meta must be accessible in any
    # valid bathos.db that has been through at least one compact().
    if db_path.exists() and db_path.stat().st_size > 0:
        try:
            con.execute("SELECT COUNT(*) FROM _schema_meta").fetchone()
        except Exception as exc:
            con.close()
            raise CorruptDatabaseError(
                f"DuckDB opened {db_path} but _schema_meta is inaccessible: {exc}",
                db_path=db_path,
            ) from exc

    return con


def _ingest_ledger_fragments(con: duckdb.DuckDBPyConnection, catalog_dir: Path) -> int:
    """Re-derive the warm ``trust_ledger`` table from cool-tier ledger fragments.

    S3 (backlog #3491). Mirrors :func:`_ingest_anchor_fragments`, adapted for the
    ledger's append-only semantics: unlike anchors (upsert-on-(path, sha256)),
    every ledger fragment is a distinct, immutable record keyed by its own id, so
    re-ingestion is skip-if-present rather than update-if-present. This is what
    makes ``bathos.trust_ledger.append_ledger_record`` durable across
    ``compact(catalog_dir, force_rebuild=True)``: the cool ``ledger/`` fragments are
    never touched by force_rebuild (only ``bathos.db`` is deleted), and this step
    runs on every compact, including the rebuild itself.

    No-op if ``<catalog_dir>/ledger/`` does not exist — catalogs that never
    graduate anything pay zero cost here.

    Returns the number of fragment records ingested (post skip-if-present).
    """
    from bathos.trust_ledger import _LEDGER_TABLE_SCHEMA, read_ledger_fragments

    records = read_ledger_fragments(catalog_dir)
    if not records:
        return 0

    con.execute(_LEDGER_TABLE_SCHEMA)
    ingested = 0
    for record in records:
        existing = con.execute("SELECT id FROM trust_ledger WHERE id = ?", [record.id]).fetchone()
        if existing:
            continue
        con.execute(
            "INSERT INTO trust_ledger "
            "(id, run_id, output_path, content_hash, from_state, to_state, "
            "attestation_ref, amended_at, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                record.id,
                record.run_id,
                record.output_path,
                record.content_hash,
                record.from_state,
                record.to_state,
                record.attestation_ref,
                record.amended_at,
                record.reason,
            ],
        )
        ingested += 1
    return ingested


def _ingest_blast_radius_fragments(con: duckdb.DuckDBPyConnection, catalog_dir: Path) -> int:
    """Re-derive the warm `blast_radius_ledger` table from cool-tier fragments.

    Backlog #4551. Mirrors :func:`_ingest_ledger_fragments` exactly, adapted for
    the blast-radius ledger's composite (entity_type, entity_id) key instead of
    content_hash -- same append-only, skip-if-present-by-own-id semantics.

    No-op if `<catalog_dir>/blast_radius/` does not exist. Returns the number of
    fragment records ingested (post skip-if-present).
    """
    from bathos.blast_radius import _LEDGER_TABLE_SCHEMA as _BLAST_RADIUS_TABLE_SCHEMA
    from bathos.blast_radius import read_ledger_fragments as read_blast_radius_fragments

    records = read_blast_radius_fragments(catalog_dir)
    if not records:
        return 0

    con.execute(_BLAST_RADIUS_TABLE_SCHEMA)
    # Phase 2a (#4552): matched_clauses/shadow_verdict were added after some catalogs may
    # already have a Phase-1-era blast_radius_ledger table (CREATE TABLE IF NOT EXISTS above
    # is a no-op against an existing table, so it won't add these) -- same additive
    # ALTER TABLE ADD COLUMN IF NOT EXISTS pattern used for campaigns/campaign_runs elsewhere
    # in this function.
    for _alter_sql in [
        "ALTER TABLE blast_radius_ledger ADD COLUMN IF NOT EXISTS matched_clauses TEXT",
        "ALTER TABLE blast_radius_ledger ADD COLUMN IF NOT EXISTS shadow_verdict TEXT",
    ]:
        with contextlib.suppress(Exception):
            con.execute(_alter_sql)
    ingested = 0
    for record in records:
        existing = con.execute(
            "SELECT id FROM blast_radius_ledger WHERE id = ?", [record.id]
        ).fetchone()
        if existing:
            continue
        con.execute(
            "INSERT INTO blast_radius_ledger "
            "(id, entity_type, entity_id, from_state, to_state, anchor_kind, anchor_value, "
            "matched_files, matched_clauses, shadow_verdict, match_reason, reason, amended_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                record.id,
                record.entity_type,
                record.entity_id,
                record.from_state,
                record.to_state,
                record.anchor_kind,
                record.anchor_value,
                record.matched_files,
                record.matched_clauses,
                record.shadow_verdict,
                record.match_reason,
                record.reason,
                record.amended_at,
            ],
        )
        ingested += 1
    return ingested


def _ingest_archived_item_fragments(con: duckdb.DuckDBPyConnection, catalog_dir: Path) -> int:
    """Re-derive the warm ``archived_items`` table from cool-tier fragments.

    Mirrors :func:`_ingest_ledger_fragments` exactly, adapted for the archive ledger's
    append-only (archived -> possibly-later-restored) semantics: every fragment is a
    distinct, immutable record keyed by its own ``record_id``, so re-ingestion is
    skip-if-present. No-op if ``<catalog_dir>/archived_items/`` does not exist -- projects
    that never archive anything pay zero cost here.

    Returns the number of fragment records ingested (post skip-if-present).
    """
    from bathos.archived_items import (
        _ARCHIVED_COLUMNS,
        _ensure_table_schema,
        _record_to_warm_values,
        read_archived_item_fragments,
    )

    records = read_archived_item_fragments(catalog_dir)
    if not records:
        return 0

    _ensure_table_schema(con)
    cols_sql = ", ".join(_ARCHIVED_COLUMNS)
    placeholders = ", ".join("?" for _ in _ARCHIVED_COLUMNS)
    ingested = 0
    for record in records:
        existing = con.execute(
            "SELECT record_id FROM archived_items WHERE record_id = ?", [record.record_id]
        ).fetchone()
        if existing:
            continue
        con.execute(
            f"INSERT INTO archived_items ({cols_sql}) VALUES ({placeholders})",  # noqa: S608
            _record_to_warm_values(record),
        )
        ingested += 1
    return ingested


def _ingest_anchor_fragments(con: duckdb.DuckDBPyConnection, catalog_dir: Path) -> int:
    """Re-derive the warm ``sidecar_anchors`` table from cool-tier anchor fragments.

    DE-RISK SPIKE (gate 2b-A, #3485, branch figure-eda-2bA-durability-spike — NOT on
    main, NOT merged). Mirrors the runs-ingest loop in :func:`compact` exactly: reads
    every immutable fragment under ``<catalog_dir>/anchors/`` (written by
    ``bathos.anchor.write_anchor_fragment`` / ``DurableAnchorStore``) and upserts each
    into the warm ``sidecar_anchors`` table, keyed on the same ``(path, sha256)``
    identity ``CatalogAnchorStore`` uses. This is what makes anchors written through
    ``DurableAnchorStore`` survive ``compact(catalog_dir, force_rebuild=True)``: the
    cool fragments are never touched by force_rebuild (only ``bathos.db`` is deleted),
    and this step runs on every compact — including the rebuild itself, since
    force_rebuild deletes then falls through to the normal compact body.

    No-op (imports nothing, touches nothing) if ``<catalog_dir>/anchors/`` does not
    exist — anchors are an optional, additive feature; catalogs that never anchor
    anything pay zero cost here.

    Returns the number of fragment-derived records ingested (post latest-wins fold).
    """
    from bathos.anchor import _ANCHORS_TABLE_SCHEMA, read_anchor_fragments

    records = read_anchor_fragments(catalog_dir)
    if not records:
        return 0

    con.execute(_ANCHORS_TABLE_SCHEMA)
    for record in records:
        existing = con.execute(
            "SELECT id FROM sidecar_anchors WHERE path = ? AND sha256 = ?",
            [record.path, record.sha256],
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE sidecar_anchors SET kind = ?, label = ?, content_hash = ?, "
                "campaign_id = ?, anchored_at = ? WHERE id = ?",
                [
                    record.kind,
                    record.label,
                    record.content_hash,
                    record.campaign_id,
                    record.anchored_at,
                    existing[0],
                ],
            )
        else:
            import uuid as _uuid

            con.execute(
                "INSERT INTO sidecar_anchors "
                "(id, path, sha256, kind, label, content_hash, campaign_id, anchored_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    str(_uuid.uuid4()),
                    record.path,
                    record.sha256,
                    record.kind,
                    record.label,
                    record.content_hash,
                    record.campaign_id,
                    record.anchored_at,
                ],
            )
    return len(records)


def _ingest_stepback_fragments(
    con: duckdb.DuckDBPyConnection, catalog_dir: Path
) -> tuple[int, int]:
    """Re-derive warm stepback_reviews and stepback_escalations from cool fragments.

    Spec 261027 Section 8.2 & 8.3.
    """
    from bathos.stepback.catalog import ingest_stepback_fragments

    return ingest_stepback_fragments(con, catalog_dir)


def _compact_log_mode(
    catalog_dir: Path,
    force_rebuild: bool,
    start_time: float,
    *,
    rebuild_index: bool = False,
    allow_data_loss: bool = False,
    lock_timeout_s: float | None = 30.0,
) -> CompactResult:
    """`bth compact` after cutover: fold new log events into `index.db`.

    The legacy cool->warm path must not run here: it would create an empty
    `bathos.db` beside the frozen one and make rollback ambiguous.
    """
    from bathos.runlog.ingest import rebuild_index as _rebuild_index
    from bathos.runlog.ingest import run_ingest

    if force_rebuild and not rebuild_index:
        raise ValueError(
            "force_rebuild is not supported in log mode (bathos.db is frozen). "
            "Do NOT delete index.db directly: deleting it loses cross-project, "
            "imported, and import-staging segments if they are not all in current "
            "discovery scope. Use `bth compact --rebuild-index` (which verifies "
            "run/event counts against the existing index.db before swapping)."
        )
    if rebuild_index:
        report = _rebuild_index(
            catalog_dir,
            allow_data_loss=allow_data_loss,
            lock_timeout_s=lock_timeout_s,
        )
    else:
        report = run_ingest(catalog_dir)
    return CompactResult(
        ingested=report.new_events,
        skipped=report.skipped_existing,
        duration_s=time.time() - start_time,
        refreshed=report.entities_refolded,
        log_mode=True,
        ingest_ran=report.ran,
        quarantined=report.quarantined,
    )


def compact_lock_path(catalog_dir: Path) -> Path:
    """Return the advisory flock file path for legacy warm-tier compaction."""
    return catalog_dir / "compact.lock"


@contextlib.contextmanager
def _compact_lock(catalog_dir: Path, *, timeout_s: float | None = 30.0) -> Iterator[None]:
    """Serialize legacy warm-tier compaction across processes via `fcntl.flock`."""
    lock_path = compact_lock_path(catalog_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if timeout_s is None:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    break
                except OSError as exc:
                    if exc.errno != errno.EINTR:
                        raise
        else:
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= deadline:
                        raise CompactionLockedError(
                            f"compact() could not acquire advisory lock {lock_path} "
                            f"within {timeout_s:g}s; another compaction is active"
                        ) from None
                    time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def compact(
    catalog_dir: Path,
    force_rebuild: bool = False,
    *,
    rebuild_index: bool = False,
    allow_data_loss: bool = False,
    lock_timeout_s: float | None = 30.0,
) -> CompactResult:
    """Ingest all cool fragments into bathos.db DuckDB database.

    - Snapshots file list at start (ignores fragments written after snapshot)
    - Inserts new runs into DuckDB `runs` table; skips any runs already present (keyed on `id`)
    - Tracks warm-tier schema version in `_schema_meta` table
    - Does NOT remove cool fragments after ingest (safe default)

    Args:
        catalog_dir: Path to catalog root (contains runs/ and bathos.db target)
        force_rebuild: If True, remove existing bathos.db before compacting (for recovery from corruption)
        rebuild_index: In log mode, rebuild index.db from discovered logs with count verification.
        allow_data_loss: Allow index.db rebuild even if run/event counts decrease.
        lock_timeout_s: Seconds to wait for the advisory compaction lock before
            raising `CompactionLockedError` (`None` waits indefinitely).

    Returns:
        CompactResult with ingested count, skipped count, and duration
    """
    start_time = time.time()

    from bathos.runlog.mode import is_log_mode

    if is_log_mode(catalog_dir):
        return _compact_log_mode(
            catalog_dir,
            force_rebuild,
            start_time,
            rebuild_index=rebuild_index,
            allow_data_loss=allow_data_loss,
            lock_timeout_s=lock_timeout_s,
        )
    if rebuild_index:
        raise ValueError("rebuild_index is only supported in log mode")

    with _compact_lock(catalog_dir, timeout_s=lock_timeout_s):
        # Count cool files at start for telemetry
        cool_files = _fragment_count(catalog_dir)

        # Read all runs from cool fragments (read_runs_report snapshots the file list
        # internally). A corrupt/unreadable fragment is skipped and reported here rather
        # than aborting compact for every project (260827_bathos-catalog-robustness).
        cool_runs, corrupt_fragments = read_runs_report(catalog_dir)

        # Parse all postmortems in workspace (live fs_root; worktree-aware, spec 260611)
        from bathos.postmortem import parse_postmortem
        from bathos.workspace import resolve_workspace

        postmortem_map = {}
        workspace_root = resolve_workspace().fs_root

        if workspace_root.exists():
            # Boundary-aware walk (backlog #4233): a bare rglob crossed into vendored
            # submodules and nested .claude/worktrees/ checkouts. Because this map is
            # keyed by run_id and feeds verdict_override into the run's recorded
            # outcome below, a stale copy did not merely duplicate a warning -- it
            # could silently rewrite a result.
            for pm_file in iter_project_files(
                workspace_root, ".bth.postmortem.toml", event_name="compact.boundary_pruned"
            ):
                try:
                    pm = parse_postmortem(pm_file)
                    # Drafts are unfinished by definition and must not reach the map:
                    # verdict_override from a half-written postmortem would overwrite the
                    # run's outcome. Campaign-scoped postmortems have run_id == "" and
                    # would all collide on that key, silently overwriting one another.
                    if pm.status == "draft" or not pm.run_id:
                        continue
                    rel_path = str(pm_file.relative_to(workspace_root))
                    postmortem_map[pm.run_id] = (pm, rel_path)
                except Exception as e:
                    logger.warning(f"Skipping postmortem parse: {pm_file}: {e}")

        # Get warm-tier row count before compaction (if DB exists)
        warm_rows_before = 0
        db_path = catalog_dir / "bathos.db"
        if db_path.exists() and force_rebuild:
            _backup_warm_db(db_path)
            db_path.unlink()
        if db_path.exists():
            temp_con = duckdb.connect(str(db_path), read_only=True)
            try:
                count_row = temp_con.execute("SELECT COUNT(*) FROM runs").fetchone()
                warm_rows_before = count_row[0] if count_row is not None else 0
            except Exception:
                warm_rows_before = 0
            finally:
                temp_con.close()

        # Emit compact start event
        event("catalog.compact_start", cool_files=cool_files, warm_rows_before=warm_rows_before)

        # Open DuckDB connection (time the connect call to detect lock waits)
        t_connect = time.monotonic()
        try:
            con = duckdb.connect(str(db_path))
        except _WARM_INDEX_ERRORS as exc:
            # e.g. WAL replay hitting a stale index at open time (debt #2010)
            warm_error = _warm_index_error(exc, db_path)
            raise warm_error from exc
        try:
            waited_ms = (time.monotonic() - t_connect) * 1000
            if waited_ms > 500:
                event("catalog.duckdb_lock_wait", waited_ms=int(waited_ms), db_path=str(db_path))

            # Initialize schema meta table if it doesn't exist
            con.execute(
                "CREATE TABLE IF NOT EXISTS _schema_meta (key TEXT PRIMARY KEY, value TEXT)"
            )

            # Initialize schema migrations audit table if it doesn't exist
            con.execute("""
                CREATE TABLE IF NOT EXISTS _schema_migrations (
                    warm_version TEXT NOT NULL,
                    migrated_at TIMESTAMPTZ DEFAULT now(),
                    notes TEXT
                )
            """)

            # Initialize runs table if it doesn't exist
            con.execute(_RUNS_TABLE_SCHEMA)

            # Idempotent column additions for columns added after the initial schema.
            # CREATE TABLE IF NOT EXISTS is a no-op on existing tables, so pre-existing
            # warm catalogs need explicit ALTER TABLE to gain newer columns.
            for _runs_alter_sql in [
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS manifest_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS manifest_path TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS outcome_error_reason TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS adversarial_check_status TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS stage_name TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS claim_discriminates TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS claim_isolates TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS parity_run_type TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS seed BIGINT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS baseline_hpo_trials BIGINT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS baseline_hpo_compute_budget DOUBLE",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS stdout_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS component_id TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS component_sidecar_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS differential_status TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS differential_off_value TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS differential_on_value TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS differential_effect DOUBLE",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS env_blob_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS env_completeness TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS env_blob_inline TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS input_digests TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS prereg_status TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS declaration_blob_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS coverage_run_type TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS dependency_lock_sha256 TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS adversarial_check_result TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS git_dirty_content_id TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS git_provenance_source TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS epistemic_class TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS tentative_outcome TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS agent_session TEXT",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS dependency_provenance TEXT",
            ]:
                with contextlib.suppress(Exception):
                    con.execute(_runs_alter_sql)

            # Initialize campaign tables if they don't exist
            con.execute(_CAMPAIGNS_TABLE_SCHEMA)
            con.execute(_CAMPAIGN_RUNS_TABLE_SCHEMA)
            con.execute(_AMENDMENTS_TABLE_SCHEMA)
            con.execute(_CAMPAIGN_EDGES_TABLE_SCHEMA)
            con.execute(_RUN_EDGES_TABLE_SCHEMA)

            # Idempotent column additions for POPPER (handles existing warm DBs)
            for _alter_sql in [
                "ALTER TABLE campaign_runs ADD COLUMN IF NOT EXISTS evalue REAL",
                "ALTER TABLE campaign_runs ADD COLUMN IF NOT EXISTS seq_position INTEGER",
                "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS stopping_threshold REAL",
                "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS claim_path TEXT",
                "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS claim_sha256 TEXT",
                "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS claim_mode TEXT",
                "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS negative_check TEXT",
            ]:
                with contextlib.suppress(Exception):
                    con.execute(_alter_sql)

            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_campaigns_mode_status ON campaigns (mode, status)"
            )

            # DE-RISK SPIKE (gate 2b-A, #3485, branch figure-eda-2bA-durability-spike — NOT
            # on main): re-derive sidecar_anchors from cool-tier anchor fragments, same as
            # runs are re-derived from cool_runs below. This runs unconditionally (cheap
            # no-op if no anchors/ fragments exist) so it also fires on force_rebuild.
            _ingest_anchor_fragments(con, catalog_dir)

            # S3 (backlog #3491): re-derive trust_ledger from cool-tier ledger fragments,
            # same pattern as anchors above. Unconditional, cheap no-op if no ledger/
            # fragments exist, fires on force_rebuild too.
            _ingest_ledger_fragments(con, catalog_dir)

            # Backlog #4551: re-derive blast_radius_ledger from cool-tier fragments,
            # same pattern as trust_ledger above. Unconditional, cheap no-op if no
            # blast_radius/ fragments exist, fires on force_rebuild too.
            _ingest_blast_radius_fragments(con, catalog_dir)

            # Artifact archival: re-derive archived_items from cool-tier fragments, same
            # pattern as trust_ledger above. Unconditional, cheap no-op if no
            # archived_items/ fragments exist, fires on force_rebuild too.
            _ingest_archived_item_fragments(con, catalog_dir)

            # Step-back reviews & escalations (spec 261027 Section 8.2/8.3): re-derive
            # stepback_reviews and stepback_escalations from cool-tier fragments.
            _ingest_stepback_fragments(con, catalog_dir)

            # Track ingested and skipped counts
            ingested = 0
            skipped = 0
            refreshed_count = 0

            # Load the lifecycle columns of every warm run once (instead of one SELECT per
            # cool run); doubles as the existence check and the refresh baseline.
            existing_rows: dict[str, tuple] = {
                row[0]: row[1:]
                for row in con.execute(
                    "SELECT id, status, exit_code, duration_s, outcome, outcome_error_reason, "
                    "metadata, postmortem_verdict_override, "
                    + ", ".join(_REFRESH_FINISH_COLS)
                    + " FROM runs"
                ).fetchall()
            }

            # Ingest each run
            for run in cool_runs:
                existing = existing_rows.get(run.id)

                if existing is not None:
                    skipped += 1

                    # Refresh the lifecycle columns (debt #2689 / #1647). A cool fragment is
                    # rewritten when a run finishes (running -> completed/failed), but the
                    # row was only ever INSERTed, so warm stayed 'running' forever.
                    pm_entry = postmortem_map.get(run.id)
                    warm_override = existing[6]
                    if pm_entry is not None and pm_entry[0].verdict_override != "none":
                        # The postmortem block below pins outcome to the override; compare
                        # against that so an overridden run is not "refreshed" every compact.
                        cool_outcome = pm_entry[0].verdict_override
                    elif pm_entry is None and warm_override not in (None, "", "none"):
                        # The override lives only in warm. postmortem_map covers the current
                        # workspace alone, so a compact run from another project (or a checkout
                        # lacking the postmortem file) must not revert the recorded verdict.
                        cool_outcome = existing[3]
                    else:
                        cool_outcome = run.outcome or None
                    # Observation runs: the override (pinned above) belongs in tentative_outcome, so
                    # the compared outcome is the cool one and the tentative slot carries the override.
                    tentative_idx = 7 + _REFRESH_FINISH_COLS.index("tentative_outcome")
                    cool_tentative = run.tentative_outcome or None
                    if run.epistemic_class in _OBSERVATION_CLASSES:
                        if pm_entry is not None and pm_entry[0].verdict_override != "none":
                            cool_tentative = pm_entry[0].verdict_override
                        elif pm_entry is None and warm_override not in (None, "", "none"):
                            cool_tentative = existing[tentative_idx] or None
                        cool_outcome = run.outcome or None
                    # metadata: cool wins, but `reaped` is warm-only (merged in by reap.py
                    # after a rebuild) and must survive.
                    cool_metadata = run.metadata or "{}"
                    if (
                        cool_metadata.strip() in ("", "{}")
                        and (existing[5] or "{}").strip() != "{}"
                    ):
                        # An empty cool metadata never replaces real warm metadata: `bth repair`
                        # re-exports warm-only runs to cool without metadata.
                        cool_metadata = existing[5]
                    try:
                        warm_meta = json.loads(existing[5] or "{}")
                        if isinstance(warm_meta, dict) and "reaped" in warm_meta:
                            cool_meta = json.loads(cool_metadata)
                            if isinstance(cool_meta, dict) and "reaped" not in cool_meta:
                                cool_meta["reaped"] = warm_meta["reaped"]
                                cool_metadata = json.dumps(cool_meta)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass
                    fresh_state = (
                        run.status,
                        run.exit_code,
                        run.duration_s,
                        cool_outcome,
                        run.outcome_error_reason or None,
                        cool_metadata,
                        # Finish-time columns the runner also rewrites (runner.py finalize).
                        *(
                            cool_tentative
                            if col == "tentative_outcome"
                            else _cool_finish_value(run, col)
                            for col in _REFRESH_FINISH_COLS
                        ),
                    )
                    # Normalise "" to None for outcome: the postmortem block writes "" for
                    # a run with no sidecar outcome, which must not count as a change.
                    warm_state = (
                        *existing[:3],
                        existing[3] or None,
                        *existing[4:6],
                        *(
                            _warm_finish_value(c, v)
                            for c, v in zip(_REFRESH_FINISH_COLS, existing[7:])
                        ),
                    )
                    if warm_state != fresh_state:
                        set_cols = [
                            "status", "exit_code", "duration_s", "outcome",
                            "outcome_error_reason", "metadata", *_REFRESH_FINISH_COLS,
                        ]  # fmt: skip
                        con.execute(
                            "UPDATE runs SET "
                            + ", ".join(f"{c} = ?" for c in set_cols)
                            + " WHERE id = ?",
                            [*fresh_state, run.id],
                        )
                        refreshed_count += 1

                    # Refresh output_metadata on every compact so the catalog reflects
                    # the current filesystem state (Debt #71). Re-stat is cheap; we only
                    # re-hash files whose mtime changed since the stored snapshot.
                    if run.output_paths:
                        stored_row = con.execute(
                            "SELECT output_metadata FROM runs WHERE id = ?", [run.id]
                        ).fetchone()
                        stored_json = stored_row[0] if stored_row else "[]"
                        try:
                            stored_meta = {m["path"]: m for m in json.loads(stored_json or "[]")}
                        except (json.JSONDecodeError, TypeError, KeyError):
                            stored_meta = {}

                        try:
                            at_end = {m["path"]: m for m in json.loads(run.output_metadata or "[]")}
                        except (json.JSONDecodeError, TypeError, KeyError):
                            at_end = {}

                        refreshed = []
                        for output_path in run.output_paths:
                            prev = stored_meta.get(output_path, {})
                            fresh = _collect_output_metadata(output_path)
                            # Re-use stored sha256 if mtime unchanged (skip expensive rehash)
                            if (
                                fresh.get("status") == "present"
                                and prev.get("status") == "present"
                                and fresh.get("mtime_unix") == prev.get("mtime_unix")
                                and prev.get("sha256") is not None
                            ):
                                fresh["sha256"] = prev["sha256"]
                            refreshed.append(
                                with_run_end(
                                    with_run_end({"path": output_path, **fresh}, prev),
                                    at_end.get(output_path),
                                )
                            )

                        con.execute(
                            "UPDATE runs SET output_metadata = ? WHERE id = ?",
                            [json.dumps(refreshed), run.id],
                        )

                    con.execute(
                        """
                        UPDATE runs SET
                          claim_discriminates = COALESCE(?, claim_discriminates),
                          claim_isolates = COALESCE(?, claim_isolates),
                          parity_run_type = COALESCE(?, parity_run_type),
                          dependency_provenance = COALESCE(?, dependency_provenance),
                          env_blob_sha256 = COALESCE(?, env_blob_sha256),
                          env_completeness = COALESCE(?, env_completeness),
                          env_blob_inline = COALESCE(?, env_blob_inline),
                          input_digests = COALESCE(?, input_digests),
                          prereg_status = COALESCE(?, prereg_status),
                          declaration_blob_sha256 = COALESCE(?, declaration_blob_sha256),
                          coverage_run_type = COALESCE(?, coverage_run_type)
                        WHERE id = ?
                        """,
                        [
                            run.claim_discriminates,
                            run.claim_isolates,
                            run.parity_run_type,
                            # A row first ingested by a pre-v18 bathos has NULL here even though
                            # the fragment carries it (debt #2946 review).
                            run.dependency_provenance,
                            # v21 (WP12a): env capture and WP19 columns, same COALESCE rule.
                            run.env_blob_sha256,
                            run.env_completeness,
                            run.env_blob_inline,
                            run.input_digests,
                            run.prereg_status,
                            run.declaration_blob_sha256,
                            run.coverage_run_type,
                            run.id,
                        ],
                    )

                    if run.id in postmortem_map:
                        pm, rel_path = postmortem_map[run.id]
                        postmortem_verdict_override = pm.verdict_override
                        postmortem_has_anomalies = any(
                            v and str(v).lower() != "none"
                            for v in getattr(pm, "anomalies", {}).values()
                        )

                        outcome_row = con.execute(
                            "SELECT outcome FROM runs WHERE id = ?", [run.id]
                        ).fetchone()
                        curr_outcome = (outcome_row[0] if outcome_row is not None else None) or ""
                        outcome = (
                            postmortem_verdict_override
                            if postmortem_verdict_override != "none"
                            else curr_outcome
                        )
                        if run.epistemic_class in _OBSERVATION_CLASSES:
                            # Spec 261015 §3.2: the override is a tentative label; outcome stays.
                            outcome = curr_outcome
                            if postmortem_verdict_override != "none":
                                con.execute(
                                    "UPDATE runs SET tentative_outcome = ? WHERE id = ?",
                                    [postmortem_verdict_override, run.id],
                                )

                        con.execute(
                            """
                            UPDATE runs SET
                                outcome = ?,
                                postmortem_status = ?,
                                postmortem_override = ?,
                                postmortem_verdict_override = ?,
                                postmortem_author = ?,
                                postmortem_path = ?,
                                postmortem_hypothesis_status = ?,
                                postmortem_has_anomalies = ?,
                                postmortem_summary = ?,
                                postmortem_asset_links = ?
                            WHERE id = ?
                            """,
                            [
                                outcome,
                                pm.status,
                                pm.verdict_override,
                                pm.verdict_override,
                                pm.author,
                                rel_path,
                                pm.hypothesis_status,
                                postmortem_has_anomalies,
                                pm.summary,
                                json.dumps(pm.asset_links),
                                run.id,
                            ],
                        )
                    continue

                # Apply migrations if needed
                run = _apply_migrations(run)

                # Apply postmortem updates to run object if present
                if run.id in postmortem_map:
                    pm, rel_path = postmortem_map[run.id]
                    run.postmortem_status = pm.status
                    run.postmortem_override = pm.verdict_override
                    run.postmortem_verdict_override = pm.verdict_override
                    run.postmortem_author = pm.author
                    run.postmortem_path = rel_path
                    run.postmortem_hypothesis_status = pm.hypothesis_status
                    run.postmortem_has_anomalies = any(
                        v and str(v).lower() != "none"
                        for v in getattr(pm, "anomalies", {}).values()
                    )
                    run.postmortem_summary = pm.summary
                    run.postmortem_asset_links = json.dumps(pm.asset_links)
                    if pm.verdict_override != "none":
                        # Spec §3.2: exploratory/calibrating runs record an observation, so an
                        # override is a tentative label only and never replaces outcome.
                        if run.epistemic_class in ("exploratory", "calibrating"):
                            run.tentative_outcome = pm.verdict_override
                        else:
                            run.outcome = pm.verdict_override

                # Collect output metadata
                output_metadata = []
                if run.output_paths:
                    try:
                        at_end = {m["path"]: m for m in json.loads(run.output_metadata or "[]")}
                    except (json.JSONDecodeError, TypeError, KeyError):
                        at_end = {}
                    for output_path in run.output_paths:
                        meta = _collect_output_metadata(output_path)
                        output_metadata.append(
                            with_run_end({"path": output_path, **meta}, at_end.get(output_path))
                        )

                # Serialize metadata to JSON
                output_metadata_json = json.dumps(output_metadata) if output_metadata else "[]"

                # Insert into DuckDB
                con.execute(
                    """
                    INSERT INTO runs (
                        id, project_slug, command, argv, git_hash, git_branch,
                        git_dirty, timestamp, duration_s, exit_code, status,
                        output_paths, tags, schema_version, slurm_job_id, hostname, metadata, outcome, output_metadata,
                        sidecar_sha256, sidecar_path, parent_run_id, agent_mode, sidecar_mode, outcome_is_residual, skill_sha256, campaign_id,
                        script_sha256, postmortem_status, postmortem_override, postmortem_verdict_override, postmortem_author, postmortem_path,
                        postmortem_hypothesis_status, postmortem_has_anomalies, postmortem_summary, postmortem_asset_links, stage_name,
                        claim_discriminates, claim_isolates, parity_run_type, seed, baseline_hpo_trials, baseline_hpo_compute_budget,
                        stdout_sha256, component_id, component_sidecar_sha256,
                        differential_status, differential_off_value, differential_on_value, differential_effect, dependency_lock_sha256,
                        adversarial_check_result, git_dirty_content_id, git_provenance_source,
                        outcome_error_reason,
                        epistemic_class, tentative_outcome, agent_session, dependency_provenance,
                        env_blob_sha256, env_completeness, env_blob_inline, input_digests,
                        prereg_status, declaration_blob_sha256, coverage_run_type
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        run.id,
                        run.project_slug,
                        run.command,
                        run.argv,
                        run.git_hash,
                        run.git_branch,
                        run.git_dirty,
                        run.timestamp,
                        run.duration_s,
                        run.exit_code,
                        run.status,
                        run.output_paths,
                        run.tags,
                        run.schema_version,
                        run.slurm_job_id,
                        run.hostname,
                        run.metadata,
                        run.outcome or None,  # preserve evaluated outcome label from cool fragment
                        output_metadata_json,
                        run.sidecar_sha256,
                        run.sidecar_path,
                        run.parent_run_id,
                        run.agent_mode,
                        run.sidecar_mode,
                        run.outcome_is_residual,
                        run.skill_sha256,
                        run.campaign_id,
                        run.script_sha256,
                        run.postmortem_status,
                        run.postmortem_override,
                        run.postmortem_verdict_override,
                        run.postmortem_author,
                        run.postmortem_path,
                        run.postmortem_hypothesis_status,
                        run.postmortem_has_anomalies,
                        run.postmortem_summary,
                        run.postmortem_asset_links,
                        run.stage_name,
                        run.claim_discriminates,
                        run.claim_isolates,
                        run.parity_run_type,
                        run.seed,
                        run.baseline_hpo_trials,
                        run.baseline_hpo_compute_budget,
                        run.stdout_sha256,
                        run.component_id,
                        run.component_sidecar_sha256,
                        run.differential_status,
                        run.differential_off_value,
                        run.differential_on_value,
                        run.differential_effect,
                        run.dependency_lock_sha256,
                        run.adversarial_check_result,
                        run.git_dirty_content_id,
                        run.git_provenance_source,
                        # Debt #1942: outcome_error_reason is produced in runner.py (exit-code
                        # guard + evaluate_outcome/adversarial-check error payloads) and already
                        # round-trips through the cool fragment (schema.py to_arrow/from_arrow_row,
                        # since v5), but this INSERT never carried it into the warm `runs` table
                        # even though the column exists (ALTER TABLE above) -- so every run with
                        # outcome="error" had a NULL warm outcome_error_reason. Least invasive fix:
                        # add the one missing column/value pair here rather than restructure the
                        # insert.
                        run.outcome_error_reason or None,
                        run.epistemic_class,
                        run.tentative_outcome,
                        run.agent_session,
                        run.dependency_provenance,
                        # v21 (WP12a): env capture and WP19 columns.
                        run.env_blob_sha256,
                        run.env_completeness,
                        run.env_blob_inline,
                        run.input_digests,
                        run.prereg_status,
                        run.declaration_blob_sha256,
                        run.coverage_run_type,
                    ],
                )

                ingested += 1
                existing_rows[run.id] = (
                    run.status,
                    run.exit_code,
                    run.duration_s,
                    run.outcome or None,
                    run.outcome_error_reason or None,
                    run.metadata,
                )

            from bathos.campaigns import ingest_cool_campaigns

            ingest_cool_campaigns(con, catalog_dir)

            from bathos.campaigns import CampaignError, link_cool_runs_to_campaigns

            try:
                link_cool_runs_to_campaigns(con, cool_runs, catalog_dir=catalog_dir)
            except CampaignError as e:
                logger.warning("sequential threshold mismatch during compact: %s", e)

            # Update schema_meta table
            con.execute(
                "INSERT OR REPLACE INTO _schema_meta (key, value) VALUES (?, ?)",
                ["warm_version", CURRENT_SCHEMA_VERSION],
            )

            # Record migration in audit table
            con.execute(
                "INSERT INTO _schema_migrations (warm_version, notes) VALUES (?, ?)",
                [CURRENT_SCHEMA_VERSION, "compact"],
            )

        except _WARM_INDEX_ERRORS as exc:
            warm_error = _warm_index_error(exc, db_path)
            raise warm_error from exc
        finally:
            con.close()

        duration_s = time.time() - start_time
        duration_ms = duration_s * 1000

        # Get final warm-tier row count for telemetry
        warm_rows_after = 0
        try:
            temp_con = duckdb.connect(str(db_path), read_only=True)
            try:
                after_row = temp_con.execute("SELECT COUNT(*) FROM runs").fetchone()
                warm_rows_after = after_row[0] if after_row is not None else 0
            finally:
                temp_con.close()
        except Exception:
            warm_rows_after = 0

        # Emit compact end event
        event(
            "catalog.compact_end",
            cool_files=cool_files,
            warm_rows_before=warm_rows_before,
            warm_rows_after=warm_rows_after,
            duration_ms=int(duration_ms),
        )

        return CompactResult(
            ingested=ingested,
            skipped=skipped,
            duration_s=duration_s,
            corrupt_fragments=corrupt_fragments,
            refreshed=refreshed_count,
        )
