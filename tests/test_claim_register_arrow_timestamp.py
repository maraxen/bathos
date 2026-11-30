"""Regression tests for #3709: Arrow timestamp normalization and non-zero CLI exits."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos.catalog import compact_submit_provenance, init_catalog, read_runs_report, write_run
from bathos.cli_cyclopts import app
from bathos.compact import _CAMPAIGNS_TABLE_SCHEMA, compact
from bathos.migrate import migrate_catalog
from bathos.schema import (
    COOL_SCHEMA,
    UTC_TIMESTAMP_TYPE,
    Run,
    concat_tables_normalized,
    normalize_timestamp_column,
)
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()

VALID_CLAIM_TOML = textwrap.dedent("""\
    [claim]
    headline = "Test claim"
    kill_condition = "Outcome != expected"
    kill_condition_satisfiable_by_null = false

    [[hypotheses]]
    id = "H_primary"
    label = "Primary hypothesis"

    [[hypotheses]]
    id = "H_null"
    label = "Null hypothesis"
""")

INVALID_CLAIM_TOML = textwrap.dedent("""\
    [claim]
    headline = "Broken claim"

    [[hypotheses]]
    id = "H_only"
    label = "Only one"
""")


def _make_string_ts_fragment(
    base_run: Run,
    path: Path,
    ts_values: list[str | None],
) -> None:
    """Write a cool-tier fragment whose ``timestamp`` column is typed ``pa.string()``."""
    base_tbl = base_run.to_arrow()
    if len(ts_values) == 0:
        empty_cols = {
            f.name: pa.array([], type=pa.string() if f.name == "timestamp" else f.type)
            for f in base_tbl.schema
        }
        tbl = pa.table(empty_cols)
    else:
        assert len(ts_values) == 1
        idx = base_tbl.schema.get_field_index("timestamp")
        tbl = base_tbl.set_column(
            idx,
            pa.field("timestamp", pa.string()),
            pa.array(ts_values, type=pa.string()),
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, path)


def _seed_campaign(catalog: Path, campaign_id: str = "camp-3709", slug: str = "prolix") -> None:
    db = duckdb.connect(str(catalog / "bathos.db"))
    try:
        db.execute(_CAMPAIGNS_TABLE_SCHEMA)
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [campaign_id, slug, "camp_3709", "confirmation", "open", datetime.now(UTC).isoformat()],
        )
    finally:
        db.close()


def test_normalize_timestamp_column_variants() -> None:
    str_tbl = pa.table(
        {
            "id": ["a", "b", "c", "d", "e"],
            "timestamp": pa.array(
                [
                    "2026-10-13T17:34:39.200911+00:00",
                    "2026-10-13T18:00:00Z",
                    "2026-10-13T19:00:00-02:00",
                    "2026-10-13T20:00:00",
                    None,
                ],
                type=pa.string(),
            ),
        }
    )
    norm_str = normalize_timestamp_column(str_tbl, "timestamp")
    assert norm_str.schema.field("timestamp").type == UTC_TIMESTAMP_TYPE
    py_vals = norm_str.column("timestamp").to_pylist()
    assert py_vals[0] == datetime(2026, 10, 13, 17, 34, 39, 200911, tzinfo=UTC)
    assert py_vals[1] == datetime(2026, 10, 13, 18, 0, 0, tzinfo=UTC)
    assert py_vals[2] == datetime(2026, 10, 13, 21, 0, 0, tzinfo=UTC)
    assert py_vals[3] == datetime(2026, 10, 13, 20, 0, 0, tzinfo=UTC)
    assert py_vals[4] is None

    # Naive Arrow timestamp and non-us timezone-aware timestamp
    naive_tbl = pa.table(
        {"timestamp": pa.array([datetime(2026, 10, 13, 12, 0, 0)], type=pa.timestamp("ms"))}
    )
    assert normalize_timestamp_column(naive_tbl).schema.field("timestamp").type == UTC_TIMESTAMP_TYPE

    # 0-row string-typed timestamp table (matches live corrupt empty fragment)
    empty_tbl = pa.table({"id": pa.array([], type=pa.string()), "timestamp": pa.array([], type=pa.string())})
    norm_empty = normalize_timestamp_column(empty_tbl, "timestamp")
    assert norm_empty.schema.field("timestamp").type == UTC_TIMESTAMP_TYPE
    assert norm_empty.num_rows == 0

    # Null-typed column
    null_tbl = pa.table({"timestamp": pa.nulls(2)})
    assert normalize_timestamp_column(null_tbl).schema.field("timestamp").type == UTC_TIMESTAMP_TYPE

    # Concatenation succeeds across mixed string + timestamp + empty tables
    combined = concat_tables_normalized([str_tbl, naive_tbl, empty_tbl, null_tbl])
    assert combined.schema.field("timestamp").type == UTC_TIMESTAMP_TYPE
    assert combined.num_rows == 8

    # Negative controls: malformed strings fail loudly
    for bad in ("not-a-timestamp", ""):
        bad_tbl = pa.table({"timestamp": pa.array([bad], type=pa.string())})
        with pytest.raises(ValueError):
            normalize_timestamp_column(bad_tbl, "timestamp")


def test_run_to_arrow_emits_utc_timestamp_from_iso_string() -> None:
    run = Run(
        project_slug="prolix",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp="2026-10-13T17:34:39.200911+00:00",  # type: ignore[arg-type]
    )
    tbl = run.to_arrow()
    assert tbl.schema.field("timestamp").type == UTC_TIMESTAMP_TYPE
    assert tbl.column("timestamp")[0].as_py() == datetime(2026, 10, 13, 17, 34, 39, 200911, tzinfo=UTC)


def test_read_runs_and_compact_handle_mixed_string_and_empty_fragments(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    r_utc = Run(
        id="run-utc-1",
        project_slug="prolix",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    write_run(r_utc, cat)

    for rid, ts_vals in (
        ("run-str-offset", ["2026-10-13T17:34:39.200911+00:00"]),
        ("run-str-z", ["2026-10-13T18:00:00Z"]),
        ("run-str-naive", ["2026-10-13T19:00:00"]),
        ("run-str-empty", []),
    ):
        r = Run(
            id=rid,
            project_slug="aminx",
            command="python b.py",
            argv=["python", "b.py"],
            git_hash="def",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
        )
        _make_string_ts_fragment(r, cat / "runs" / "aminx" / f"run_{rid}.parquet", ts_vals)

    runs, corrupt = read_runs_report(cat)
    assert corrupt == []
    assert {r.id for r in runs} == {"run-utc-1", "run-str-offset", "run-str-z", "run-str-naive"}
    assert all(r.timestamp.tzinfo == UTC for r in runs)

    res = compact(cat)
    assert res.ingested == 4
    assert res.corrupt_fragments == []

    con = duckdb.connect(str(cat / "bathos.db"), read_only=True)
    try:
        count = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        assert count == 4
    finally:
        con.close()


def test_bth_claim_register_succeeds_with_mixed_string_and_empty_fragments(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    ws = tmp_path / "ws"
    ws.mkdir()
    init_catalog(cat)
    compact(cat)
    _seed_campaign(cat, campaign_id="camp-mixed", slug="prolix")

    # Clean UTC fragment in another project
    r_utc = Run(
        id="run-utc-other",
        project_slug="other",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    write_run(r_utc, cat)

    # String-timestamp fragment in aminx + 0-row string-timestamp fragment
    r_str = Run(
        id="run-aminx-str",
        project_slug="aminx",
        command="python b.py",
        argv=["python", "b.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    _make_string_ts_fragment(
        r_str,
        cat / "runs" / "aminx" / f"run_{r_str.id}.parquet",
        ["2026-10-13T17:34:39.200911+00:00"],
    )
    _make_string_ts_fragment(
        r_str,
        cat / "runs" / "aminx" / "run_empty_str.parquet",
        [],
    )

    claim_path = ws / "claim.bth.toml"
    claim_path.write_text(VALID_CLAIM_TOML)

    result = runner.invoke(
        app,
        [
            "claim",
            "register",
            str(claim_path),
            "camp-mixed",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert result.exit_code == 0, result.output

    con = duckdb.connect(str(cat / "bathos.db"), read_only=True)
    try:
        row = con.execute(
            "SELECT claim_path, claim_sha256 FROM campaigns WHERE id = 'camp-mixed'"
        ).fetchone()
    finally:
        con.close()
    assert row is not None and row[0] == "claim.bth.toml" and row[1]


def test_bth_claim_register_malformed_timestamp_fails_nonzero(tmp_path: Path) -> None:
    """Negative control: malformed non-timestamp string fails loudly with exit_code != 0."""
    cat = tmp_path / "catalog"
    ws = tmp_path / "ws"
    ws.mkdir()
    init_catalog(cat)
    compact(cat)
    _seed_campaign(cat, campaign_id="camp-bad-ts", slug="prolix")

    r_good = Run(
        id="run-good-utc",
        project_slug="prolix",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    write_run(r_good, cat)

    r_bad = Run(
        id="run-bad-ts",
        project_slug="aminx",
        command="python bad.py",
        argv=["python", "bad.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    _make_string_ts_fragment(
        r_bad,
        cat / "runs" / "aminx" / f"run_{r_bad.id}.parquet",
        ["not-a-timestamp"],
    )

    with pytest.raises(ValueError):
        read_runs_report(cat)

    claim_path = ws / "claim.bth.toml"
    claim_path.write_text(VALID_CLAIM_TOML)

    # In-process CyclopticRunner check
    cli_res = runner.invoke(
        app,
        [
            "claim",
            "register",
            str(claim_path),
            "camp-bad-ts",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert cli_res.exit_code != 0
    assert "Error" in cli_res.stderr

    # Real console_script-style subprocess check (`sys.exit(app())`)
    repo_src = str(Path(__file__).resolve().parent.parent / "src")
    env = dict(
        os.environ,
        BTH_CATALOG_DIR=str(cat),
        BTH_MCP_TOKEN_PATH="/tmp/bth_mcp_token",
        PYTHONPATH=repo_src,
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from bathos.cli_cyclopts import app; sys.exit(app())",
            "claim",
            "register",
            str(claim_path),
            "camp-bad-ts",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "Error" in proc.stderr


def test_bth_claim_register_error_paths_exit_nonzero(tmp_path: Path) -> None:
    from bathos.mcp import _claim_register_sync

    cat = tmp_path / "catalog"
    ws = tmp_path / "ws"
    ws.mkdir()
    init_catalog(cat)
    compact(cat)
    _seed_campaign(cat, campaign_id="camp-err", slug="prolix")

    valid_claim = ws / "valid.claim.toml"
    valid_claim.write_text(VALID_CLAIM_TOML)
    unparseable_claim = ws / "unparseable.claim.toml"
    unparseable_claim.write_text("[claim\nbad =")

    # 1. Missing campaign
    res_missing = runner.invoke(
        app,
        [
            "claim",
            "register",
            str(valid_claim),
            "no-such-campaign",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert res_missing.exit_code != 0
    assert "Error" in res_missing.stderr

    # 2. Malformed claim TOML (parse error)
    res_invalid = runner.invoke(
        app,
        [
            "claim",
            "register",
            str(unparseable_claim),
            "camp-err",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert res_invalid.exit_code != 0
    assert "Error" in res_invalid.stderr

    # 3. ArrowTypeError raised inside register_claim -> structured error + non-zero CLI exit
    with patch(
        "bathos.claim.register_claim",
        side_effect=pa.ArrowTypeError("Unable to merge: Field timestamp has incompatible types"),
    ):
        sync_out = _claim_register_sync(str(valid_claim), "camp-err", cat, ws)
        assert sync_out["ok"] is False
        assert sync_out["error_code"] == "catalog_error"
        assert "ArrowTypeError" in sync_out["error"]

        res_arrow = runner.invoke(
            app,
            [
                "claim",
                "register",
                str(valid_claim),
                "camp-err",
                "--catalog-dir",
                str(cat),
                "--workspace-root",
                str(ws),
            ],
        )
        assert res_arrow.exit_code != 0
        assert "ArrowTypeError" in res_arrow.stderr


def test_bth_claim_validate_invalid_exits_nonzero_and_preserves_mcp_envelope(tmp_path: Path) -> None:
    from bathos.mcp import claim_validate

    bad_claim = tmp_path / "invalid.claim.toml"
    bad_claim.write_text(INVALID_CLAIM_TOML)

    cli_res = runner.invoke(app, ["claim", "validate", str(bad_claim)])
    assert cli_res.exit_code != 0
    assert "Error:" in cli_res.stderr

    mcp_res = asyncio.run(claim_validate(str(bad_claim)))
    assert mcp_res["ok"] is False
    assert mcp_res["errors"]
    assert mcp_res.get("error") is None


def test_compact_submit_provenance_and_migrate_mixed_timestamps(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    sub_dir = cat / "submits" / "prolix"
    sub_dir.mkdir(parents=True)
    t_utc = pa.table(
        {
            "project_slug": ["prolix"],
            "command": ["scripts/experiments/a.py"],
            "sidecar_sha256": ["a" * 64],
            "bth_submit_version": ["0.18.0"],
            "submitted_at": pa.array([datetime(2026, 10, 13, 12, 0, tzinfo=UTC)], type=UTC_TIMESTAMP_TYPE),
            "myxcel_job_id": ["101"],
            "stage_name": ["exploration"],
        }
    )
    t_str = pa.table(
        {
            "project_slug": ["prolix"],
            "command": ["scripts/experiments/b.py"],
            "sidecar_sha256": ["b" * 64],
            "bth_submit_version": ["0.18.0"],
            "submitted_at": pa.array(["2026-10-14T12:00:00Z"], type=pa.string()),
            "myxcel_job_id": ["102"],
            "stage_name": ["exploration"],
        }
    )
    pq.write_table(t_utc, sub_dir / "1_submit.parquet")
    pq.write_table(t_str, sub_dir / "2_submit.parquet")

    sub_res = compact_submit_provenance(cat, project_slug="prolix")
    assert sub_res.rows_kept == 2
    compacted_files = list(sub_dir.glob("*_compacted_submit.parquet"))
    assert len(compacted_files) == 1
    assert pq.read_table(compacted_files[0]).schema.field("submitted_at").type == UTC_TIMESTAMP_TYPE

    # Migrate upgrades string-typed timestamp fragment to COOL_SCHEMA
    r = Run(
        id="run-migrate-str",
        project_slug="prolix",
        command="python m.py",
        argv=["python", "m.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
    )
    frag_path = cat / "runs" / "prolix" / f"run_{r.id}.parquet"
    _make_string_ts_fragment(r, frag_path, ["2026-10-13T17:34:39.200911+00:00"])

    mig = migrate_catalog(cat)
    assert mig.migrated == 1
    migrated_tbl = pq.read_table(frag_path)
    assert migrated_tbl.schema == COOL_SCHEMA


def test_log_mode_claim_register_skips_cool_fragment_scan(tmp_path: Path) -> None:
    from bathos.campaigns import create_campaign
    from bathos.runlog.index import connect_read
    from bathos.runlog.mode import cutover_marker_path
    from bathos.runlog.project_id import assign_project_id, register_main_root

    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True, capture_output=True)
    (ws / ".bth.toml").write_text(f'[project]\nslug = "proj"\nroot = "{ws}"\n')
    (ws / ".gitignore").write_text("/.bth/log/\n")
    assign_project_id(ws)
    register_main_root(ws)

    cat = tmp_path / "catalog"
    init_catalog(cat)
    cutover_marker_path(cat).write_text(
        json.dumps({"at": "2020-01-01T00:00:00Z", "bathos": "test", "attempt": "t", "segments": []})
    )

    # Plant a legacy cool fragment with a malformed timestamp in runs/ -- in log mode
    # register_claim uses index.db and does not scan legacy cool fragments.
    r_bad = Run(
        id="run-legacy-bad",
        project_slug="aminx",
        command="python x.py",
        argv=["python", "x.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
    )
    _make_string_ts_fragment(r_bad, cat / "runs" / "aminx" / "run_legacy_bad.parquet", ["not-a-ts"])

    db = connect_read(cat)
    try:
        camp = create_campaign(db, name="log-camp", project_slug="proj", mode="confirmation", catalog_dir=cat, cwd=ws)
    finally:
        db.close()

    claim_path = ws / "claim.bth.toml"
    claim_path.write_text(VALID_CLAIM_TOML)

    res = runner.invoke(
        app,
        [
            "claim",
            "register",
            str(claim_path),
            camp.id,
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert res.exit_code == 0, res.output
