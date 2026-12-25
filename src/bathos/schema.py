from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc

CURRENT_SCHEMA_VERSION = "22"
UTC_TIMESTAMP_TYPE = pa.timestamp("us", tz="UTC")
STRING_LIST_TYPE = pa.list_(pa.string())


def coerce_string_list(value: object) -> list[str]:
    """Coerce None, list/tuple, or serialized string into a ``list[str]``."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith("["):
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError(f"Expected JSON list, got {type(parsed).__name__}: {raw!r}")
            return [str(item) for item in parsed if item is not None]
        if raw.startswith("{"):
            raise ValueError(f"Expected list or string, got JSON object: {raw!r}")
        if raw.startswith('"') and raw.endswith('"'):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, str):
                return [parsed] if parsed else []
        if "," in raw:
            return [part.strip() for part in raw.split(",") if part.strip()]
        return [raw]
    raise TypeError(f"Expected list, tuple, str, or None, got {type(value).__name__}")


def coerce_utc_timestamp(value: datetime | str) -> datetime:
    """Parse an ISO-8601 string or normalize a datetime into a UTC-aware datetime."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Empty timestamp string")
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    raise TypeError(f"Expected datetime or ISO-8601 str, got {type(value).__name__}")


def normalize_timestamp_column(table: pa.Table, col_name: str = "timestamp") -> pa.Table:
    """Coerce *col_name* in *table* to ``pa.timestamp("us", tz="UTC")`` if present.

    Handles ISO-8601 strings (``Z``, ``+00:00``, offsets, naive strings -> UTC),
    naive or other-unit/tz Arrow timestamps, null-typed columns, and 0-row tables.
    Raises ``ValueError`` on malformed non-timestamp strings and ``pa.ArrowTypeError``
    on unsupported non-timestamp column types.
    """
    if col_name not in table.column_names:
        return table
    idx = table.schema.get_field_index(col_name)
    field_obj = table.schema.field(idx)
    if field_obj.type == UTC_TIMESTAMP_TYPE:
        return table

    target_field = pa.field(col_name, UTC_TIMESTAMP_TYPE, nullable=field_obj.nullable)
    if table.num_rows == 0:
        return table.set_column(idx, target_field, pa.array([], type=UTC_TIMESTAMP_TYPE))

    col = table.column(idx)
    if pa.types.is_dictionary(field_obj.type):
        val_type = field_obj.type.value_type
        decoded = pc.cast(col, val_type)
        table = table.set_column(
            idx, pa.field(col_name, val_type, nullable=field_obj.nullable), decoded
        )
        field_obj = table.schema.field(idx)
        col = table.column(idx)
        if field_obj.type == UTC_TIMESTAMP_TYPE:
            return table

    if pa.types.is_null(field_obj.type):
        return table.set_column(
            idx,
            pa.field(col_name, UTC_TIMESTAMP_TYPE, nullable=True),
            pa.nulls(table.num_rows, type=UTC_TIMESTAMP_TYPE),
        )

    if pa.types.is_timestamp(field_obj.type):
        if field_obj.type.tz is None:
            col_us = (
                col
                if field_obj.type.unit == "us"
                else pc.cast(col, pa.timestamp("us"), safe=False)
            )
            converted = getattr(pc, "assume_timezone")(col_us, "UTC")
        else:
            converted = pc.cast(col, UTC_TIMESTAMP_TYPE, safe=False)
        return table.set_column(idx, target_field, converted)

    if pa.types.is_string(field_obj.type) or pa.types.is_large_string(field_obj.type):
        parsed = [None if v is None else coerce_utc_timestamp(v) for v in col.to_pylist()]
        arr = pa.array(parsed, type=UTC_TIMESTAMP_TYPE)
        return table.set_column(idx, target_field, arr)

    raise pa.ArrowTypeError(
        f"Cannot normalize column {col_name!r} of type {field_obj.type} to {UTC_TIMESTAMP_TYPE}"
    )


def normalize_string_list_column(table: pa.Table, col_name: str) -> pa.Table:
    """Coerce *col_name* in *table* to ``pa.list_(pa.string())`` if present.

    Handles string/large_string (via :func:`coerce_string_list`), dictionary-encoded
    columns, null-typed columns, list/large_list/fixed_size_list with string,
    large_string, or null value types, and 0-row tables.
    """
    if col_name not in table.column_names:
        return table
    idx = table.schema.get_field_index(col_name)
    field_obj = table.schema.field(idx)
    if field_obj.type == STRING_LIST_TYPE:
        return table

    target_field = pa.field(col_name, STRING_LIST_TYPE, nullable=field_obj.nullable)
    if table.num_rows == 0:
        return table.set_column(idx, target_field, pa.array([], type=STRING_LIST_TYPE))

    col = table.column(idx)
    if pa.types.is_dictionary(field_obj.type):
        val_type = field_obj.type.value_type
        decoded = pc.cast(col, val_type)
        table = table.set_column(
            idx, pa.field(col_name, val_type, nullable=field_obj.nullable), decoded
        )
        field_obj = table.schema.field(idx)
        col = table.column(idx)
        if field_obj.type == STRING_LIST_TYPE:
            return table

    ftype = field_obj.type
    if pa.types.is_null(ftype):
        return table.set_column(
            idx,
            pa.field(col_name, STRING_LIST_TYPE, nullable=True),
            pa.nulls(table.num_rows, type=STRING_LIST_TYPE),
        )

    if (
        pa.types.is_list(ftype)
        or pa.types.is_large_list(ftype)
        or pa.types.is_fixed_size_list(ftype)
    ):
        if pa.types.is_string(ftype.value_type) or pa.types.is_large_string(ftype.value_type):
            converted = pc.cast(col, STRING_LIST_TYPE)
        elif pa.types.is_null(ftype.value_type):
            converted = pa.array(
                [None if v is None else [] for v in col.to_pylist()],
                type=STRING_LIST_TYPE,
            )
        else:
            raise pa.ArrowTypeError(
                f"Cannot normalize column {col_name!r} of type {ftype} to {STRING_LIST_TYPE}"
            )
        return table.set_column(idx, target_field, converted)

    if pa.types.is_string(ftype) or pa.types.is_large_string(ftype):
        parsed = [None if v is None else coerce_string_list(v) for v in col.to_pylist()]
        arr = pa.array(parsed, type=STRING_LIST_TYPE)
        return table.set_column(idx, target_field, arr)

    raise pa.ArrowTypeError(
        f"Cannot normalize column {col_name!r} of type {ftype} to {STRING_LIST_TYPE}"
    )


def concat_tables_normalized(
    tables: list[pa.Table],
    *,
    timestamp_columns: Sequence[str] = ("timestamp",),
    string_list_columns: Sequence[str] = (),
    promote_options: str = "permissive",
) -> pa.Table:
    """Normalize timestamp and string-list columns across *tables* before ``pa.concat_tables``.

    PyArrow's ``promote_options="permissive"`` does not coerce ``string`` <->
    ``timestamp[us, tz=UTC]`` or ``string`` <-> ``list<string>``. Any column listed in
    *timestamp_columns* (or typed as ``pa.timestamp`` in any table) is normalized to
    ``pa.timestamp("us", tz="UTC")``, and any column listed in *string_list_columns*
    (or typed as a string list in any table) is normalized to ``pa.list_(pa.string())``
    before concatenation.
    """
    ts_cols = set(timestamp_columns)
    list_cols = set(string_list_columns)
    for tbl in tables:
        for field_obj in tbl.schema:
            ftype = (
                field_obj.type.value_type
                if pa.types.is_dictionary(field_obj.type)
                else field_obj.type
            )
            if pa.types.is_timestamp(ftype):
                ts_cols.add(field_obj.name)
            elif (
                pa.types.is_list(ftype)
                or pa.types.is_large_list(ftype)
                or pa.types.is_fixed_size_list(ftype)
            ) and (
                pa.types.is_string(ftype.value_type)
                or pa.types.is_large_string(ftype.value_type)
            ):
                list_cols.add(field_obj.name)

    normalized: list[pa.Table] = []
    for tbl in tables:
        cur = tbl
        for col_name in sorted(ts_cols):
            if col_name in cur.column_names:
                cur = normalize_timestamp_column(cur, col_name)
        for col_name in sorted(list_cols - ts_cols):
            if col_name in cur.column_names:
                cur = normalize_string_list_column(cur, col_name)
        normalized.append(cur)

    return pa.concat_tables(normalized, promote_options=promote_options)

# Format validator for stage_name values — used by linter.check_canonical_stage_names.
# Enforcement at parse time uses CANONICAL_STAGES set-membership (parse_sidecar); this
# regex validates free-form stage names entered via other paths.
STAGE_NAME_REGEX = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")


def _validate_stage_name(name: str | None) -> bool:
    """Return True if name is a valid stage_name (lowercase kebab-case, 3-40 chars)."""
    if name is None:
        return True
    if not isinstance(name, str) or len(name) < 3 or len(name) > 40:
        return False
    return bool(STAGE_NAME_REGEX.match(name))


COOL_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("project_slug", pa.string()),
        pa.field("command", pa.string()),
        pa.field("argv", pa.list_(pa.string())),
        pa.field("git_hash", pa.string()),
        pa.field("git_branch", pa.string()),
        pa.field("git_dirty", pa.bool_()),
        pa.field("timestamp", pa.timestamp("us", tz="UTC")),
        pa.field("duration_s", pa.float64()),
        pa.field("exit_code", pa.int32()),
        pa.field("status", pa.string()),
        pa.field("output_paths", pa.list_(pa.string())),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("schema_version", pa.string()),
        pa.field("slurm_job_id", pa.string()),
        pa.field("slurm_array_task_id", pa.string()),
        pa.field("hostname", pa.string()),
        pa.field("outcome", pa.string()),
        pa.field("sidecar_sha256", pa.string()),
        pa.field("sidecar_path", pa.string()),
        pa.field("parent_run_id", pa.string()),
        pa.field("agent_mode", pa.string()),
        pa.field("sidecar_mode", pa.string()),
        pa.field("outcome_is_residual", pa.bool_()),
        pa.field("skill_sha256", pa.string()),
        pa.field("campaign_id", pa.string()),
        pa.field("script_sha256", pa.string()),
        pa.field("postmortem_status", pa.string()),
        pa.field("postmortem_override", pa.string()),
        pa.field("postmortem_verdict_override", pa.string()),
        pa.field("postmortem_author", pa.string()),
        pa.field("postmortem_path", pa.string()),
        pa.field("postmortem_hypothesis_status", pa.string()),
        pa.field("postmortem_has_anomalies", pa.bool_()),
        pa.field("postmortem_summary", pa.string()),
        pa.field("postmortem_asset_links", pa.string()),
        pa.field("manifest_sha256", pa.string()),
        pa.field("manifest_path", pa.string()),
        pa.field("outcome_error_reason", pa.string()),
        pa.field("adversarial_check_status", pa.string()),
        pa.field("stage_name", pa.string()),
        pa.field("claim_discriminates", pa.string(), nullable=True),
        pa.field("claim_isolates", pa.string(), nullable=True),
        pa.field("parity_run_type", pa.string(), nullable=True),
        pa.field("seed", pa.int64(), nullable=True),
        pa.field("baseline_hpo_trials", pa.int64(), nullable=True),
        pa.field("baseline_hpo_compute_budget", pa.float64(), nullable=True),
        pa.field("stdout_sha256", pa.string(), nullable=True),
        pa.field("component_id", pa.string(), nullable=True),
        pa.field("component_sidecar_sha256", pa.string(), nullable=True),
        pa.field("differential_status", pa.string(), nullable=True),
        pa.field("differential_off_value", pa.string(), nullable=True),
        pa.field("differential_on_value", pa.string(), nullable=True),
        pa.field("differential_effect", pa.float64(), nullable=True),
        pa.field("dependency_lock_sha256", pa.string(), nullable=True),
        pa.field("adversarial_check_result", pa.string(), nullable=True),
        pa.field("git_dirty_content_id", pa.string(), nullable=True),
        pa.field("git_provenance_source", pa.string(), nullable=True),
        # v16 (debt #1940): metadata/output_metadata were WARM-only -- Run.to_arrow()
        # silently dropped both, so runs.metadata was always "{}" after bth compact
        # regardless of what the script actually emitted. Persisting them through the
        # cool fragment closes that gap; old fragments lacking these columns are handled
        # by pa.concat_tables(..., promote_options="permissive") in catalog.read_runs_report
        # plus the _migrate_v15 default below.
        pa.field("metadata", pa.string(), nullable=True),
        pa.field("output_metadata", pa.string(), nullable=True),
        # v17 (spec 261015_exploratory-mode-contract §3.1): written at run time, immutable.
        pa.field("epistemic_class", pa.string(), nullable=True),
        pa.field("tentative_outcome", pa.string(), nullable=True),
        pa.field("agent_session", pa.string(), nullable=True),
        # v18 (debt #2946): JSON object of flat per-package provenance keys, or null.
        pa.field("dependency_provenance", pa.string(), nullable=True),
        # v20 (spec 261106): 4-tier resolved toolchain version source.
        pa.field("toolchain_version_source", pa.string(), nullable=True),
        # v21 (WP12a, spec 261123 §6): runtime-environment capture. The blob lives in the parity
        # store when one is configured; env_blob_inline carries it otherwise.
        pa.field("env_blob_sha256", pa.string(), nullable=True),
        pa.field("env_completeness", pa.string(), nullable=True),
        pa.field("env_blob_inline", pa.string(), nullable=True),
        # v21 (WP12a): input digests (populated by step 4, not yet built); WP19 prereg columns.
        pa.field("input_digests", pa.string(), nullable=True),
        pa.field("prereg_status", pa.string(), nullable=True),
        pa.field("declaration_blob_sha256", pa.string(), nullable=True),
        # v22 (#2677): catalog-backed coverage/power validation run marker.
        pa.field("coverage_run_type", pa.string(), nullable=True),
    ]
)

WARM_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("project_slug", pa.string()),
        pa.field("command", pa.string()),
        pa.field("argv", pa.list_(pa.string())),
        pa.field("git_hash", pa.string()),
        pa.field("git_branch", pa.string()),
        pa.field("git_dirty", pa.bool_()),
        pa.field("timestamp", pa.timestamp("us", tz="UTC")),
        pa.field("duration_s", pa.float64()),
        pa.field("exit_code", pa.int32()),
        pa.field("status", pa.string()),
        pa.field("output_paths", pa.list_(pa.string())),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("schema_version", pa.string()),
        pa.field("slurm_job_id", pa.string()),
        pa.field("slurm_array_task_id", pa.string()),
        pa.field("hostname", pa.string()),
        pa.field("metadata", pa.string()),
        pa.field("outcome", pa.string()),
        pa.field("output_metadata", pa.string()),
        pa.field("sidecar_sha256", pa.string()),
        pa.field("sidecar_path", pa.string()),
        pa.field("parent_run_id", pa.string()),
        pa.field("agent_mode", pa.string()),
        pa.field("sidecar_mode", pa.string()),
        pa.field("outcome_is_residual", pa.bool_()),
        pa.field("skill_sha256", pa.string()),
        pa.field("campaign_id", pa.string()),
        pa.field("script_sha256", pa.string()),
        pa.field("postmortem_status", pa.string()),
        pa.field("postmortem_override", pa.string()),
        pa.field("postmortem_verdict_override", pa.string()),
        pa.field("postmortem_author", pa.string()),
        pa.field("postmortem_path", pa.string()),
        pa.field("postmortem_hypothesis_status", pa.string()),
        pa.field("postmortem_has_anomalies", pa.bool_()),
        pa.field("postmortem_summary", pa.string()),
        pa.field("postmortem_asset_links", pa.string()),
        pa.field("manifest_sha256", pa.string()),
        pa.field("manifest_path", pa.string()),
        pa.field("outcome_error_reason", pa.string()),
        pa.field("adversarial_check_status", pa.string()),
        pa.field("stage_name", pa.string()),
        pa.field("claim_discriminates", pa.string(), nullable=True),
        pa.field("claim_isolates", pa.string(), nullable=True),
        pa.field("parity_run_type", pa.string(), nullable=True),
        pa.field("seed", pa.int64(), nullable=True),
        pa.field("baseline_hpo_trials", pa.int64(), nullable=True),
        pa.field("baseline_hpo_compute_budget", pa.float64(), nullable=True),
        pa.field("stdout_sha256", pa.string(), nullable=True),
        pa.field("component_id", pa.string(), nullable=True),
        pa.field("component_sidecar_sha256", pa.string(), nullable=True),
        pa.field("differential_status", pa.string(), nullable=True),
        pa.field("differential_off_value", pa.string(), nullable=True),
        pa.field("differential_on_value", pa.string(), nullable=True),
        pa.field("differential_effect", pa.float64(), nullable=True),
        pa.field("dependency_lock_sha256", pa.string(), nullable=True),
        pa.field("adversarial_check_result", pa.string(), nullable=True),
        pa.field("git_dirty_content_id", pa.string(), nullable=True),
        pa.field("git_provenance_source", pa.string(), nullable=True),
        # v17 (spec §3.1)
        pa.field("epistemic_class", pa.string(), nullable=True),
        pa.field("tentative_outcome", pa.string(), nullable=True),
        pa.field("agent_session", pa.string(), nullable=True),
        # v18 (debt #2946): JSON object of flat per-package provenance keys, or null.
        pa.field("dependency_provenance", pa.string(), nullable=True),
        # v20 (spec 261106): 4-tier resolved toolchain version source.
        pa.field("toolchain_version_source", pa.string(), nullable=True),
        # v21 (WP12a): see COOL_SCHEMA.
        pa.field("env_blob_sha256", pa.string(), nullable=True),
        pa.field("env_completeness", pa.string(), nullable=True),
        pa.field("env_blob_inline", pa.string(), nullable=True),
        pa.field("input_digests", pa.string(), nullable=True),
        pa.field("prereg_status", pa.string(), nullable=True),
        pa.field("declaration_blob_sha256", pa.string(), nullable=True),
        # v22 (#2677): catalog-backed coverage/power validation run marker.
        pa.field("coverage_run_type", pa.string(), nullable=True),
    ]
)


def run_failed_reason(status: object, exit_code: object, override: object = None) -> str | None:
    """Why a run is failed (so it is never scored as a pass or used as evidence), else None.

    A failed run is one whose status is neither ``completed`` nor empty, or whose recorded exit
    code is not 0, whatever its status says (-1 means no exit code was recorded). A post-mortem ``verdict_override`` rewrites the outcome and leaves the status, so an
    overridden failed run is still failed; the reason says so.
    """
    state = str(status or "").strip()
    if state in ("", "completed") and exit_code in (None, 0, -1):
        return None
    reason = f"it did not complete (status={state or 'unrecorded'}, exit_code={exit_code})"
    label = str(override or "").strip()
    if label and label != "none":
        reason += (
            f"; its post-mortem verdict_override={label!r} is recorded, but an override does not "
            "make a failed run evidence"
        )
    return reason


def lookup_run_failed_reason(db: Any, run_id: str, table: str = "runs") -> str | None:
    """:func:`run_failed_reason` for one stored run; None when the row or columns are absent."""
    for columns in ("status, exit_code, postmortem_verdict_override", "status, exit_code", "status"):
        try:
            row = db.execute(f"SELECT {columns} FROM {table} WHERE id = ?", [run_id]).fetchone()
        except Exception:  # noqa: BLE001 - older tables lack some columns
            continue
        if not row:
            return None
        return run_failed_reason(*row, *([None] * (3 - len(row))))
    return None


def capped_evalue_sql(runs_alias: str = "r", evalue: str = "cr.evalue") -> str:
    """SQL for an e-value that never counts a failed run in favour of the hypothesis.

    Applied where stored values are read, so runs stored before this rule and imported runs that
    carry their own e-value are covered. Mirrors :func:`run_failed_reason`.
    """
    a = runs_alias
    return (
        f"CASE WHEN COALESCE({a}.status, '') NOT IN ('', 'completed') "
        f"OR COALESCE({a}.exit_code, 0) NOT IN (0, -1) "
        f"THEN LEAST({evalue}, 1.0) ELSE {evalue} END"
    )


@dataclass
class Run:
    project_slug: str
    command: str
    argv: list[str]
    git_hash: str
    git_branch: str
    git_dirty: bool
    id: str = field(default_factory=lambda: str(uuid4()))
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    duration_s: float = 0.0
    exit_code: int = -1
    status: str = "running"
    output_paths: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    schema_version: str = CURRENT_SCHEMA_VERSION
    slurm_job_id: str = ""
    slurm_array_task_id: str = ""
    hostname: str = ""
    metadata: str = "{}"
    output_metadata: str = "[]"
    outcome: str = ""
    sidecar_sha256: str = ""
    sidecar_path: str = ""
    parent_run_id: str = ""
    agent_mode: str = ""
    sidecar_mode: str = ""
    outcome_is_residual: bool = False
    skill_sha256: str = ""
    campaign_id: str = ""
    script_sha256: str = ""
    postmortem_status: str = "unassigned"
    postmortem_override: str = "none"
    postmortem_verdict_override: str = "none"
    postmortem_author: str = ""
    postmortem_path: str = ""
    postmortem_hypothesis_status: str = "unassigned"
    postmortem_has_anomalies: bool = False
    postmortem_summary: str = ""
    postmortem_asset_links: str = "{}"
    manifest_sha256: str = ""
    manifest_path: str = ""
    outcome_error_reason: str = ""
    adversarial_check_status: str = ""
    stage_name: str | None = None
    claim_discriminates: str | None = None
    claim_isolates: str | None = None
    parity_run_type: str | None = None
    seed: int | None = None
    baseline_hpo_trials: int | None = None
    baseline_hpo_compute_budget: float | None = None
    stdout_sha256: str | None = None
    component_id: str | None = None
    component_sidecar_sha256: str | None = None
    differential_status: str | None = None
    differential_off_value: str | None = None
    differential_on_value: str | None = None
    differential_effect: float | None = None
    dependency_lock_sha256: str | None = None
    #: v14. Outcome of EVALUATING the selected branch's adversarial_check:
    #: "passed" | "fired" | None. Distinct from `adversarial_check_status`, which records
    #: only whether the field was DECLARED (present/missing/n/a) -- a declaration fact, not
    #: a measurement. Overloading that column would make every pre-v14 row unreadable.
    adversarial_check_result: str | None = None
    #: v15. Dirty content identifier: "tree:<40hex>" | "diff-sha256:<64hex>" | None.
    #: From myxcel provenance capture: identifies the state of uncommitted edits.
    git_dirty_content_id: str | None = None
    #: v15. Source of git provenance: "git" | "myxcel-env" | "myxcel-sidecar" | "none",
    #: or (cisternal>=0.1.1a8) "unverified-env" | "unverified-sidecar" when a channel
    #: claimed a sha that its tree manifest could not verify -- git_hash is then "unknown".
    #: Indicates which channel provided the git_hash and git_branch values.
    git_provenance_source: str | None = None
    #: v17 (spec 261015 §3.1). Epistemic class of the run, written at run time, immutable.
    epistemic_class: str | None = None
    #: v17. Tentative outcome recorded alongside an exploratory run, immutable.
    tentative_outcome: str | None = None
    #: v17. Agent session identifier that produced the run, immutable.
    agent_session: str | None = None
    #: v18 (debt #2946). JSON object of flat scalar keys describing each `track_packages`
    #: dependency (`<pkg>_version`, `<pkg>_wheel_sha256`, `<pkg>_source_commit`,
    #: `<pkg>_module_in_dist`, ...; see bathos.dependency_provenance). None when the
    #: project tracks no packages -- distinct from a tracked package whose values are "unknown".
    dependency_provenance: str | None = None
    #: v20 (spec 261106). Resolved toolchain version source:
    #: "recorded" | "verified-from-lock" | "inferred-from-commit" | "unknown" | None.
    toolchain_version_source: str | None = None
    #: v21 (WP12a, spec 261123 §6). sha256 of the canonical env blob (`bathos.env_capture`).
    env_blob_sha256: str | None = None
    #: v21. "complete" | "partial" | "off" (capture disabled by `[provenance] env_capture`).
    env_completeness: str | None = None
    #: v21. The canonical env blob itself, only when no parity store took it.
    env_blob_inline: str | None = None
    #: v21. JSON object of declared-input digests. Null until WP12a step 4 (no declaration yet).
    input_digests: str | None = None
    #: v21 (WP19). prereg_status at launch; null until WP19 populates it.
    prereg_status: str | None = None
    #: v21 (WP19). Declaration blob sha256 at launch; null until WP19 populates it.
    declaration_blob_sha256: str | None = None
    #: v22 (#2677). 'coverage_validation' | 'power_validation' | None.
    coverage_run_type: str | None = None
    #: Cross-host bundle import provenance (spec 261125, index-folded from import_receipts).
    imported_from_host: str | None = None
    imported_at: str | None = None
    import_method: str | None = None
    bundle_sha256: str | None = None

    def to_arrow(self) -> pa.Table:
        ts = coerce_utc_timestamp(self.timestamp)
        return pa.table(
            {
                "id": [self.id],
                "project_slug": [self.project_slug],
                "command": [self.command],
                "argv": [coerce_string_list(self.argv)],
                "git_hash": [self.git_hash],
                "git_branch": [self.git_branch],
                "git_dirty": [self.git_dirty],
                "timestamp": pa.array([ts], type=UTC_TIMESTAMP_TYPE),
                "duration_s": [self.duration_s],
                "exit_code": [self.exit_code],
                "status": [self.status],
                "output_paths": [coerce_string_list(self.output_paths)],
                "tags": [coerce_string_list(self.tags)],
                "schema_version": [self.schema_version],
                "slurm_job_id": [self.slurm_job_id],
                "slurm_array_task_id": [self.slurm_array_task_id],
                "hostname": [self.hostname],
                "outcome": [self.outcome],
                "sidecar_sha256": [self.sidecar_sha256],
                "sidecar_path": [self.sidecar_path],
                "parent_run_id": [self.parent_run_id],
                "agent_mode": [self.agent_mode],
                "sidecar_mode": [self.sidecar_mode],
                "outcome_is_residual": [self.outcome_is_residual],
                "skill_sha256": [self.skill_sha256],
                "campaign_id": [self.campaign_id],
                "script_sha256": [self.script_sha256],
                "postmortem_status": [self.postmortem_status],
                "postmortem_override": [self.postmortem_override],
                "postmortem_verdict_override": [self.postmortem_verdict_override],
                "postmortem_author": [self.postmortem_author],
                "postmortem_path": [self.postmortem_path],
                "postmortem_hypothesis_status": [self.postmortem_hypothesis_status],
                "postmortem_has_anomalies": [self.postmortem_has_anomalies],
                "postmortem_summary": [self.postmortem_summary],
                "postmortem_asset_links": [self.postmortem_asset_links],
                "manifest_sha256": [self.manifest_sha256],
                "manifest_path": [self.manifest_path],
                "outcome_error_reason": [self.outcome_error_reason],
                "adversarial_check_status": [self.adversarial_check_status],
                "stage_name": [self.stage_name],
                "claim_discriminates": [self.claim_discriminates],
                "claim_isolates": [self.claim_isolates],
                "parity_run_type": [self.parity_run_type],
                "seed": [self.seed],
                "baseline_hpo_trials": [self.baseline_hpo_trials],
                "baseline_hpo_compute_budget": [self.baseline_hpo_compute_budget],
                "stdout_sha256": [self.stdout_sha256],
                "component_id": [self.component_id],
                "component_sidecar_sha256": [self.component_sidecar_sha256],
                "differential_status": [self.differential_status],
                "differential_off_value": [self.differential_off_value],
                "differential_on_value": [self.differential_on_value],
                "differential_effect": [self.differential_effect],
                "dependency_lock_sha256": [self.dependency_lock_sha256],
                "adversarial_check_result": [self.adversarial_check_result],
                "git_dirty_content_id": [self.git_dirty_content_id],
                "git_provenance_source": [self.git_provenance_source],
                "epistemic_class": [self.epistemic_class],
                "tentative_outcome": [self.tentative_outcome],
                "agent_session": [self.agent_session],
                "dependency_provenance": [self.dependency_provenance],
                "toolchain_version_source": [self.toolchain_version_source],
                "env_blob_sha256": [self.env_blob_sha256],
                "env_completeness": [self.env_completeness],
                "env_blob_inline": [self.env_blob_inline],
                "input_digests": [self.input_digests],
                "prereg_status": [self.prereg_status],
                "declaration_blob_sha256": [self.declaration_blob_sha256],
                "coverage_run_type": [self.coverage_run_type],
                "metadata": [self.metadata],
                "output_metadata": [self.output_metadata],
            },
            schema=COOL_SCHEMA,
        )

    @classmethod
    def from_arrow_row(cls, pydict: dict, i: int) -> Run:
        ts = pydict["timestamp"][i]
        if hasattr(ts, "as_py"):
            ts = ts.as_py()
        ts = coerce_utc_timestamp(ts)
        return cls(
            id=pydict["id"][i],
            project_slug=pydict["project_slug"][i],
            command=pydict["command"][i],
            argv=coerce_string_list(pydict["argv"][i]),
            git_hash=pydict["git_hash"][i],
            git_branch=pydict["git_branch"][i],
            git_dirty=bool(pydict["git_dirty"][i]),
            timestamp=ts,
            duration_s=float(pydict["duration_s"][i]),
            exit_code=int(pydict["exit_code"][i]),
            status=pydict["status"][i],
            output_paths=coerce_string_list(pydict["output_paths"][i]),
            tags=coerce_string_list(pydict["tags"][i]),
            schema_version=pydict.get("schema_version", ["1"])[i]
            if "schema_version" in pydict
            else "1",
            slurm_job_id=pydict.get("slurm_job_id", [""])[i] if "slurm_job_id" in pydict else "",
            slurm_array_task_id=pydict.get("slurm_array_task_id", [""])[i]
            if "slurm_array_task_id" in pydict
            else "",
            hostname=pydict.get("hostname", [""])[i] if "hostname" in pydict else "",
            outcome=pydict["outcome"][i] or "" if "outcome" in pydict else "",
            sidecar_sha256=pydict.get("sidecar_sha256", [""])[i]
            if "sidecar_sha256" in pydict
            else "",
            sidecar_path=pydict.get("sidecar_path", [""])[i] if "sidecar_path" in pydict else "",
            parent_run_id=pydict.get("parent_run_id", [""])[i] if "parent_run_id" in pydict else "",
            agent_mode=pydict.get("agent_mode", [""])[i] if "agent_mode" in pydict else "",
            sidecar_mode=pydict.get("sidecar_mode", [""])[i] if "sidecar_mode" in pydict else "",
            outcome_is_residual=bool(pydict.get("outcome_is_residual", [False])[i])
            if "outcome_is_residual" in pydict
            else False,
            skill_sha256=pydict.get("skill_sha256", [""])[i] if "skill_sha256" in pydict else "",
            campaign_id=pydict.get("campaign_id", [""])[i] if "campaign_id" in pydict else "",
            script_sha256=pydict.get("script_sha256", [""])[i] if "script_sha256" in pydict else "",
            postmortem_status=pydict.get("postmortem_status", ["unassigned"])[i]
            if "postmortem_status" in pydict
            else "unassigned",
            postmortem_override=pydict.get("postmortem_override", ["none"])[i]
            if "postmortem_override" in pydict
            else "none",
            postmortem_verdict_override=pydict.get("postmortem_verdict_override", ["none"])[i]
            if "postmortem_verdict_override" in pydict
            else "none",
            postmortem_author=pydict.get("postmortem_author", [""])[i]
            if "postmortem_author" in pydict
            else "",
            postmortem_path=pydict.get("postmortem_path", [""])[i]
            if "postmortem_path" in pydict
            else "",
            postmortem_hypothesis_status=pydict.get("postmortem_hypothesis_status", ["unassigned"])[
                i
            ]
            if "postmortem_hypothesis_status" in pydict
            else "unassigned",
            postmortem_has_anomalies=bool(pydict.get("postmortem_has_anomalies", [False])[i])
            if "postmortem_has_anomalies" in pydict
            else False,
            postmortem_summary=pydict.get("postmortem_summary", [""])[i]
            if "postmortem_summary" in pydict
            else "",
            postmortem_asset_links=pydict.get("postmortem_asset_links", ["{}"])[i]
            if "postmortem_asset_links" in pydict
            else "{}",
            manifest_sha256=pydict.get("manifest_sha256", [""])[i]
            if "manifest_sha256" in pydict
            else "",
            manifest_path=pydict.get("manifest_path", [""])[i] if "manifest_path" in pydict else "",
            outcome_error_reason=pydict.get("outcome_error_reason", [""])[i]
            if "outcome_error_reason" in pydict
            else "",
            adversarial_check_status=pydict.get("adversarial_check_status", [""])[i]
            if "adversarial_check_status" in pydict
            else "",
            stage_name=pydict.get("stage_name", [None])[i] if "stage_name" in pydict else None,
            claim_discriminates=pydict.get("claim_discriminates", [None])[i]
            if "claim_discriminates" in pydict
            else None,
            claim_isolates=pydict.get("claim_isolates", [None])[i]
            if "claim_isolates" in pydict
            else None,
            parity_run_type=pydict.get("parity_run_type", [None])[i]
            if "parity_run_type" in pydict
            else None,
            seed=pydict.get("seed", [None])[i] if "seed" in pydict else None,
            baseline_hpo_trials=pydict.get("baseline_hpo_trials", [None])[i]
            if "baseline_hpo_trials" in pydict
            else None,
            baseline_hpo_compute_budget=pydict.get("baseline_hpo_compute_budget", [None])[i]
            if "baseline_hpo_compute_budget" in pydict
            else None,
            stdout_sha256=pydict.get("stdout_sha256", [None])[i]
            if "stdout_sha256" in pydict
            else None,
            component_id=pydict.get("component_id", [None])[i]
            if "component_id" in pydict
            else None,
            component_sidecar_sha256=pydict.get("component_sidecar_sha256", [None])[i]
            if "component_sidecar_sha256" in pydict
            else None,
            differential_status=pydict.get("differential_status", [None])[i]
            if "differential_status" in pydict
            else None,
            differential_off_value=pydict.get("differential_off_value", [None])[i]
            if "differential_off_value" in pydict
            else None,
            differential_on_value=pydict.get("differential_on_value", [None])[i]
            if "differential_on_value" in pydict
            else None,
            differential_effect=pydict.get("differential_effect", [None])[i]
            if "differential_effect" in pydict
            else None,
            adversarial_check_result=pydict.get("adversarial_check_result", [None])[i]
            if "adversarial_check_result" in pydict
            else None,
            dependency_lock_sha256=pydict.get("dependency_lock_sha256", [None])[i]
            if "dependency_lock_sha256" in pydict
            else None,
            git_dirty_content_id=pydict.get("git_dirty_content_id", [None])[i]
            if "git_dirty_content_id" in pydict
            else None,
            git_provenance_source=pydict.get("git_provenance_source", [None])[i]
            if "git_provenance_source" in pydict
            else None,
            epistemic_class=pydict.get("epistemic_class", [None])[i]
            if "epistemic_class" in pydict
            else None,
            tentative_outcome=pydict.get("tentative_outcome", [None])[i]
            if "tentative_outcome" in pydict
            else None,
            agent_session=pydict.get("agent_session", [None])[i] if "agent_session" in pydict else None,
            dependency_provenance=pydict.get("dependency_provenance", [None])[i]
            if "dependency_provenance" in pydict
            else None,
            toolchain_version_source=pydict.get("toolchain_version_source", [None])[i]
            if "toolchain_version_source" in pydict
            else None,
            env_blob_sha256=pydict.get("env_blob_sha256", [None])[i]
            if "env_blob_sha256" in pydict
            else None,
            env_completeness=pydict.get("env_completeness", [None])[i]
            if "env_completeness" in pydict
            else None,
            env_blob_inline=pydict.get("env_blob_inline", [None])[i]
            if "env_blob_inline" in pydict
            else None,
            input_digests=pydict.get("input_digests", [None])[i]
            if "input_digests" in pydict
            else None,
            prereg_status=pydict.get("prereg_status", [None])[i]
            if "prereg_status" in pydict
            else None,
            declaration_blob_sha256=pydict.get("declaration_blob_sha256", [None])[i]
            if "declaration_blob_sha256" in pydict
            else None,
            coverage_run_type=pydict.get("coverage_run_type", [None])[i]
            if "coverage_run_type" in pydict
            else None,
            metadata=(pydict.get("metadata", ["{}"])[i] or "{}") if "metadata" in pydict else "{}",
            output_metadata=(pydict.get("output_metadata", ["[]"])[i] or "[]")
            if "output_metadata" in pydict
            else "[]",
        )
