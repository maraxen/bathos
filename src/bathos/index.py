"""`~/.bth/catalog/index.db` schema and the read API (spec "Index ingest
(generation swap)" and "Reads (G3)").

This is the module the spec names `bathos.index` (AC-18): the one flag-gated
read entry point (`connect_read`) plus the legacy-database opener
(`connect_legacy`). Everything else in `src/bathos/` that needs to read a
catalog database goes through one of these two functions; the only other
exemption is the ingest path itself (`bathos.runlog.ingest`), which writes
`index.db` directly.

`bathos.runlog.index` re-exports this module unchanged (a small number of
pre-existing call sites -- `bathos.runlog.ingest` and a few runlog tests --
import it from there); this file is the implementation's real home so a
fresh reader lands on the name the spec uses.

This module owns the disposable index's DuckDB schema (`events`,
`quarantine`, `ingest_watermarks`, and the folded `runs` table) plus
`connect_read()`, the one flag-gated entry point for queries.

Scope (delivery step 3, wave a): only the `runs` fold is materialized.
Campaign/edge/anchor/ledger tables (the spec's other "Authoritative writes"
entities) are not created here -- a later wave adds them alongside their own
fold functions. `connect_read()`'s flag-on branch is therefore a MINIMAL
stand-in for the spec's per-table read views: it attaches the on-disk
`index.db` read-only and exposes its tables directly, rather than the full
"enumerate roots afresh, re-fold the unindexed delta, UNION ALL over a view"
mechanism the spec describes for zero-latency reads (AC-3). Freshness in this
wave still requires an explicit `run_ingest()` call (e.g. via `bth compact`);
true read-time re-folding is left to a later wave, noted here rather than
half-built.

Scope (delivery step 3, wave d): `connect_read()` grows `read_only`/`missing`
parameters so its flag-off pass-through can reproduce every existing call
site's exact behaviour (spec "Reads": "opens `bathos.db` with exactly the
arguments that call site uses today"), and `connect_legacy()` is added (AC-18)
for the legacy-database opens the migration importer and `bth verify` will
make in step 4 -- this wave adds the function; step 4 wires its callers.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from pathlib import Path
from typing import Any

import duckdb

from bathos.config import default_catalog_dir

logger = logging.getLogger(__name__)

EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS events (
    eid VARCHAR PRIMARY KEY,
    v INTEGER,
    kind VARCHAR,
    entity_key VARCHAR,
    entity VARCHAR,
    ts VARCHAR,
    project VARCHAR,
    project_id VARCHAR,
    writer VARCHAR,
    seq INTEGER,
    main_root VARCHAR,
    worktree_root VARCHAR,
    origin VARCHAR,
    data VARCHAR,
    envelope_sha256 VARCHAR,
    extra_keys VARCHAR
)
"""

QUARANTINE_DDL = """
CREATE TABLE IF NOT EXISTS quarantine (
    file VARCHAR,
    byte_offset BIGINT,
    reason VARCHAR,
    raw_line VARCHAR,
    detected_at VARCHAR
)
"""

WATERMARKS_DDL = """
CREATE TABLE IF NOT EXISTS ingest_watermarks (
    root_kind VARCHAR,
    root_id VARCHAR,
    path VARCHAR,
    size BIGINT,
    byte_offset BIGINT,
    PRIMARY KEY (root_kind, root_id, path)
)
"""

# The folded `runs` table (delivery step 3, wave a scope): one row per run
# entity, rebuilt by delete + re-insert on every re-fold (`ingest._refold_run`).
# Column set mirrors the legacy warm `runs` row for the fields the run fold
# (`fold_runs.fold_run`) actually produces; `seq_position`/`evalue` are
# always NULL here (campaign fold, later wave).
RUNS_DDL = """
CREATE TABLE IF NOT EXISTS runs (
    id VARCHAR PRIMARY KEY,
    project_slug VARCHAR,
    command VARCHAR,
    argv VARCHAR,
    git_hash VARCHAR,
    git_branch VARCHAR,
    git_dirty BOOLEAN,
    timestamp VARCHAR,
    duration_s DOUBLE,
    exit_code INTEGER,
    status VARCHAR,
    output_paths VARCHAR,
    tags VARCHAR,
    outcome VARCHAR,
    outcome_error_reason VARCHAR,
    outcome_is_residual BOOLEAN,
    adversarial_check_status VARCHAR,
    adversarial_check_result VARCHAR,
    differential_status VARCHAR,
    differential_off_value VARCHAR,
    differential_on_value VARCHAR,
    differential_effect DOUBLE,
    sidecar_sha256 VARCHAR,
    sidecar_path VARCHAR,
    parent_run_id VARCHAR,
    agent_mode VARCHAR,
    sidecar_mode VARCHAR,
    campaign_id VARCHAR,
    script_sha256 VARCHAR,
    stage_name VARCHAR,
    claim_discriminates VARCHAR,
    claim_isolates VARCHAR,
    parity_run_type VARCHAR,
    slurm_job_id VARCHAR,
    slurm_array_task_id VARCHAR,
    hostname VARCHAR,
    git_dirty_content_id VARCHAR,
    git_provenance_source VARCHAR,
    epistemic_class VARCHAR,
    tentative_outcome VARCHAR,
    agent_session VARCHAR,
    dependency_provenance VARCHAR,
    toolchain_version_source VARCHAR,
    env_blob_sha256 VARCHAR,
    env_completeness VARCHAR,
    env_blob_inline VARCHAR,
    input_digests VARCHAR,
    prereg_status VARCHAR,
    declaration_blob_sha256 VARCHAR,
    coverage_run_type VARCHAR,
    dependency_lock_sha256 VARCHAR,
    component_id VARCHAR,
    component_sidecar_sha256 VARCHAR,
    seed BIGINT,
    baseline_hpo_trials BIGINT,
    baseline_hpo_compute_budget DOUBLE,
    stdout_sha256 VARCHAR,
    manifest_sha256 VARCHAR,
    manifest_path VARCHAR,
    skill_sha256 VARCHAR,
    schema_version VARCHAR,
    metadata VARCHAR,
    output_metadata VARCHAR,
    postmortem_status VARCHAR,
    postmortem_override VARCHAR,
    postmortem_verdict_override VARCHAR,
    postmortem_author VARCHAR,
    postmortem_path VARCHAR,
    postmortem_hypothesis_status VARCHAR,
    postmortem_has_anomalies BOOLEAN,
    postmortem_summary VARCHAR,
    postmortem_asset_links VARCHAR,
    seq_position BIGINT,
    evalue DOUBLE,
    adopted_outputs VARCHAR,
    imported_from_host VARCHAR,
    imported_at VARCHAR,
    import_method VARCHAR,
    bundle_sha256 VARCHAR
)
"""

RUNS_COLUMNS: list[str] = [
    line.strip().split()[0]
    for line in RUNS_DDL.strip().splitlines()
    if line.strip() and not line.strip().startswith(("CREATE", ")"))
]

# --- Delivery step 3, wave b: the campaign fold + the other simple
# "Authoritative writes" folds (edges, anchors, ledgers, submit provenance).
# Column sets mirror the legacy warm shape (compact.py's _CAMPAIGNS_TABLE_
# SCHEMA / _CAMPAIGN_RUNS_TABLE_SCHEMA / _CAMPAIGN_EDGES_TABLE_SCHEMA /
# _RUN_EDGES_TABLE_SCHEMA, anchor.py's _ANCHORS_TABLE_SCHEMA, blast_radius.py
# / trust_ledger.py / archived_items.py's _*_TABLE_SCHEMA) for the fields
# those write sites' event `data` actually carries; `submits` has no legacy
# warm precedent (sprint_audit.py reads the Parquet fragments directly), so
# its column set instead mirrors catalog.write_submit_provenance's Parquet
# schema plus the `slurm_job_id` field the event additionally carries.

CAMPAIGNS_DDL = """
CREATE TABLE IF NOT EXISTS campaigns (
    id VARCHAR PRIMARY KEY,
    project_slug VARCHAR,
    name VARCHAR,
    mode VARCHAR,
    question VARCHAR,
    hypothesis VARCHAR,
    status VARCHAR,
    started_at VARCHAR,
    concluded_at VARCHAR,
    conclusion VARCHAR,
    outcome_label VARCHAR,
    parent_campaign_id VARCHAR,
    stopping_threshold DOUBLE,
    claim_path VARCHAR,
    claim_sha256 VARCHAR,
    claim_mode VARCHAR,
    negative_check VARCHAR
)
"""

CAMPAIGN_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS campaign_runs (
    campaign_id VARCHAR,
    run_id VARCHAR,
    evalue DOUBLE,
    seq_position BIGINT,
    PRIMARY KEY (campaign_id, run_id)
)
"""

CAMPAIGN_EDGES_DDL = """
CREATE TABLE IF NOT EXISTS campaign_edges (
    child_campaign_id VARCHAR,
    parent_campaign_id VARCHAR,
    PRIMARY KEY (child_campaign_id, parent_campaign_id)
)
"""

RUN_EDGES_DDL = """
CREATE TABLE IF NOT EXISTS run_edges (
    child_run_id VARCHAR,
    parent_run_id VARCHAR,
    PRIMARY KEY (child_run_id, parent_run_id)
)
"""

SIDECAR_ANCHORS_DDL = """
CREATE TABLE IF NOT EXISTS sidecar_anchors (
    id VARCHAR PRIMARY KEY,
    path VARCHAR,
    sha256 VARCHAR,
    kind VARCHAR,
    label VARCHAR,
    content_hash VARCHAR,
    campaign_id VARCHAR,
    anchored_at VARCHAR
)
"""

BLAST_RADIUS_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS blast_radius_ledger (
    id VARCHAR PRIMARY KEY,
    entity_type VARCHAR,
    entity_id VARCHAR,
    from_state VARCHAR,
    to_state VARCHAR,
    anchor_kind VARCHAR,
    anchor_value VARCHAR,
    matched_files VARCHAR,
    matched_clauses VARCHAR,
    shadow_verdict VARCHAR,
    match_reason VARCHAR,
    reason VARCHAR,
    amended_at VARCHAR
)
"""

TRUST_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS trust_ledger (
    id VARCHAR PRIMARY KEY,
    run_id VARCHAR,
    output_path VARCHAR,
    content_hash VARCHAR,
    from_state VARCHAR,
    to_state VARCHAR,
    attestation_ref VARCHAR,
    amended_at VARCHAR,
    reason VARCHAR
)
"""

ARCHIVED_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS archived_items (
    id VARCHAR,
    project_slug VARCHAR,
    event VARCHAR,
    kind VARCHAR,
    paths VARCHAR,
    pre_archive_sha VARCHAR,
    stub_commit_sha VARCHAR,
    verdict VARCHAR,
    reason VARCHAR,
    superseded_by VARCHAR,
    bundle_sha256 VARCHAR,
    bundle_path VARCHAR,
    archived_by VARCHAR,
    recorded_at VARCHAR,
    record_id VARCHAR PRIMARY KEY,
    script_sha256 VARCHAR,
    run_ids VARCHAR
)
"""

ACKNOWLEDGMENT_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS acknowledgment_ledger (
    id VARCHAR PRIMARY KEY,
    kind VARCHAR NOT NULL,
    entity_type VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    run_ids VARCHAR NOT NULL,
    surface VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    actor VARCHAR NOT NULL,
    recorded_at VARCHAR NOT NULL
)
"""

SUPERSESSION_EDGES_DDL = """
CREATE TABLE IF NOT EXISTS supersession_edges (
    id VARCHAR PRIMARY KEY,
    entity_type VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    superseded_by_type VARCHAR NOT NULL,
    superseded_by_id VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    declared_by VARCHAR NOT NULL,
    declared_at VARCHAR NOT NULL
)
"""

SUBMITS_DDL = """
CREATE TABLE IF NOT EXISTS submits (
    id VARCHAR PRIMARY KEY,
    project_slug VARCHAR,
    command VARCHAR,
    sidecar_sha256 VARCHAR,
    bth_submit_version VARCHAR,
    submitted_at VARCHAR,
    myxcel_job_id VARCHAR,
    slurm_job_id VARCHAR,
    stage_name VARCHAR,
    submit_env_blob_sha256 VARCHAR,
    submit_env_blob_inline VARCHAR
)
"""

# One row per physical copy of a run's outputs (output tiering spec 261023, section 5.3). The key is
# `copy_id`, which is the same for a copy and for its rewrite after a supersede (same remote path), so a
# superseded-then-rewritten copy is ONE row whose `superseded_at` the fold clears. The renamed-aside old pair
# is its own row (`renamed_from` = the live row's copy_id, state `superseded`).
OUTPUT_COPIES_DDL = """
CREATE TABLE IF NOT EXISTS output_copies (
    copy_id VARCHAR PRIMARY KEY,
    run_id VARCHAR,
    tier VARCHAR,
    profile VARCHAR,
    host VARCHAR,
    path VARCHAR,
    config_layer VARCHAR,
    archive_sha256 VARCHAR,
    manifest_sha256 VARCHAR,
    archive_size_bytes BIGINT,
    state VARCHAR,
    verified_at VARCHAR,
    recorded_at VARCHAR,
    superseded_at VARCHAR,
    renamed_from VARCHAR
)
"""

# Project charter confirmation events folded into one append-only index table (spec 261104, slice 1).
CHARTER_CONFIRMATIONS_DDL = """
CREATE TABLE IF NOT EXISTS charter_confirmations (
    project VARCHAR,
    eid VARCHAR PRIMARY KEY,
    ts VARCHAR,
    charter_sha256 VARCHAR,
    mandate_sha256 VARCHAR,
    mandate_text VARCHAR,
    purposes_json VARCHAR,
    auth_mode VARCHAR,
    amended_mandate_from VARCHAR
)
"""

# Project charter pivot events folded into one append-only index table (spec 261104, slice 1).
CHARTER_PIVOTS_DDL = """
CREATE TABLE IF NOT EXISTS charter_pivots (
    project VARCHAR,
    eid VARCHAR PRIMARY KEY,
    ts VARCHAR,
    reason VARCHAR,
    dispositions_json VARCHAR,
    retired_reasons_json VARCHAR,
    cheapest_next_test VARCHAR,
    charter_sha256_before VARCHAR,
    charter_sha256_after VARCHAR,
    confirmed_before BOOLEAN
)
"""


# Bearings readings and comparison items (spec 261104, slice 2): append-only, one row per event / item.
BEARINGS_READINGS_DDL = """
CREATE TABLE IF NOT EXISTS bearings_readings (
    project VARCHAR,
    reading_id VARCHAR,
    eid VARCHAR PRIMARY KEY,
    ts VARCHAR,
    packet_sha256 VARCHAR,
    ref_sha VARCHAR,
    since VARCHAR,
    until VARCHAR,
    reader_id VARCHAR,
    purposes_json VARCHAR,
    open_lines_json VARCHAR,
    links_json VARCHAR,
    budget_json VARCHAR
)
"""

BEARINGS_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS bearings_items (
    project VARCHAR,
    reading_id VARCHAR,
    item_id VARCHAR,
    compare_eid VARCHAR,
    ts VARCHAR,
    mapper_id VARCHAR,
    charter_sha256 VARCHAR,
    kind VARCHAR,
    subject_json VARCHAR,
    matched_retired VARCHAR,
    budget_limited BOOLEAN,
    PRIMARY KEY (compare_eid, item_id)
)
"""

# Exploratory observations & appraisals (spec 261015, S3): append-only ledgers.
OBSERVATIONS_DDL = """
CREATE TABLE IF NOT EXISTS observations (
    id VARCHAR PRIMARY KEY,
    project_slug VARCHAR,
    run_id VARCHAR,
    text VARCHAR,
    figure VARCHAR,
    output_sha256 VARCHAR,
    output_shas_json VARCHAR,
    tags_json VARCHAR,
    supersedes VARCHAR,
    status VARCHAR,
    origin VARCHAR,
    agent_session VARCHAR,
    ref VARCHAR,
    locator VARCHAR,
    claim VARCHAR,
    quote VARCHAR,
    value_provenance VARCHAR,
    quote_checked BOOLEAN,
    disposition VARCHAR,
    bears_on VARCHAR,
    uses_as VARCHAR,
    appraisal_ids_json VARCHAR,
    unappraised BOOLEAN,
    created_at VARCHAR,
    eid VARCHAR
)
"""

OBSERVATION_STATUSES_DDL = """
CREATE TABLE IF NOT EXISTS observation_statuses (
    eid VARCHAR PRIMARY KEY,
    obs_id VARCHAR,
    status VARCHAR,
    reason VARCHAR,
    actor VARCHAR,
    agent_session VARCHAR,
    ts VARCHAR
)
"""

APPRAISALS_DDL = """
CREATE TABLE IF NOT EXISTS appraisals (
    id VARCHAR PRIMARY KEY,
    project_slug VARCHAR,
    ref VARCHAR,
    locator VARCHAR,
    appraiser VARCHAR,
    appraiser_session VARCHAR,
    session_attested BOOLEAN,
    appraiser_agent_id VARCHAR,
    appraiser_kind VARCHAR,
    kind_attested BOOLEAN,
    read_depth VARCHAR,
    blind_to_json VARCHAR,
    scope_claimed VARCHAR,
    scope_supported VARCHAR,
    interpretation VARCHAR,
    for_json VARCHAR,
    against_json VARCHAR,
    payload_sha256 VARCHAR,
    created_at VARCHAR,
    eid VARCHAR
)
"""

# Durable cross-host bundle import receipts (spec 261125 §4.2), rebuilt deterministically
# from `.receipt.json` files under `.bth/log/imported/` and `~/.bth/log/imported/`.
IMPORT_RECEIPTS_DDL = """
CREATE TABLE IF NOT EXISTS import_receipts (
    run_id VARCHAR,
    bundle_sha256 VARCHAR,
    origin_host VARCHAR,
    source_main_root VARCHAR,
    source_worktree_root VARCHAR,
    imported_at VARCHAR,
    import_method VARCHAR,
    remote_name VARCHAR,
    local_worktree_root VARCHAR,
    local_sidecar_path VARCHAR,
    external_campaign_ref VARCHAR,
    git_commit_local BOOLEAN,
    sidecar_missing_allowed BOOLEAN,
    PRIMARY KEY (run_id, bundle_sha256)
)
"""


_DDL_NON_COLUMN_PREFIXES = ("CREATE", ")", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK")


def _columns_of(ddl: str) -> list[str]:
    return [
        line.strip().split()[0]
        for line in ddl.strip().splitlines()
        if line.strip() and not line.strip().startswith(_DDL_NON_COLUMN_PREFIXES)
    ]


CAMPAIGNS_COLUMNS: list[str] = _columns_of(CAMPAIGNS_DDL)
CAMPAIGN_RUNS_COLUMNS: list[str] = _columns_of(CAMPAIGN_RUNS_DDL)
CAMPAIGN_EDGES_COLUMNS: list[str] = _columns_of(CAMPAIGN_EDGES_DDL)
RUN_EDGES_COLUMNS: list[str] = _columns_of(RUN_EDGES_DDL)
SIDECAR_ANCHORS_COLUMNS: list[str] = _columns_of(SIDECAR_ANCHORS_DDL)
BLAST_RADIUS_LEDGER_COLUMNS: list[str] = _columns_of(BLAST_RADIUS_LEDGER_DDL)
TRUST_LEDGER_COLUMNS: list[str] = _columns_of(TRUST_LEDGER_DDL)
ARCHIVED_ITEMS_COLUMNS: list[str] = _columns_of(ARCHIVED_ITEMS_DDL)
ACKNOWLEDGMENT_LEDGER_COLUMNS: list[str] = _columns_of(ACKNOWLEDGMENT_LEDGER_DDL)
SUPERSESSION_EDGES_COLUMNS: list[str] = _columns_of(SUPERSESSION_EDGES_DDL)
SUBMITS_COLUMNS: list[str] = _columns_of(SUBMITS_DDL)
OUTPUT_COPIES_COLUMNS: list[str] = _columns_of(OUTPUT_COPIES_DDL)
CHARTER_CONFIRMATIONS_COLUMNS: list[str] = _columns_of(CHARTER_CONFIRMATIONS_DDL)
CHARTER_PIVOTS_COLUMNS: list[str] = _columns_of(CHARTER_PIVOTS_DDL)
BEARINGS_READINGS_COLUMNS: list[str] = _columns_of(BEARINGS_READINGS_DDL)
BEARINGS_ITEMS_COLUMNS: list[str] = _columns_of(BEARINGS_ITEMS_DDL)
OBSERVATIONS_COLUMNS: list[str] = _columns_of(OBSERVATIONS_DDL)
OBSERVATION_STATUSES_COLUMNS: list[str] = _columns_of(OBSERVATION_STATUSES_DDL)
APPRAISALS_COLUMNS: list[str] = _columns_of(APPRAISALS_DDL)
IMPORT_RECEIPTS_COLUMNS: list[str] = _columns_of(IMPORT_RECEIPTS_DDL)


def index_db_path(catalog_dir: Path | None = None) -> Path:
    return (catalog_dir or default_catalog_dir()) / "index.db"


def _add_missing_columns(con: duckdb.DuckDBPyConnection, table: str, ddl: str) -> None:
    """Idempotently add every non-key column of ``ddl`` missing from an existing ``table``.

    ``CREATE TABLE IF NOT EXISTS`` never alters a table that already exists, so an index.db
    created before a column was added to the DDL would otherwise lack it. Column name and type
    are parsed from the DDL lines; the PRIMARY KEY column is skipped.
    """
    existing = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
            [table],
        ).fetchall()
    }
    for line in ddl.strip().splitlines():
        stripped = line.strip().rstrip(",").strip()
        if not stripped or stripped.startswith(_DDL_NON_COLUMN_PREFIXES):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2 or "PRIMARY KEY" in parts[1]:
            continue
        name, col_type = parts
        if name in existing:
            continue
        col_type_clean = col_type.replace(" NOT NULL", "")
        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type_clean}")


def init_index_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(EVENTS_DDL)
    _add_missing_columns(con, "events", EVENTS_DDL)
    con.execute(QUARANTINE_DDL)
    con.execute(WATERMARKS_DDL)
    con.execute(RUNS_DDL)
    _add_missing_columns(con, "runs", RUNS_DDL)
    con.execute(CAMPAIGNS_DDL)
    con.execute(CAMPAIGN_RUNS_DDL)
    con.execute(CAMPAIGN_EDGES_DDL)
    con.execute(RUN_EDGES_DDL)
    con.execute(SIDECAR_ANCHORS_DDL)
    con.execute(BLAST_RADIUS_LEDGER_DDL)
    con.execute(TRUST_LEDGER_DDL)
    con.execute(ARCHIVED_ITEMS_DDL)
    _add_missing_columns(con, "archived_items", ARCHIVED_ITEMS_DDL)
    con.execute(ACKNOWLEDGMENT_LEDGER_DDL)
    con.execute(SUPERSESSION_EDGES_DDL)
    _add_missing_columns(con, "supersession_edges", SUPERSESSION_EDGES_DDL)
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_supersession_entity ON supersession_edges(entity_type, entity_id)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_supersession_successor ON supersession_edges(superseded_by_type, superseded_by_id)"
    )
    con.execute(SUBMITS_DDL)
    _add_missing_columns(con, "submits", SUBMITS_DDL)
    con.execute(OUTPUT_COPIES_DDL)
    con.execute(CHARTER_CONFIRMATIONS_DDL)
    con.execute(CHARTER_PIVOTS_DDL)
    con.execute(BEARINGS_READINGS_DDL)
    _add_missing_columns(
        con, "bearings_readings", BEARINGS_READINGS_DDL
    )  # links_json (AC-5b), budget_json (AC-4b)
    con.execute(BEARINGS_ITEMS_DDL)
    _add_missing_columns(con, "bearings_items", BEARINGS_ITEMS_DDL)  # budget_limited (review 261110)
    con.execute(OBSERVATIONS_DDL)
    _add_missing_columns(con, "observations", OBSERVATIONS_DDL)
    con.execute(OBSERVATION_STATUSES_DDL)
    _add_missing_columns(con, "observation_statuses", OBSERVATION_STATUSES_DDL)
    con.execute(APPRAISALS_DDL)
    _add_missing_columns(con, "appraisals", APPRAISALS_DDL)
    con.execute(IMPORT_RECEIPTS_DDL)
    _add_missing_columns(con, "import_receipts", IMPORT_RECEIPTS_DDL)


def _empty_select(ddl: str) -> str:
    """``SELECT CAST(NULL AS <type>) AS <col>, ... WHERE false`` for the columns of ``ddl``: a typed, empty
    stand-in for a table an older ``index.db`` does not have yet."""
    cols = []
    for line in ddl.strip().splitlines():
        stripped = line.strip().rstrip(",").strip()
        if not stripped or stripped.startswith(_DDL_NON_COLUMN_PREFIXES):
            continue
        name, col_type = stripped.split(None, 1)
        col_type_clean = col_type.replace(" PRIMARY KEY", "").replace(" NOT NULL", "")
        cols.append(f"CAST(NULL AS {col_type_clean}) AS {name}")
    return "SELECT " + ", ".join(cols) + " WHERE false"


def record_acknowledgment(
    catalog_dir: Path | str | None,
    kind: str,
    entity_type: str,
    entity_id: str,
    run_ids: list[str],
    surface: str,
    reason: str,
    actor: str | None = None,
) -> str:
    """Record a gate acknowledgment or estimand override in acknowledgment_ledger."""
    import json
    import os
    import uuid
    from datetime import UTC, datetime

    from bathos.config import default_catalog_dir
    from bathos.runlog.emit import emit_or_legacy, unit_of_work

    cd = Path(catalog_dir or default_catalog_dir())
    ack_id = str(uuid.uuid4())
    now_iso = datetime.now(UTC).isoformat()
    actor_str = actor or os.environ.get("USER", "unknown")
    run_ids_json = json.dumps(run_ids)

    def _write_legacy() -> None:
        db_path = cd / "bathos.db"
        con = duckdb.connect(str(db_path))
        try:
            con.execute(ACKNOWLEDGMENT_LEDGER_DDL)
            con.execute(
                "INSERT INTO acknowledgment_ledger "
                "(id, kind, entity_type, entity_id, run_ids, surface, reason, actor, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [ack_id, kind, entity_type, entity_id, run_ids_json, surface, reason, actor_str, now_iso],
            )
        finally:
            con.close()

    event_kind = "validity.estimand_override_recorded" if "estimand" in kind else "validity.acknowledged"
    with unit_of_work(cd):
        emit_or_legacy(
            kind=event_kind,
            entity=[ack_id],
            data={
                "id": ack_id,
                "kind": kind,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "run_ids": run_ids_json,
                "surface": surface,
                "reason": reason,
                "actor": actor_str,
                "recorded_at": now_iso,
            },
            legacy_write=_write_legacy,
            cwd=cd,
        )
    return ack_id


def _attach_current_validity_cache(con: duckdb.DuckDBPyConnection, catalog_dir: Path) -> bool:
    """Expose the cache file as `validity_cache` on `con`, only if it is current.

    The meta row is checked on the ATTACHed file itself, so a file replaced between
    the rebuild and the ATTACH cannot slip through.
    """
    from bathos.validity import ensure_validity_cache, validity_cache_db_path

    attached = False
    try:
        expected = ensure_validity_cache(catalog_dir, con)
        vcache_path = validity_cache_db_path(catalog_dir)
        if not vcache_path.is_file():
            return False
        escaped_vc = str(vcache_path).replace("'", "''")
        con.execute(f"ATTACH '{escaped_vc}' AS vcache (READ_ONLY)")
        attached = True
        meta = con.execute(
            "SELECT inputs_hash FROM vcache.validity_cache_meta WHERE singleton = 1"
        ).fetchone()
        if meta and meta[0] == expected:
            con.execute("CREATE TEMP VIEW validity_cache AS SELECT * FROM vcache.validity_cache")
            return True
    except Exception as exc:
        logger.debug("Validity cache of %s is not usable: %s", catalog_dir, exc)
    if attached:
        con.execute("DETACH vcache")
    return False


# Notices this process has already logged: one command wires several connections.
_logged_notices: set[str] = set()


def _warn_ignored_registries(con: duckdb.DuckDBPyConnection) -> None:
    from bathos.validity import ignored_registry_notices

    try:
        notices = ignored_registry_notices(con)
    except Exception as exc:
        logger.warning("Could not compare defect registries: %s", exc)
        return
    for notice in notices:
        if notice not in _logged_notices:
            _logged_notices.add(notice)
            # The CLI installs no log handler that reaches the terminal.
            print(f"WARNING: {notice}", file=sys.stderr)


def _wire_validity_cache_and_views(
    con: duckdb.DuckDBPyConnection, catalog_dir: Path, *, attach_cache: bool = True
) -> None:
    """Add `validity_cache` and `runs_current` to a read connection.

    A cache that is missing or stale is never read as "nothing is hidden": the
    validity is then resolved in memory, and if that fails too, `runs_current`
    raises and `validity_unavailable_reason` says why.
    """
    from bathos.validity import load_validity_into_temp_table

    has_runs = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'runs'"
    ).fetchone()
    try:
        if not (attach_cache and _attach_current_validity_cache(con, catalog_dir)):
            load_validity_into_temp_table(con, catalog_dir)
    except Exception as exc:
        reason = (
            f"validity could not be computed: {exc} "
            "(--include-superseded lists every run, unchecked)"
        )
        logger.warning("%s: %s", catalog_dir, reason)
        con.execute("DROP TABLE IF EXISTS validity_cache")
        con.execute("CREATE TEMP TABLE validity_unavailable (reason TEXT)")
        con.execute("INSERT INTO validity_unavailable VALUES (?)", [reason])
        if has_runs and has_runs[0]:
            escaped = reason.replace("'", "''")
            con.execute(f"CREATE TEMP VIEW runs_current AS SELECT * FROM runs WHERE error('{escaped}')")
        return

    _warn_ignored_registries(con)

    if has_runs and has_runs[0]:
        con.execute(
            """
            CREATE TEMP VIEW runs_current AS
            SELECT r.*
            FROM runs r
            LEFT JOIN validity_cache vc ON r.id = vc.run_id
            WHERE COALESCE(vc.validity_state, 'current') NOT IN ('void', 'affected', 'superseded', 'archived')
            """
        )


def validity_unavailable_reason(con: duckdb.DuckDBPyConnection) -> str | None:
    """Why this connection could not compute validity, or None if it did."""
    found = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'validity_unavailable'"
    ).fetchone()
    if not found or not found[0]:
        return None
    row = con.execute("SELECT reason FROM validity_unavailable").fetchone()
    return row[0] if row else None


def connect_read(
    catalog_dir: Path | None = None,
    *,
    read_only: bool = True,
    missing: str = "empty",
    wire_validity: bool = True,
) -> duckdb.DuckDBPyConnection:
    """The one flag-gated read entry point (spec `bathos.index.connect_read`).

    Flag OFF (before cut-over): a pass-through. Opens `bathos.db` read-only,
    exactly as today's ad hoc call sites do (spec "Reads": "creates no views
    and does not use `connect_legacy`"). `read_only` and `missing` let a
    migrated call site reproduce its own pre-migration behaviour exactly:

    - `read_only` is passed straight through to `duckdb.connect()` and
      defaults to True, which every read call site now takes. It must stay
      that way: a read-WRITE DuckDB connection holds an EXCLUSIVE lock on the
      file, so a single read opened read-write shuts out every concurrent
      reader for as long as it runs. Read-only connections share the file
      freely. (Measured: two read-only opens coexist; while a read-write one
      is held, a second open of either kind fails with "Could not set lock on
      file ... Conflicting lock is held".)

      A set of call sites historically passed `read_only=False` while only
      ever executing SELECTs -- `query._warm_list_runs`/`_warm_get_run`/
      `_warm_find_runs`/`run_sql`, `postmortem.find_run_for_scaffold` and
      five `mcp.py` tools. That was the main source of catalog contention
      between concurrent `bth` invocations and long-lived MCP servers, and
      they now all open read-only. Genuine writers do not come through here
      at all; they use `campaigns.connect_catalog_db` (see its docstring).
    - `missing` controls what happens when `bathos.db` does not exist:
      `"empty"` (the default) returns `duckdb.connect("")`, an anonymous
      in-memory connection with nothing attached -- this matches both the
      pre-existing default behaviour of this function and `query.run_sql`'s
      explicit `str(db_path) if db_path.exists() else ""` fallback. Most
      other call sites this wave moved onto `connect_read` guard with
      `catalog_readable(catalog_dir)` before calling (see below), so
      `missing` is never exercised there; it exists so a call site with a
      different contract (or none at all -- `run_sql`, and any future
      caller) does not have to re-invent the pass-through. (An earlier
      revision of this docstring claimed EVERY migrated call site guards
      this way; a review caught one that didn't -- `viz/html.py`'s
      `_project_campaigns`, fixed alongside `catalog_readable` itself.)

    Flag ON (after cut-over): ATTACHes `index.db` read-only for this call
    only (never held across calls) and exposes `runs`/`events`/... as views
    over it. If `index.db` does not exist yet, the views are the empty tables
    from a freshly-initialized in-memory schema (spec: "the views are built
    from the events alone"). `read_only`/`missing` are flag-off-only knobs --
    once on, every read is through a fresh read-only ATTACH by construction
    and there is no "missing bathos.db" question to ask.

    Every call is independent -- the connection is never cached or held by a
    caller across calls, so a long-lived process (the MCP server) never pins
    a stale generation.
    """
    from bathos.runlog.mode import is_log_mode

    cd = catalog_dir or default_catalog_dir()
    if not is_log_mode(cd):
        db_path = cd / "bathos.db"
        if not db_path.exists():
            if missing == "empty":
                return duckdb.connect("")
            raise FileNotFoundError(f"catalog database not found: {db_path}")
        attach_cache = True
        try:
            con = duckdb.connect(str(db_path), read_only=read_only)
        except duckdb.ConnectionException as exc:
            if not read_only or "different configuration" not in str(exc).lower():
                raise
            # This process already has the file open for writing (attest, conclude), so
            # another process is shut out anyway. Read beside that connection. An ATTACH would
            # be visible to it, so the validity goes into a temp table of this one.
            con = duckdb.connect(str(db_path), read_only=False)
            attach_cache = False
        if wire_validity:
            _wire_validity_cache_and_views(con, cd, attach_cache=attach_cache)
        return con

    idx_path = index_db_path(cd)
    con = duckdb.connect(":memory:")
    if idx_path.exists():
        # DuckDB's ATTACH does not accept a bound parameter for the path;
        # escape single quotes (SQL-string style) rather than parameterize.
        escaped = str(idx_path).replace("'", "''")
        con.execute(f"ATTACH '{escaped}' AS idx (READ_ONLY)")
        con.execute("CREATE VIEW runs AS SELECT * FROM idx.runs")
        con.execute("CREATE VIEW events AS SELECT * FROM idx.events")
        con.execute("CREATE VIEW quarantine AS SELECT * FROM idx.quarantine")
        con.execute("CREATE VIEW ingest_watermarks AS SELECT * FROM idx.ingest_watermarks")
        con.execute("CREATE VIEW campaigns AS SELECT * FROM idx.campaigns")
        con.execute("CREATE VIEW campaign_runs AS SELECT * FROM idx.campaign_runs")
        con.execute("CREATE VIEW campaign_edges AS SELECT * FROM idx.campaign_edges")
        con.execute("CREATE VIEW run_edges AS SELECT * FROM idx.run_edges")
        con.execute("CREATE VIEW sidecar_anchors AS SELECT * FROM idx.sidecar_anchors")
        con.execute("CREATE VIEW blast_radius_ledger AS SELECT * FROM idx.blast_radius_ledger")
        con.execute("CREATE VIEW trust_ledger AS SELECT * FROM idx.trust_ledger")
        con.execute("CREATE VIEW archived_items AS SELECT * FROM idx.archived_items")
        con.execute("CREATE VIEW submits AS SELECT * FROM idx.submits")
        # `idx` is attached read-only, so a table added after this index.db was built cannot be created
        # here (it self-creates on the next ingest, `init_index_schema`). A view over a missing table would
        # raise CatalogException for every reader, so such a table reads as empty until then (spec 261023,
        # section 5.3, "Existing index.db files").
        have_copies = con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE database_name = 'idx' AND table_name = 'output_copies'"
        ).fetchone()
        if have_copies and have_copies[0]:
            con.execute("CREATE VIEW output_copies AS SELECT * FROM idx.output_copies")
        else:
            con.execute(f"CREATE VIEW output_copies AS {_empty_select(OUTPUT_COPIES_DDL)}")

        have_acks = con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE database_name = 'idx' AND table_name = 'acknowledgment_ledger'"
        ).fetchone()
        if have_acks and have_acks[0]:
            con.execute("CREATE VIEW acknowledgment_ledger AS SELECT * FROM idx.acknowledgment_ledger")
        else:
            con.execute(f"CREATE VIEW acknowledgment_ledger AS {_empty_select(ACKNOWLEDGMENT_LEDGER_DDL)}")

        have_edges = con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE database_name = 'idx' AND table_name = 'supersession_edges'"
        ).fetchone()
        if have_edges and have_edges[0]:
            con.execute("CREATE VIEW supersession_edges AS SELECT * FROM idx.supersession_edges")
        else:
            con.execute(f"CREATE VIEW supersession_edges AS {_empty_select(SUPERSESSION_EDGES_DDL)}")

        have_confirmations = con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE database_name = 'idx' AND table_name = 'charter_confirmations'"
        ).fetchone()
        if have_confirmations and have_confirmations[0]:
            con.execute(
                "CREATE VIEW charter_confirmations AS SELECT * FROM idx.charter_confirmations"
            )
        else:
            con.execute(
                f"CREATE VIEW charter_confirmations AS {_empty_select(CHARTER_CONFIRMATIONS_DDL)}"
            )

        have_pivots = con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE database_name = 'idx' AND table_name = 'charter_pivots'"
        ).fetchone()
        if have_pivots and have_pivots[0]:
            con.execute("CREATE VIEW charter_pivots AS SELECT * FROM idx.charter_pivots")
        else:
            con.execute(f"CREATE VIEW charter_pivots AS {_empty_select(CHARTER_PIVOTS_DDL)}")

        for tbl, tbl_ddl in (
            ("bearings_readings", BEARINGS_READINGS_DDL),
            ("bearings_items", BEARINGS_ITEMS_DDL),
            ("observations", OBSERVATIONS_DDL),
            ("observation_statuses", OBSERVATION_STATUSES_DDL),
            ("appraisals", APPRAISALS_DDL),
            ("import_receipts", IMPORT_RECEIPTS_DDL),
        ):
            have_tbl = con.execute(
                "SELECT count(*) FROM duckdb_tables() "
                f"WHERE database_name = 'idx' AND table_name = '{tbl}'"  # noqa: S608 -- internal constant
            ).fetchone()
            if have_tbl and have_tbl[0]:
                con.execute(f"CREATE VIEW {tbl} AS SELECT * FROM idx.{tbl}")
            else:
                con.execute(f"CREATE VIEW {tbl} AS {_empty_select(tbl_ddl)}")

        if wire_validity:
            _wire_validity_cache_and_views(con, cd)
    else:
        init_index_schema(con)
        if wire_validity:
            _wire_validity_cache_and_views(con, cd)
    return con


def catalog_readable(catalog_dir: Path | None = None) -> bool:
    """True if there is something for `connect_read` to read.

    Review finding (AC-18, post-4727b872): about a dozen migrated readers
    guarded their `connect_read` call with a bare `(catalog_dir /
    "bathos.db").exists()` check carried over unchanged from the
    pre-migration code. That guard is correct before cut-over, but Migration
    step 4(d) renames `bathos.db` to `bathos.db.frozen`, so the guard goes
    false forever afterwards -- those readers would silently report "no
    catalog" instead of falling through to the folded index.

    The fix is this one helper, used in place of the bare `.exists()` check
    everywhere `connect_read` is guarded: true when the runlog flag is on
    (the index is authoritative regardless of whether `bathos.db` happens to
    still exist -- `connect_read`'s flag-on branch handles a missing
    `index.db` itself, by returning the empty schema, so "flag on" alone is
    always "something readable") or when the legacy `bathos.db` exists
    (flag off, today's behaviour, unchanged).
    """
    from bathos.runlog.mode import is_log_mode

    cd = catalog_dir or default_catalog_dir()
    return is_log_mode(cd) or (cd / "bathos.db").exists()


#: Substring of the `duckdb.IOException` message DuckDB raises when another
#: process holds the file's OS-level lock (verified 2026-09-25, duckdb
#: 1.5.2, against a real cross-process lock: "IO Error: Could not set lock
#: on file ...: Conflicting lock is held in ...").
_LOCK_ERROR_MARKER = "Could not set lock on file"

#: Substring of the `duckdb.IOException` message DuckDB raises when the file
#: exists but is not a DuckDB database at all -- corrupt, truncated, or a
#: stray non-DuckDB file at that path (verified 2026-09-26: "IO Error: The
#: file \"...\" exists, but it is not a valid DuckDB database file!").
_CORRUPT_ERROR_MARKER = "not a valid DuckDB database file"


def connect_legacy(
    path: Path | str,
) -> duckdb.DuckDBPyConnection | dict[str, str]:
    """Open a legacy catalog database read-only (spec AC-18).

    "The importer and `bth verify` open legacy databases (`bathos.db`,
    `bathos.db.frozen`) only through `bathos.index.connect_legacy(path)`,
    which opens read-only and, if the file is locked by another process
    (e.g. an older install), returns a structured `legacy_db_locked` result
    instead of raising; `bth migrate --to-log` aborts on it, a post-cut-over
    `--import-legacy` skips that source and reports it." AC-24 additionally
    names a `corrupt_legacy_source` finding as distinct from
    `legacy_db_locked` -- both are raised by DuckDB as the SAME exception
    type (`duckdb.IOException`) with different messages, so this function
    tells them apart by message rather than folding them into one result.

    Returns the read-only `duckdb.DuckDBPyConnection` on success, or one of
    two structured dicts instead of raising:

    - `{"status": "legacy_db_locked", "path": ..., "reason": ...}` when the
      file exists but a concurrent writer holds its OS-level lock (message
      contains `_LOCK_ERROR_MARKER`).
    - `{"status": "corrupt_legacy_source", "path": ..., "reason": ...}` when
      the file exists but is not a valid DuckDB database at all -- corrupt,
      truncated, or garbage at that path (message contains
      `_CORRUPT_ERROR_MARKER`).

    Callers (step 4's importer and `bth verify`, neither built yet) are
    expected to turn either dict into their own structured finding/abort
    rather than raising it themselves. Any other `duckdb.IOException` (a
    case neither marker matches) is re-raised unchanged -- this function
    only recognizes the two failure modes the spec names, not every
    possible I/O error.

    A genuinely missing file is a caller error, not a lock or corruption --
    callers decide whether a legacy source is expected to exist before
    opening it, so this raises `FileNotFoundError` rather than folding
    "missing" into either structured result (DuckDB's own message for a
    missing read-only open is also an `IOException`, so all three cases
    must be told apart before the connect attempt, not after).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"legacy catalog database not found: {p}")
    try:
        return duckdb.connect(str(p), read_only=True)
    except duckdb.IOException as exc:
        msg = str(exc)
        if _LOCK_ERROR_MARKER in msg:
            return {"status": "legacy_db_locked", "path": str(p), "reason": msg}
        if _CORRUPT_ERROR_MARKER in msg:
            return {"status": "corrupt_legacy_source", "path": str(p), "reason": msg}
        raise


def read_submit_records(catalog_dir: Path) -> list[dict[str, Any]]:
    """Read submit provenance records from ``catalog_dir / 'index.db'`` safely."""
    rows: list[dict[str, Any]] = []
    idx_db = catalog_dir / "index.db"
    if not idx_db.is_file():
        return rows
    with contextlib.suppress(Exception):
        con = duckdb.connect(str(idx_db), read_only=True)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info('submits')").fetchall()}
            if cols:
                has_sha = "submit_env_blob_sha256" in cols
                has_inline = "submit_env_blob_inline" in cols
                sel_sha = "submit_env_blob_sha256" if has_sha else "NULL AS submit_env_blob_sha256"
                sel_inl = "submit_env_blob_inline" if has_inline else "NULL AS submit_env_blob_inline"
                fetched = con.execute(
                    f"SELECT slurm_job_id, myxcel_job_id, {sel_sha}, {sel_inl}, submitted_at FROM submits"  # noqa: S608 -- internal column names
                ).fetchall()
                for s_id, m_id, sha, inl, ts in fetched:
                    rows.append(
                        {
                            "slurm_job_id": s_id or m_id or "",
                            "submit_env_blob_sha256": sha,
                            "submit_env_blob_inline": inl,
                            "submitted_at": str(ts or ""),
                        }
                    )
        finally:
            con.close()
    return rows


__all__ = [
    "ACKNOWLEDGMENT_LEDGER_COLUMNS",
    "ACKNOWLEDGMENT_LEDGER_DDL",
    "APPRAISALS_COLUMNS",
    "APPRAISALS_DDL",
    "ARCHIVED_ITEMS_COLUMNS",
    "ARCHIVED_ITEMS_DDL",
    "BLAST_RADIUS_LEDGER_COLUMNS",
    "BLAST_RADIUS_LEDGER_DDL",
    "CAMPAIGNS_COLUMNS",
    "CAMPAIGNS_DDL",
    "CAMPAIGN_EDGES_COLUMNS",
    "CAMPAIGN_EDGES_DDL",
    "CAMPAIGN_RUNS_COLUMNS",
    "CAMPAIGN_RUNS_DDL",
    "BEARINGS_ITEMS_COLUMNS",
    "BEARINGS_ITEMS_DDL",
    "BEARINGS_READINGS_COLUMNS",
    "BEARINGS_READINGS_DDL",
    "CHARTER_CONFIRMATIONS_COLUMNS",
    "CHARTER_CONFIRMATIONS_DDL",
    "CHARTER_PIVOTS_COLUMNS",
    "CHARTER_PIVOTS_DDL",
    "EVENTS_DDL",
    "IMPORT_RECEIPTS_COLUMNS",
    "IMPORT_RECEIPTS_DDL",
    "OBSERVATIONS_COLUMNS",
    "OBSERVATIONS_DDL",
    "OBSERVATION_STATUSES_COLUMNS",
    "OBSERVATION_STATUSES_DDL",
    "OUTPUT_COPIES_COLUMNS",
    "OUTPUT_COPIES_DDL",
    "QUARANTINE_DDL",
    "RUNS_COLUMNS",
    "RUNS_DDL",
    "RUN_EDGES_COLUMNS",
    "RUN_EDGES_DDL",
    "SIDECAR_ANCHORS_COLUMNS",
    "SIDECAR_ANCHORS_DDL",
    "SUBMITS_COLUMNS",
    "SUBMITS_DDL",
    "TRUST_LEDGER_COLUMNS",
    "TRUST_LEDGER_DDL",
    "WATERMARKS_DDL",
    "catalog_readable",
    "connect_legacy",
    "connect_read",
    "index_db_path",
    "init_index_schema",
    "read_submit_records",
    "record_acknowledgment",
]
