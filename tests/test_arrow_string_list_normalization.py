"""Regression tests for #3738: Arrow string-list normalization across cool-tier fragments and readers."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos.anchor import AnchorRecord, read_anchor_fragments, write_anchor_fragment
from bathos.campaigns import add_run_to_campaign, create_campaign, review_campaign
from bathos.catalog import init_catalog, read_run_fragment, read_runs_report, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.ledger import AppendOnlyLedger, now_iso
from bathos.schema import (
    STRING_LIST_TYPE,
    UTC_TIMESTAMP_TYPE,
    Run,
    coerce_string_list,
    concat_tables_normalized,
    normalize_string_list_column,
)
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _make_foreign_fragment(
    base_run: Run,
    path: Path,
    *,
    tags_value: str = "[]",
    ts_value: str = "2026-10-13T17:34:39+00:00",
    argv_value: str | None = None,
    output_paths_value: str | None = None,
) -> None:
    """Write an aminx-style cool fragment with string-typed ``tags`` and ``timestamp``."""
    tbl = base_run.to_arrow()
    replacements: dict[str, tuple[pa.DataType, object, bool]] = {
        "tags": (pa.string(), tags_value, False),
        "timestamp": (pa.string(), ts_value, False),
    }
    if argv_value is not None:
        replacements["argv"] = (pa.string(), argv_value, False)
    if output_paths_value is not None:
        replacements["output_paths"] = (pa.string(), output_paths_value, False)

    for col_name, (dtype, val, nullable) in replacements.items():
        idx = tbl.schema.get_field_index(col_name)
        tbl = tbl.set_column(
            idx,
            pa.field(col_name, dtype, nullable=nullable),
            pa.array([val], type=dtype),
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, path)


def test_coerce_string_list_cases() -> None:
    assert coerce_string_list(None) == []
    assert coerce_string_list("[]") == []
    assert coerce_string_list('["a", "b"]') == ["a", "b"]
    assert coerce_string_list('["a", null, 42]') == ["a", "42"]
    assert coerce_string_list("") == []
    assert coerce_string_list("   ") == []
    assert coerce_string_list("foo") == ["foo"]
    assert coerce_string_list("a, b, , c") == ["a", "b", "c"]
    assert coerce_string_list('"foo"') == ["foo"]
    assert coerce_string_list('""') == []
    assert coerce_string_list('"a,b"') == ["a,b"]
    assert coerce_string_list('"unterminated') == ['"unterminated']
    assert coerce_string_list(["a", None, 123]) == ["a", "123"]
    assert coerce_string_list(("x", None, "y")) == ["x", "y"]

    with pytest.raises(ValueError):
        coerce_string_list("[bad")
    with pytest.raises(ValueError, match="JSON object"):
        coerce_string_list('{"a": 1}')
    with pytest.raises(TypeError):
        coerce_string_list(42)


def test_normalize_string_list_column_variants() -> None:
    # String column with varied serializations and nulls
    str_tbl = pa.table(
        {
            "id": ["1", "2", "3", "4", "5", "6"],
            "tags": pa.array(
                ["[]", '["a","b"]', "", "single", "x, y", None],
                type=pa.string(),
            ),
        }
    )
    norm_str = normalize_string_list_column(str_tbl, "tags")
    assert norm_str.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_str.column("tags").to_pylist() == [
        [],
        ["a", "b"],
        [],
        ["single"],
        ["x", "y"],
        None,
    ]

    # large_string
    large_str_tbl = pa.table(
        {"tags": pa.array(['["k"]', '"solo"'], type=pa.large_string())}
    )
    norm_large_str = normalize_string_list_column(large_str_tbl, "tags")
    assert norm_large_str.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_large_str.column("tags").to_pylist() == [["k"], ["solo"]]

    # dictionary-encoded string
    dict_tbl = pa.table(
        {
            "tags": pa.DictionaryArray.from_arrays(
                pa.array([0, 1, None], type=pa.int32()),
                pa.array(["[]", "alpha, beta"]),
            )
        }
    )
    norm_dict = normalize_string_list_column(dict_tbl, "tags")
    assert norm_dict.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_dict.column("tags").to_pylist() == [[], ["alpha", "beta"], None]

    # null-typed column
    null_tbl = pa.table({"tags": pa.nulls(2)})
    norm_null = normalize_string_list_column(null_tbl, "tags")
    assert norm_null.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_null.column("tags").to_pylist() == [None, None]

    # list<null>
    list_null_tbl = pa.table(
        {"tags": pa.array([[], None], type=pa.list_(pa.null()))}
    )
    norm_list_null = normalize_string_list_column(list_null_tbl, "tags")
    assert norm_list_null.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_list_null.column("tags").to_pylist() == [[], None]

    # large_list<string>
    large_list_tbl = pa.table(
        {"tags": pa.array([["a", "b"], None], type=pa.large_list(pa.string()))}
    )
    norm_large_list = normalize_string_list_column(large_list_tbl, "tags")
    assert norm_large_list.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_large_list.column("tags").to_pylist() == [["a", "b"], None]

    # fixed_size_list<string>
    fixed_list_tbl = pa.table(
        {"tags": pa.array([["u", "v"], None], type=pa.list_(pa.string(), 2))}
    )
    norm_fixed_list = normalize_string_list_column(fixed_list_tbl, "tags")
    assert norm_fixed_list.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_fixed_list.column("tags").to_pylist() == [["u", "v"], None]

    # 0-row table
    empty_tbl = pa.table({"tags": pa.array([], type=pa.string())})
    norm_empty = normalize_string_list_column(empty_tbl, "tags")
    assert norm_empty.schema.field("tags").type == STRING_LIST_TYPE
    assert norm_empty.num_rows == 0

    # Unsupported types -> ArrowTypeError
    with pytest.raises(pa.ArrowTypeError):
        normalize_string_list_column(
            pa.table({"tags": pa.array([1, 2], type=pa.int64())}), "tags"
        )
    with pytest.raises(pa.ArrowTypeError):
        normalize_string_list_column(
            pa.table({"tags": pa.array([[1]], type=pa.list_(pa.int64()))}), "tags"
        )

    # Malformed JSON list string -> ValueError
    with pytest.raises(ValueError):
        normalize_string_list_column(
            pa.table({"tags": pa.array(["[bad"], type=pa.string())}), "tags"
        )


def test_concat_tables_normalized_mixed_list_and_timestamp() -> None:
    t_list = pa.table(
        {
            "id": ["a"],
            "timestamp": pa.array([datetime(2026, 10, 13, 12, 0, tzinfo=UTC)], type=UTC_TIMESTAMP_TYPE),
            "tags": pa.array([["t1", "t2"]], type=STRING_LIST_TYPE),
            "argv": pa.array([["python", "a.py"]], type=STRING_LIST_TYPE),
            "output_paths": pa.array([["out.json"]], type=STRING_LIST_TYPE),
        }
    )
    t_str = pa.table(
        {
            "id": ["b"],
            "timestamp": pa.array(["2026-10-13T17:34:39+00:00"], type=pa.string()),
            "tags": pa.array(['["foreign"]'], type=pa.string()),
            "argv": pa.array(['["python", "b.py"]'], type=pa.string()),
            "output_paths": pa.array(["[]"], type=pa.string()),
        }
    )

    # Auto-detection (string_list_columns=())
    auto_combined = concat_tables_normalized([t_list, t_str])
    assert auto_combined.schema.field("timestamp").type == UTC_TIMESTAMP_TYPE
    assert auto_combined.schema.field("tags").type == STRING_LIST_TYPE
    assert auto_combined.schema.field("argv").type == STRING_LIST_TYPE
    assert auto_combined.schema.field("output_paths").type == STRING_LIST_TYPE
    assert auto_combined.column("tags").to_pylist() == [["t1", "t2"], ["foreign"]]

    # Explicit string_list_columns even when all tables are string-typed
    t_str_only = pa.table(
        {
            "id": ["c"],
            "timestamp": pa.array(["2026-10-13T18:00:00Z"], type=pa.string()),
            "tags": pa.array(["[]"], type=pa.string()),
            "argv": pa.array(["python, c.py"], type=pa.string()),
            "output_paths": pa.array(["out/c.txt"], type=pa.string()),
        }
    )
    explicit_combined = concat_tables_normalized(
        [t_str, t_str_only],
        string_list_columns=("tags", "argv", "output_paths"),
    )
    assert explicit_combined.schema.field("tags").type == STRING_LIST_TYPE
    assert explicit_combined.column("tags").to_pylist() == [["foreign"], []]
    assert explicit_combined.column("argv").to_pylist() == [["python", "b.py"], ["python", "c.py"]]
    assert explicit_combined.column("output_paths").to_pylist() == [[], ["out/c.txt"]]


def test_run_to_and_from_arrow_coerces_string_lists() -> None:
    run = Run(
        project_slug="prolix",
        command="python run.py",
        argv="python, run.py",  # type: ignore[arg-type]
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        output_paths='["out/a.json"]',  # type: ignore[arg-type]
        tags="alpha, beta",  # type: ignore[arg-type]
    )
    tbl = run.to_arrow()
    assert tbl.schema.field("tags").type == STRING_LIST_TYPE
    assert tbl.column("tags").to_pylist() == [["alpha", "beta"]]
    assert tbl.column("argv").to_pylist() == [["python", "run.py"]]
    assert tbl.column("output_paths").to_pylist() == [["out/a.json"]]

    pydict = tbl.to_pydict()
    pydict["tags"] = ['["gamma"]']
    pydict["argv"] = [None]
    pydict["output_paths"] = ["out/b.json"]
    decoded = Run.from_arrow_row(pydict, 0)
    assert decoded.tags == ["gamma"]
    assert decoded.argv == []
    assert decoded.output_paths == ["out/b.json"]


def test_campaign_review_e2e_with_foreign_string_tags_fragment(tmp_path: Path) -> None:
    """End-to-end: bth campaign review, review_campaign, read_runs_report, read_run_fragment, compact."""
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, name="camp-3738", project_slug="prolix", mode="exploration")
        campaign_id = camp.id
    finally:
        db.close()

    base_ts = datetime(2026, 10, 13, 18, 0, tzinfo=UTC)
    run_ids: list[str] = []
    for idx in range(2):
        r = Run(
            id=f"run-prolix-{idx}",
            project_slug="prolix",
            command=f"python exp_{idx}.py",
            argv=["python", f"exp_{idx}.py"],
            git_hash="abc123",
            git_branch="main",
            git_dirty=False,
            timestamp=base_ts + timedelta(minutes=idx),
            status="completed",
            exit_code=0,
            outcome="pass",
            tags=["prolix", f"step-{idx}"],
            campaign_id=campaign_id,
        )
        write_run(r, cat)
        run_ids.append(r.id)

    # Foreign aminx-style fragment with pa.string() tags (nullable=False) & pa.string() timestamp
    r_foreign = Run(
        id="run-aminx-foreign",
        project_slug="aminx",
        command="python foreign.py",
        argv=["python", "foreign.py"],
        git_hash="def456",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
    )
    _make_foreign_fragment(
        r_foreign,
        cat / "runs" / "aminx" / f"run_{r_foreign.id}.parquet",
        tags_value="[]",
        ts_value="2026-10-13T17:34:39+00:00",
        argv_value='["python", "foreign.py"]',
        output_paths_value="[]",
    )

    # read_runs_report & read_run_fragment handle both list-typed and string-typed fragments
    runs, corrupt = read_runs_report(cat)
    assert corrupt == []
    assert {r.id for r in runs} == {"run-prolix-0", "run-prolix-1", "run-aminx-foreign"}
    foreign_loaded = read_run_fragment(cat, "run-aminx-foreign")
    assert foreign_loaded is not None
    assert foreign_loaded.tags == []
    assert foreign_loaded.argv == ["python", "foreign.py"]
    assert foreign_loaded.timestamp == datetime(2026, 10, 13, 17, 34, 39, tzinfo=UTC)

    # compact ingests all 3 fragments cleanly
    compact_res = compact(cat)
    assert compact_res.ingested == 3
    assert compact_res.corrupt_fragments == []

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        for rid in run_ids:
            add_run_to_campaign(db, campaign_id, rid)
        review = review_campaign(db, campaign_id, catalog_dir=cat)
        assert "error" not in review
        assert review["outcome_distribution"].get("pass") == 2
    finally:
        db.close()

    # In-process CLI invocation
    cli_res = runner.invoke(
        app,
        ["campaign", "review", campaign_id, "--catalog-dir", str(cat)],
    )
    assert cli_res.exit_code == 0, cli_res.output

    # Subprocess CLI invocation matching console_script entry point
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
            "campaign",
            "review",
            campaign_id,
            "--catalog-dir",
            str(cat),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_anchor_read_fragments_normalizes_mixed_columns(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    cat.mkdir()

    rec1 = AnchorRecord(
        path="figs/a.svg",
        sha256="a" * 64,
        kind="figure",
        label="fig-a",
        content_hash="1" * 64,
        campaign_id="camp-1",
        anchored_at="2026-10-13T17:00:00+00:00",
    )
    write_anchor_fragment(rec1, cat)

    # Second fragment with an extra string-typed list column + null-typed label
    frag_dir = cat / "anchors"
    tbl2 = pa.table(
        {
            "id": pa.array(["frag-2"], type=pa.string()),
            "path": pa.array(["figs/b.svg"], type=pa.string()),
            "sha256": pa.array(["b" * 64], type=pa.string()),
            "kind": pa.array(["figure"], type=pa.string()),
            "label": pa.nulls(1),
            "content_hash": pa.array(["2" * 64], type=pa.string()),
            "campaign_id": pa.array(["camp-1"], type=pa.string()),
            "anchored_at": pa.array(["2026-10-13T18:00:00+00:00"], type=pa.string()),
            "tags": pa.array(["[]"], type=pa.string()),
        }
    )
    pq.write_table(tbl2, frag_dir / "anchor_frag-2.parquet")

    # Third fragment with list<string> tags so auto-detection triggers across anchors
    tbl3 = pa.table(
        {
            "id": pa.array(["frag-3"], type=pa.string()),
            "path": pa.array(["figs/c.svg"], type=pa.string()),
            "sha256": pa.array(["c" * 64], type=pa.string()),
            "kind": pa.array(["figure"], type=pa.string()),
            "label": pa.array(["fig-c"], type=pa.string()),
            "content_hash": pa.array(["3" * 64], type=pa.string()),
            "campaign_id": pa.array(["camp-1"], type=pa.string()),
            "anchored_at": pa.array(["2026-10-13T19:00:00+00:00"], type=pa.string()),
            "tags": pa.array([["anchor"]], type=STRING_LIST_TYPE),
        }
    )
    pq.write_table(tbl3, frag_dir / "anchor_frag-3.parquet")

    records = read_anchor_fragments(cat)
    assert {r.path for r in records} == {"figs/a.svg", "figs/b.svg", "figs/c.svg"}
    by_path = {r.path: r for r in records}
    assert by_path["figs/b.svg"].label is None
    assert by_path["figs/c.svg"].label == "fig-c"


@dataclass(frozen=True)
class _ListLedgerRecord:
    id: str
    tags: list[str]
    created_at: str = field(default_factory=now_iso)


def test_ledger_read_fragments_normalizes_string_list_and_null_columns(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    cat.mkdir()

    schema = pa.schema(
        [
            pa.field("id", pa.string()),
            pa.field("tags", STRING_LIST_TYPE),
            pa.field("created_at", pa.string()),
        ]
    )
    ledger: AppendOnlyLedger[_ListLedgerRecord] = AppendOnlyLedger(
        table_name="list_ledger",
        fragments_dirname="list_frags",
        fragment_prefix="rec",
        pk_col="id",
        order_col="created_at",
        columns=("id", "tags", "created_at"),
        fragment_schema=schema,
        runlog_kind="list_ledger.recorded",
        telemetry_prefix="list_ledger",
        connect_fn=lambda c: duckdb.connect(str(Path(c) / "bathos.db")),
        record_from_values=lambda v: _ListLedgerRecord(
            id=v["id"],
            tags=coerce_string_list(v["tags"]),
            created_at=v["created_at"],
        ),
        append_event_fields=lambda r: {"id": r.id},
    )

    ledger.write_fragment(
        _ListLedgerRecord(id="r1", tags=["one", "two"], created_at="2026-10-13T17:00:00+00:00"),
        cat,
    )

    frag_dir = ledger.fragments_dir(cat)
    # String-typed tags fragment (would fail naive permissive concat)
    pq.write_table(
        pa.table(
            {
                "id": pa.array(["r2"], type=pa.string()),
                "tags": pa.array(['["three", "four"]'], type=pa.string()),
                "created_at": pa.array(["2026-10-13T18:00:00+00:00"], type=pa.string()),
            }
        ),
        frag_dir / "rec_r2.parquet",
    )
    # Null-typed tags fragment
    pq.write_table(
        pa.table(
            {
                "id": pa.array(["r3"], type=pa.string()),
                "tags": pa.nulls(1),
                "created_at": pa.array(["2026-10-13T19:00:00+00:00"], type=pa.string()),
            }
        ),
        frag_dir / "rec_r3.parquet",
    )

    records = ledger.read_fragments(cat)
    by_id = {r.id: r for r in records}
    assert set(by_id) == {"r1", "r2", "r3"}
    assert by_id["r1"].tags == ["one", "two"]
    assert by_id["r2"].tags == ["three", "four"]
    assert by_id["r3"].tags == []
