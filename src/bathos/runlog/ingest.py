"""Generation-swap ingest (spec "Index ingest (generation swap)").

Reads new bytes out of every discovered log root, validates and dedups by
`eid`, appends to a disposable COPY of `index.db`, re-folds every affected
entity from its complete history, then atomically swaps the copy onto
the real `index.db` (`os.replace`). A crash at any point before that final
`os.replace` leaves the real `index.db` completely untouched -- ingest never
opens it for writing, only ever a `index.db.<gen>.tmp` copy.

Scope (delivery step 3, wave a): segment discovery covers the registered
project roots (`projects.toml`), the mirror (`~/.bth/log-mirror/`), the
fallback (`~/.bth/log/fallback/`), and `~/.bth/log/unaffiliated/` -- the
roots named in the task brief. The spec's cluster root kinds
(`remote-log`/`remote-fallback`/`remote-mirror`, populated by a `bth sync
--pull` this wave does not touch) and the migration-only `staging` root kind
are NOT enumerated here; both are later-wave work (Cluster, Migration).
Per-kind JSON Schema validation (spec: "`data` is validated against a
per-kind JSON Schema ... one file per kind") is scoped down to a structural
envelope check (required top-level fields present, `entity` a list, `data`
an object) -- a full schema file per kind is not built this wave; a
malformed envelope is quarantined the same way a schema violation would be.

Scope (delivery step 3, wave b): every other "Authoritative writes" entity
now folds alongside the run fold -- the campaign fold (`campaigns` +
`campaign_runs`, `bathos.runlog.fold_campaigns`), edges (`campaign_edges` /
`run_edges`, `fold_edges`), anchors (`sidecar_anchors`, `fold_anchors`), the
three simple ledgers plus submit provenance (`blast_radius_ledger` /
`trust_ledger` / `archived_items` / `submits`, `fold_ledgers`). The run fold's
own `seq_position`/`evalue` columns (stubbed to NULL in wave a) are filled
here too, by consulting the run's own campaign membership -- see
`_refold_run`'s docstring.

Scope (delivery step 4, wave d): the three cluster root kinds deferred above
are now enumerated too -- `remote-log`, `remote-fallback`, `remote-mirror`,
one triple per `<main root>/.bth/log/remote/<remote>/{log,fallback,mirror}/`
subdirectory a `bth sync --pull` (`bathos.sync.pull_cluster_log`) populated
(spec "Cluster"). Discovery is purely filesystem-driven, like every other
root kind here: each subdirectory NAME under `.../remote/` is read straight
off disk as the remote's name, with no project-config lookup. `root_id` is
`f"{main_root}::{remote}"` (spec: "root id ... (main_root, remote)"), packed
into ingest_watermarks' single VARCHAR `root_id` column the same way the
`staging` root kind already packs `(attempt, kind, sub)` into one string.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import json
import logging
import os
import shutil
import time
import uuid
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pyarrow as pa

from bathos.config import default_catalog_dir
from bathos.index import (
    APPRAISALS_COLUMNS,
    BEARINGS_ITEMS_COLUMNS,
    BEARINGS_READINGS_COLUMNS,
    CHARTER_CONFIRMATIONS_COLUMNS,
    CHARTER_PIVOTS_COLUMNS,
    IMPORT_RECEIPTS_COLUMNS,
    OBSERVATION_STATUSES_COLUMNS,
    OBSERVATIONS_COLUMNS,
)
from bathos.runlog.envelope import (
    canonical_json_bytes,
    compute_envelope_sha256,
    extract_extra_keys,
)
from bathos.runlog.fold_anchors import fold_anchor
from bathos.runlog.fold_bearings import (
    BEARINGS_KINDS,
    fold_bearings_items,
    fold_bearings_readings,
)
from bathos.runlog.fold_campaigns import fold_campaign, resolve_run_campaign_id
from bathos.runlog.fold_charter import (
    CHARTER_KINDS,
    fold_charter_confirmations,
    fold_charter_pivots,
)
from bathos.runlog.fold_edges import fold_edge, fold_supersession_edge
from bathos.runlog.fold_ledgers import (
    fold_acknowledgment,
    fold_archived_item,
    fold_blast_radius,
    fold_submit,
    fold_trust_ledger,
)
from bathos.runlog.fold_observations import (
    APPRAISAL_KINDS,
    OBSERVATION_KINDS,
    fold_appraisal,
    fold_observation,
)
from bathos.runlog.fold_output_copies import OUTPUT_COPY_KINDS, copy_id_for, fold_output_copy
from bathos.runlog.fold_runs import fold_run
from bathos.runlog.index import (
    ACKNOWLEDGMENT_LEDGER_COLUMNS,
    ARCHIVED_ITEMS_COLUMNS,
    BLAST_RADIUS_LEDGER_COLUMNS,
    CAMPAIGN_EDGES_COLUMNS,
    CAMPAIGN_RUNS_COLUMNS,
    CAMPAIGNS_COLUMNS,
    OUTPUT_COPIES_COLUMNS,
    RUN_EDGES_COLUMNS,
    RUNS_COLUMNS,
    SIDECAR_ANCHORS_COLUMNS,
    SUBMITS_COLUMNS,
    SUPERSESSION_EDGES_COLUMNS,
    TRUST_LEDGER_COLUMNS,
    index_db_path,
    init_index_schema,
)
from bathos.runlog.mode import (
    LogModeRefusedError,
    RunLogError,
    cutover_marker_path,
    is_log_mode,
    lock_holders,
)
from bathos.runlog.project_id import list_registered_roots

logger = logging.getLogger(__name__)

_REQUIRED_ENVELOPE_KEYS = ("v", "eid", "kind", "entity", "ts", "data")


def is_telemetry_log_filename(name: str) -> bool:
    """Return True for diagnostic telemetry JSONL files (``events.*.jsonl``) that must not be ingested."""
    return name.startswith("events.") and name.endswith(".jsonl") and len(name) > len("events..jsonl")

# Event kinds whose entity is a single run_id and which the run fold cares
# about. Anything else touching a run entity (there is none yet, wave a) is
# still refolded because the affected-entity set is derived from `entity`,
# not from a kind allow-list.
_RUN_KINDS = frozenset(
    {
        "run.remote_dispatched",
        "run.started",
        "run.finished",
        "run.reaped",
        "run.reap_reverted",
        "run.outputs_hashed",
        "run.outputs_adopt_retracted",
        "run.postmortem_applied",
        "run.epistemic_recorded",
        "run.declaration_backfilled",
        "run.imported",
        "run_reap.imported",
    }
)

# Direct campaign-entity kinds: entity == [campaign_id].
_CAMPAIGN_DIRECT_KINDS = frozenset(
    {
        "campaign.created",
        "campaign.claim_bound",
        "campaign.threshold_set",
        "campaign.claim_bypassed",
        "campaign.concluded",
        "campaign.imported",
    }
)
_CAMPAIGN_CREATED_KINDS = frozenset({"campaign.created", "campaign.imported"})
# Campaign-membership kinds: entity == [campaign_id, run_id, ...].
_CAMPAIGN_MEMBER_KINDS = frozenset({"campaign.run_added", "campaign_run.imported"})
_RUN_STARTED_KINDS = frozenset({"run.started", "run.imported"})

# Simple-entity kinds (edges, anchors, the append-only ledgers, submit
# provenance): each maps a live kind to its legacy-importer `*.imported`
# counterpart so a batch that ingests only imported history (the common case
# right after `bth migrate --to-log`) still marks the entity affected.
_EDGE_KINDS = frozenset({"edge.added", "edge.imported"})
_ANCHOR_KINDS = frozenset({"anchor.recorded", "anchor.imported"})
_BLAST_RADIUS_KINDS = frozenset({"blast_radius.recorded", "blast_radius.imported"})
_TRUST_LEDGER_KINDS = frozenset({"trust_ledger.recorded", "trust_ledger.imported"})
_ARCHIVED_ITEM_KINDS = frozenset({"archived_item.recorded", "archived_item.imported"})
_SUBMIT_KINDS = frozenset({"submit.recorded", "submit.imported"})
_ACKNOWLEDGMENT_KINDS = frozenset(
    {"validity.acknowledged", "validity.estimand_override_recorded", "validity.acknowledged.imported"}
)
_SUPERSESSION_KINDS = frozenset({"supersession.declared", "supersession.imported"})
# Output tiering (spec 261023, section 5.3): entity `[run_id, copy_id]`. Unlike the kinds above this one has NO
# `*.imported` counterpart. It MUST be dispatched in `fold_roots_into`: that loop advances the watermark past a
# kind it does not know, so an unwired kind would be stored in `events` and never folded.
_OUTPUT_COPY_KINDS = OUTPUT_COPY_KINDS
_CHARTER_KINDS = CHARTER_KINDS
# Bearings (spec 261104, slice 2): entity `[project, reading_id]`, no `*.imported` counterpart; wired in `fold_roots_into`.
_BEARINGS_KINDS = BEARINGS_KINDS
# Observations & appraisals (spec 261015, S3): entity `[obs_id]` / `[appraisal_id]`.
_OBSERVATION_KINDS = OBSERVATION_KINDS
_APPRAISAL_KINDS = APPRAISAL_KINDS


class IngestWalRemainsError(RunLogError):
    """AC-19: a `.wal` file remained after closing the staged copy. The swap
    is refused (the staged tmp file and its wal are deleted) rather than
    ever replacing the real `index.db` with a copy that might not have
    flushed cleanly."""


class IndexRebuildDataLossError(RunLogError):
    """#3372: an index.db rebuild/swap would drop runs, events, or projects
    present in the existing index.db and is refused fail-closed."""


class IndexRebuildScopeError(RunLogError):
    """#3372: index.db rebuild was invoked outside full-catalog rebuild scope
    (e.g. on a SLURM node, with BTH_NO_INGEST=1, or outside log mode)."""


def ingest_lock_path(catalog_dir: Path | None = None) -> Path:
    return (catalog_dir or default_catalog_dir()) / "ingest.lock"


class IngestLockTimeout(TimeoutError):
    """`ingest_lock(timeout_s=...)` could not take the lock in time."""


def _format_lock_holders(path: Path) -> str:
    holders = lock_holders(path)
    if not holders:
        return ""
    desc = ", ".join(
        f"pid {pid}" + (f" ({cmd[:60]})" if cmd else "") for pid, cmd in holders[:3]
    )
    if len(holders) > 3:
        desc += f", ... (+{len(holders) - 3} more)"
    return f" (held by {desc})"


@contextlib.contextmanager
def ingest_lock(catalog_dir: Path | None = None, *, timeout_s: float | None = None):
    """Exclusive ingest lock. `timeout_s=None` blocks until acquired;
    otherwise raises `IngestLockTimeout` after `timeout_s` seconds."""
    path = ingest_lock_path(catalog_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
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
                        holder_note = _format_lock_holders(path)
                        raise IngestLockTimeout(
                            f"ingest lock {path} still held after {timeout_s:g}s{holder_note}"
                        ) from None
                    time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class IngestReport:
    new_events: int = 0
    skipped_existing: int = 0
    quarantined: int = 0
    roots_scanned: int = 0
    entities_refolded: int = 0
    ran: bool = True


def staging_roots_for_attempt(
    attempt: str, *, staging_root: Path | None = None
) -> list[tuple[str, str, Path]]:
    """Every `(root_kind="staging", root_id, log_dir)` under one migration
    attempt's staging tree (spec Migration step 2:
    `~/.bth/log/import-staging/<attempt>/<root kind>/<root id>/`), flattened
    to one leaf directory per destination subtree so the generic ingest loop
    (which globs `*.jsonl` in one directory per root) can read it exactly
    like any other root.

    `staging_root` overrides the attempt's directory (default
    `~/.bth/log/import-staging/<attempt>`); `bth migrate --to-log --dry-run`
    uses it to fold a throwaway scratch tree instead of the real one (debt #1994).
    """
    if staging_root is None:
        staging_root = Path.home() / ".bth" / "log" / "import-staging" / attempt
    if not staging_root.is_dir():
        return []
    roots: list[tuple[str, str, Path]] = []
    for kind_dir in sorted(staging_root.iterdir()):
        if not kind_dir.is_dir():
            continue
        if kind_dir.name == "unaffiliated":
            roots.append(("staging", f"{attempt}/unaffiliated", kind_dir))
            continue
        for sub in sorted(kind_dir.iterdir()):
            if sub.is_dir():
                roots.append(("staging", f"{attempt}/{kind_dir.name}/{sub.name}", sub))
    return roots


def _marker_staging_roots(catalog_dir: Path) -> list[tuple[str, str, Path]]:
    """Spec Migration step 4: "ingest ... enumerate it (kind `staging`) from
    (b) to (e), i.e. whenever the marker lists an attempt whose staging
    directory still exists, so nothing is unreadable in between." Reads the
    cut-over marker (catalog-dir-scoped) to find which attempt, if any, is
    still mid-switch; a marker naming an attempt whose staging directory has
    already been removed (step 4(e) completed) contributes nothing.
    """
    from bathos.runlog.mode import cutover_marker_path

    marker_path = cutover_marker_path(catalog_dir)
    if not marker_path.is_file():
        return []
    try:
        marker = json.loads(marker_path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    attempt = marker.get("attempt") if isinstance(marker, dict) else None
    if not attempt:
        return []
    return staging_roots_for_attempt(str(attempt))


def _all_staging_roots() -> list[tuple[str, str, Path]]:
    """Every `(root_kind="staging", root_id, log_dir)` across all attempt
    directories under `~/.bth/log/import-staging/`. Used in log mode so an
    `index.db` rebuild never silently drops cross-project staged segments
    from attempts outside `cutover.json`."""
    staging_base = Path.home() / ".bth" / "log" / "import-staging"
    if not staging_base.is_dir():
        return []
    roots: list[tuple[str, str, Path]] = []
    for attempt_dir in sorted(staging_base.iterdir()):
        if attempt_dir.is_dir():
            roots.extend(staging_roots_for_attempt(attempt_dir.name, staging_root=attempt_dir))
    return roots


def remote_root_id(main_root: Path, remote: str) -> str:
    """`root_id` for the `remote-log`/`remote-fallback`/`remote-mirror` root
    kinds (spec: "root id ... (main_root, remote)"), packed into a single
    string for `ingest_watermarks`' VARCHAR `root_id` column -- same
    packing style as the `staging` root kind's `f"{attempt}/{kind}/{sub}"`.
    A resolved (not raw) `main_root` is required so re-discovery from a
    fresh process reproduces the identical id (mirrors the `project` root
    kind's own `str(resolved)` convention)."""
    return f"{main_root}::{remote}"


def _mirror_dirs(mirror: Path) -> list[tuple[str, Path]]:
    """``(<project_id> or _null/<slug>, directory)`` for each log directory in a mirror."""
    if not mirror.is_dir():
        return []
    dirs: list[tuple[str, Path]] = []
    for entry in sorted(mirror.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name == "_null":
            dirs.extend(
                (f"_null/{sub.name}", sub) for sub in sorted(entry.iterdir()) if sub.is_dir()
            )
        else:
            dirs.append((entry.name, entry))
    return dirs


def discover_roots(catalog_dir: Path | None = None) -> list[tuple[str, str, Path]]:
    """Every `(root_kind, root_id, log_dir)` this wave enumerates -- the
    registered project roots, the mirror, the fallback, unaffiliated, each
    project's pulled cluster segments, and (spec Migration step 4) any
    in-progress migration attempt's staging tree (spec "Discovery" + "Reads",
    narrowed per this module's docstring).

    `root_id` for a `project` root is the resolved main root's own path
    (spec: "Root ids use `main_root`, not `project_id`, wherever two roots
    can share an id, so every file belongs to exactly one root"). Every root
    but the staging one is resolved from global, HOME-anchored state
    (`projects.toml`, `~/.bth/log-mirror/`, `~/.bth/log/fallback/`,
    `~/.bth/log/unaffiliated/`, and each registered root's own
    `.bth/log/remote/`) -- none of it is scoped to a particular
    `catalog_dir`. `catalog_dir` (optional, defaults to
    `default_catalog_dir()`) is used ONLY to resolve the cut-over marker for
    the staging root; a redirected `HOME` (AC-11) is what isolates the rest
    in tests.
    """
    roots: list[tuple[str, str, Path]] = []
    for main_root in list_registered_roots():
        if not main_root.exists():
            continue
        resolved = main_root.resolve()
        # Non-recursive glob below naturally excludes `.bth/log/remote/`.
        roots.append(("project", str(resolved), resolved / ".bth" / "log"))

        remote_root_dir = resolved / ".bth" / "log" / "remote"
        if remote_root_dir.is_dir():
            for remote_entry in sorted(remote_root_dir.iterdir()):
                if not remote_entry.is_dir():
                    continue
                rid = remote_root_id(resolved, remote_entry.name)
                for sub_name, kind in (
                    ("log", "remote-log"),
                    ("fallback", "remote-fallback"),
                    ("mirror", "remote-mirror"),
                ):
                    sub_dir = remote_entry / sub_name
                    if sub_dir.is_dir():
                        roots.append((kind, rid, sub_dir))

        imported_root_dir = resolved / ".bth" / "log" / "imported"
        if imported_root_dir.is_dir():
            for host_entry in sorted(imported_root_dir.iterdir()):
                if host_entry.is_dir():
                    roots.append(
                        ("imported", remote_root_id(resolved, host_entry.name), host_entry)
                    )

    roots.extend(
        ("mirror", sub_id, path) for sub_id, path in _mirror_dirs(Path.home() / ".bth" / "log-mirror")
    )

    # Whole mirrors pulled from other machines by `bth sync --machine` (spec 261223).
    machines_dir = Path.home() / ".bth" / "log-remote"
    if machines_dir.is_dir():
        for machine_dir in sorted(machines_dir.iterdir()):
            roots.extend(
                ("machine-mirror", f"{machine_dir.name}::{sub_id}", path)
                for sub_id, path in _mirror_dirs(machine_dir)
            )

    fallback_root_dir = Path.home() / ".bth" / "log" / "fallback"
    if fallback_root_dir.is_dir():
        for entry in sorted(fallback_root_dir.iterdir()):
            if entry.is_dir():
                roots.append(("fallback", entry.name, entry))

    unaffiliated_dir = Path.home() / ".bth" / "log" / "unaffiliated"
    if unaffiliated_dir.is_dir():
        roots.append(("unaffiliated", "_unaffiliated", unaffiliated_dir))

    global_imported_dir = Path.home() / ".bth" / "log" / "imported"
    if global_imported_dir.is_dir():
        if any(global_imported_dir.glob("*.jsonl")) or any(
            global_imported_dir.glob("*.receipt.json")
        ):
            roots.append(("imported", "_unaffiliated::_root", global_imported_dir))
        for slug_entry in sorted(global_imported_dir.iterdir()):
            if not slug_entry.is_dir():
                continue
            if any(slug_entry.glob("*.jsonl")) or any(slug_entry.glob("*.receipt.json")):
                roots.append(("imported", f"_unaffiliated::{slug_entry.name}", slug_entry))
            for host_entry in sorted(slug_entry.iterdir()):
                if host_entry.is_dir():
                    roots.append(
                        (
                            "imported",
                            f"_unaffiliated::{slug_entry.name}::{host_entry.name}",
                            host_entry,
                        )
                    )

    cd = catalog_dir or default_catalog_dir()
    seen_staging: set[tuple[str, str]] = set()
    for root in _marker_staging_roots(cd):
        seen_staging.add((root[0], root[1]))
        roots.append(root)
    log_mode_active = cutover_marker_path(cd).exists()
    if not log_mode_active:
        with contextlib.suppress(LogModeRefusedError):
            log_mode_active = is_log_mode(cd)
    if log_mode_active:
        for root in _all_staging_roots():
            if (root[0], root[1]) not in seen_staging:
                seen_staging.add((root[0], root[1]))
                roots.append(root)

    return roots


def _read_new_lines(path: Path, prev_offset: int) -> tuple[list[tuple[int, str]], int]:
    """Bytes past `prev_offset` up to (and including) the file's last `\\n`.

    Returns `([(line_start_byte_offset, raw_line), ...], new_watermark)`.
    Bytes after the last `\\n` (an unterminated tail) are never returned and
    never advance the watermark (spec "Line envelope": "the watermark stops
    at the last `\\n`").
    """
    size = path.stat().st_size
    if size < prev_offset:
        # Shrunk or replaced since the last watermark -- reconciling via the
        # mirror/other copy and reporting via `bth verify` is later-wave
        # work; this pass simply does not read it (never rewinds).
        return [], prev_offset
    with open(path, "rb") as f:
        f.seek(prev_offset)
        chunk = f.read()
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], prev_offset
    usable = chunk[: last_nl + 1]
    new_offset = prev_offset + len(usable)
    lines: list[tuple[int, str]] = []
    line_start = prev_offset
    for raw in usable.split(b"\n")[:-1]:
        lines.append((line_start, raw.decode("utf-8", errors="replace")))
        line_start += len(raw) + 1
    return lines, new_offset


def _validate_envelope(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return "not_an_object"
    for key in _REQUIRED_ENVELOPE_KEYS:
        if key not in obj:
            return f"missing_field:{key}"
    if not isinstance(obj["entity"], list) or not obj["entity"]:
        return "entity_not_nonempty_list"
    if not isinstance(obj["data"], dict):
        return "data_not_object"
    if obj.get("origin", "live") not in ("live", "migration"):
        return "bad_origin"
    return None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _save_missing_hashes(con: duckdb.DuckDBPyConnection, existing: dict[str, str]) -> None:
    """Store the hash of events indexed before hashes were kept, so it is computed only once."""
    eids = [
        r[0]
        for r in con.execute(
            "SELECT eid FROM events WHERE envelope_sha256 IS NULL OR envelope_sha256 = ''"
        ).fetchall()
    ]
    if eids:
        con.execute(
            "UPDATE events SET envelope_sha256 = h.sha "
            "FROM (SELECT unnest(?::VARCHAR[]) AS eid, unnest(?::VARCHAR[]) AS sha) h "
            "WHERE events.eid = h.eid",
            [eids, [existing[eid] for eid in eids]],
        )


def _is_same_legacy_record(
    con: duckdb.DuckDBPyConnection, obj: dict, pending: dict[str, dict]
) -> bool:
    """True when *obj* re-imports a legacy record that is already held, from another location.

    An import eid is derived from the source record, so two machines that each migrated a copy of one
    catalog write it twice, differing only in where. Live events have no such excuse.
    """
    if obj.get("origin") != "migration":
        return False
    held = pending.get(obj["eid"])
    if held is None:
        row = con.execute(
            "SELECT kind, entity, data, origin FROM events WHERE eid = ?", [obj["eid"]]
        ).fetchone()
        if row is None or row[3] != "migration":
            return False
        held = {"kind": row[0], "entity": json.loads(row[1]), "data": json.loads(row[2])}
    return all(held[key] == obj[key] for key in ("kind", "entity", "data"))


def _load_existing_events(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    existing: dict[str, str] = {}
    rows = con.execute(
        "SELECT eid, v, kind, entity, ts, project, project_id, writer, seq, "
        "main_root, worktree_root, origin, data, envelope_sha256, extra_keys FROM events"
    ).fetchall()
    for (
        eid,
        v,
        kind,
        entity,
        ts,
        project,
        project_id,
        writer,
        seq,
        main_root,
        worktree_root,
        origin,
        data,
        envelope_sha256,
        extra_keys,
    ) in rows:
        if envelope_sha256:
            existing[eid] = envelope_sha256
            continue
        ev: dict[str, object] = {
            "v": v,
            "eid": eid,
            "kind": kind,
            "entity": json.loads(entity),
            "ts": ts,
            "project": project,
            "project_id": project_id,
            "writer": writer,
            "seq": seq,
            "main_root": main_root,
            "worktree_root": worktree_root,
            "origin": origin if origin is not None else "live",
            "data": json.loads(data),
        }
        if extra_keys:
            parsed_extra = json.loads(extra_keys)
            if isinstance(parsed_extra, dict):
                ev.update(parsed_extra)
        try:
            existing[eid] = compute_envelope_sha256(ev)
        except (TypeError, ValueError):
            import hashlib

            existing[eid] = hashlib.sha256(
                json.dumps(ev, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
    return existing


def _load_watermarks(con: duckdb.DuckDBPyConnection) -> dict[tuple[str, str, str], int]:
    wm: dict[tuple[str, str, str], int] = {}
    for root_kind, root_id, path, _size, offset in con.execute(
        "SELECT root_kind, root_id, path, size, byte_offset FROM ingest_watermarks"
    ).fetchall():
        wm[(root_kind, root_id, path)] = offset
    return wm


def _save_watermarks(
    con: duckdb.DuckDBPyConnection, moved: dict[tuple[str, str, str], tuple[int, int]]
) -> None:
    """Upsert ``(root_kind, root_id, path) -> (size, byte_offset)`` in one statement."""
    if not moved:
        return
    con.execute(
        "INSERT INTO ingest_watermarks (root_kind, root_id, path, size, byte_offset) "
        "SELECT unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), "
        "unnest(?::BIGINT[]), unnest(?::BIGINT[]) "
        "ON CONFLICT (root_kind, root_id, path) DO UPDATE SET "
        "size = EXCLUDED.size, byte_offset = EXCLUDED.byte_offset",
        [
            *([key[i] for key in moved] for i in range(3)),
            *([value[i] for value in moved.values()] for i in range(2)),
        ],
    )


def _insert_quarantine(
    con: duckdb.DuckDBPyConnection, file: str, byte_offset: int, reason: str, raw_line: str
) -> None:
    con.execute(
        "INSERT INTO quarantine (file, byte_offset, reason, raw_line, detected_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [file, byte_offset, reason, raw_line, _now_iso()],
    )


_EVENT_COLUMNS = [
    "eid",
    "v",
    "kind",
    "entity_key",
    "entity",
    "ts",
    "project",
    "project_id",
    "writer",
    "seq",
    "main_root",
    "worktree_root",
    "origin",
    "data",
    "envelope_sha256",
    "extra_keys",
]
_EVENT_INSERT_SQL = (
    f"INSERT INTO events ({', '.join(_EVENT_COLUMNS)}) "  # noqa: S608 -- internal constant
    f"VALUES ({', '.join('?' for _ in _EVENT_COLUMNS)})"
)
# Arrow types matching the `events` DDL in `bathos.index` (`v`/`seq` INTEGER,
# everything else VARCHAR).
_EVENT_ARROW_SCHEMA = pa.schema(
    [(c, pa.int32() if c in ("v", "seq") else pa.string()) for c in _EVENT_COLUMNS]
)


def _event_row(obj: dict) -> list:
    """The 16 `events` column values for one validated envelope, in
    `_EVENT_COLUMNS` order. Shared by the per-row and bulk insert paths."""
    entity_json = json.dumps(obj["entity"])
    extra = extract_extra_keys(obj)
    extra_json = canonical_json_bytes(extra).decode("utf-8") if extra else None
    env_sha = compute_envelope_sha256(obj)
    return [
        obj["eid"],
        obj.get("v"),
        obj["kind"],
        entity_json,
        entity_json,
        obj["ts"],
        obj.get("project"),
        obj.get("project_id"),
        obj.get("writer"),
        obj.get("seq"),
        obj.get("main_root"),
        obj.get("worktree_root"),
        obj.get("origin", "live"),
        json.dumps(obj["data"]),
        env_sha,
        extra_json,
    ]


def _insert_event(con: duckdb.DuckDBPyConnection, obj: dict) -> None:
    con.execute(_EVENT_INSERT_SQL, _event_row(obj))


def _bulk_insert_events(con: duckdb.DuckDBPyConnection, rows: list[list]) -> None:
    """Insert many `_event_row`s in one statement (an Arrow batch registered
    as a temp view, then `INSERT ... SELECT`), preserving list order.

    If Arrow cannot represent some value under the events schema (e.g. a
    non-integer `seq`), fall back to the per-row statement so the outcome is
    exactly what the row-at-a-time path would have produced.
    """
    if not rows:
        return
    try:
        columns = {name: [r[i] for r in rows] for i, name in enumerate(_EVENT_COLUMNS)}
        table = pa.Table.from_pydict(columns, schema=_EVENT_ARROW_SCHEMA)
    except (pa.ArrowException, TypeError, ValueError, OverflowError):
        for r in rows:
            con.execute(_EVENT_INSERT_SQL, r)
        return
    view = "_fold_event_batch"
    cols = ", ".join(_EVENT_COLUMNS)
    con.register(view, table)
    try:
        con.execute(f"INSERT INTO events ({cols}) SELECT {cols} FROM {view}")  # noqa: S608
    finally:
        con.unregister(view)


def _insert_row(con: duckdb.DuckDBPyConnection, table: str, columns: list[str], row: dict) -> None:
    values = []
    for col in columns:
        v = row.get(col)
        if isinstance(v, (list, dict)):
            v = json.dumps(v)
        values.append(v)
    placeholders = ", ".join("?" for _ in columns)
    con.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608 -- table/columns are internal constants
        values,
    )


def _insert_run_row(con: duckdb.DuckDBPyConnection, row: dict) -> None:
    _insert_row(con, "runs", RUNS_COLUMNS, row)


# --- Event fetch helpers (shared by every refold below) --------------------


def _row_to_event(r: tuple) -> dict:
    if len(r) == 12:
        (
            eid,
            kind,
            entity,
            ts,
            project,
            project_id,
            writer,
            seq,
            main_root,
            worktree_root,
            origin,
            data,
        ) = r
        return {
            "eid": eid,
            "kind": kind,
            "entity": json.loads(entity),
            "ts": ts,
            "project": project,
            "project_id": project_id,
            "writer": writer,
            "seq": seq,
            "main_root": main_root,
            "worktree_root": worktree_root,
            "origin": origin,
            "data": json.loads(data),
        }
    (
        eid,
        v,
        kind,
        entity,
        ts,
        project,
        project_id,
        writer,
        seq,
        main_root,
        worktree_root,
        origin,
        data,
        extra_keys,
    ) = r
    ev: dict = {
        "v": v,
        "eid": eid,
        "kind": kind,
        "entity": json.loads(entity),
        "ts": ts,
        "project": project,
        "project_id": project_id,
        "writer": writer,
        "seq": seq,
        "main_root": main_root,
        "worktree_root": worktree_root,
        "origin": origin,
        "data": json.loads(data),
    }
    if extra_keys:
        parsed_extra = json.loads(extra_keys)
        if isinstance(parsed_extra, dict):
            ev.update(parsed_extra)
    return ev


_EVENT_SELECT = (
    "SELECT eid, v, kind, entity, ts, project, project_id, writer, seq, main_root, "
    "worktree_root, origin, data, extra_keys FROM events"
)


def _fetch_events_by_entity_key(con: duckdb.DuckDBPyConnection, key: list[str]) -> list[dict]:
    rows = con.execute(
        f"{_EVENT_SELECT} WHERE entity_key = ?",  # noqa: S608
        [json.dumps(key)],
    ).fetchall()
    return [_row_to_event(r) for r in rows]


def _fetch_events_by_kinds(con: duckdb.DuckDBPyConnection, kinds: frozenset[str]) -> list[dict]:
    placeholders = ", ".join("?" for _ in kinds)
    rows = con.execute(
        f"{_EVENT_SELECT} WHERE kind IN ({placeholders})",  # noqa: S608
        list(kinds),
    ).fetchall()
    return [_row_to_event(r) for r in rows]


# --- Per-batch event lookup -------------------------------------------------


class _FoldLookup:
    """Read cache over `events` for one fold batch (the refold section).

    Every method returns exactly what the uncached helper it replaces would
    return (same members, same list order). Memoized results are shared, so
    callers must only read them -- the fold functions build new row dicts and
    never mutate their input events.

    Valid only while nothing writes `events`. The refold section writes
    `runs`/`campaigns`/`campaign_runs`/edges/ledgers only, and
    `fold_roots_into` constructs this strictly after its bulk event insert.
    """

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self.con = con
        self._kinds: dict[frozenset[str], list[dict]] = {}
        self._keys: dict[str, list[dict]] = {}
        self._built = False
        self._known_campaigns: set[str] | None = None
        self._member_campaigns_by_run: dict[str, set[str]] = {}
        self._started_campaigns_by_run: dict[str, set[str]] = {}
        self._member_runs_by_campaign: dict[str, set[str]] = {}
        self._started_runs_by_campaign: dict[object, set[str]] = {}
        self._run_added_by_run: dict[str, list[dict]] = {}
        self._run_added_by_campaign: dict[object, list[dict]] = {}
        self._imported_by_campaign: dict[object, list[dict]] = {}

    def known_campaign_ids(self) -> set[str]:
        if self._known_campaigns is None:
            known: set[str] = set()
            for e in self.by_kinds(_CAMPAIGN_CREATED_KINDS):
                entity = e.get("entity") or []
                if entity and entity[0]:
                    known.add(entity[0])
            self._known_campaigns = known
        return self._known_campaigns

    def resolve_campaign_id(self, cid: str | None) -> str | None:
        if not cid:
            return None
        known = self.known_campaign_ids()
        if cid in known:
            return cid
        if len(cid) >= 4:
            matches = [k for k in known if k.startswith(cid)]
            if len(matches) == 1:
                return matches[0]
        return cid

    def by_kinds(self, kinds: frozenset[str]) -> list[dict]:
        if kinds not in self._kinds:
            self._kinds[kinds] = _fetch_events_by_kinds(self.con, kinds)
        return self._kinds[kinds]

    def events_for_entity_key(self, key: list[str]) -> list[dict]:
        k = json.dumps(key)
        if k not in self._keys:
            self._keys[k] = _fetch_events_by_entity_key(self.con, key)
        return self._keys[k]

    def prefetch_entity_keys(self, keys: Iterable[list[str]]) -> None:
        """Fill the entity-key memo for many keys with ONE query. Each key's
        rows come back in the same (rowid) order a single-key scan yields;
        keys with no rows memoize as `[]`."""
        wanted: dict[str, None] = {}
        for key in keys:
            k = json.dumps(key)
            if k not in self._keys:
                wanted[k] = None
        if not wanted:
            return
        wanted_list = list(wanted)
        rows = self.con.execute(
            "SELECT entity_key, eid, v, kind, entity, ts, project, project_id, writer, seq, "
            "main_root, worktree_root, origin, data, extra_keys FROM events "
            "WHERE entity_key IN (SELECT unnest(?::VARCHAR[])) ORDER BY rowid",
            [wanted_list],
        ).fetchall()
        for k in wanted_list:
            self._keys[k] = []
        for r in rows:
            self._keys[r[0]].append(_row_to_event(r[1:]))

    def _ensure_derived(self) -> None:
        if self._built:
            return
        for e in self.by_kinds(_CAMPAIGN_MEMBER_KINDS):
            entity = e.get("entity") or []
            if len(entity) >= 2:
                cid = self.resolve_campaign_id(entity[0])
                if cid:
                    self._member_campaigns_by_run.setdefault(entity[1], set()).add(cid)
                    self._member_runs_by_campaign.setdefault(cid, set()).add(entity[1])
        for e in self.by_kinds(_RUN_STARTED_KINDS):
            entity = e.get("entity") or []
            if not entity:
                continue
            raw_cid = (e.get("data") or {}).get("campaign_id")
            cid = self.resolve_campaign_id(raw_cid) if raw_cid else None
            if cid:
                self._started_campaigns_by_run.setdefault(entity[0], set()).add(cid)
            self._started_runs_by_campaign.setdefault(cid, set()).add(entity[0])
        for e in self.by_kinds(frozenset({"campaign.run_added"})):
            entity = e.get("entity") or []
            if len(entity) >= 2:
                self._run_added_by_run.setdefault(entity[1], []).append(e)
            raw_cid = (entity or [None])[0]
            cid = self.resolve_campaign_id(raw_cid) if raw_cid else None
            self._run_added_by_campaign.setdefault(cid, []).append(e)
        for e in self.by_kinds(frozenset({"campaign_run.imported"})):
            raw_cid = (e.get("entity") or [None])[0]
            cid = self.resolve_campaign_id(raw_cid) if raw_cid else None
            self._imported_by_campaign.setdefault(cid, []).append(e)
        self._built = True

    def campaign_ids_for_run(self, run_id: str) -> set[str]:
        self._ensure_derived()
        return set(self._member_campaigns_by_run.get(run_id, ())) | set(
            self._started_campaigns_by_run.get(run_id, ())
        )

    def campaign_member_run_ids(self, campaign_id: str) -> set[str]:
        self._ensure_derived()
        return set(self._member_runs_by_campaign.get(campaign_id, ())) | set(
            self._started_runs_by_campaign.get(campaign_id, ())
        )

    def run_added_events_for_run(self, run_id: str) -> list[dict]:
        self._ensure_derived()
        return list(self._run_added_by_run.get(run_id, []))

    def run_added_events_for_campaign(self, campaign_id: str) -> list[dict]:
        self._ensure_derived()
        return list(self._run_added_by_campaign.get(campaign_id, []))

    def imported_member_events_for_campaign(self, campaign_id: str) -> list[dict]:
        self._ensure_derived()
        return list(self._imported_by_campaign.get(campaign_id, []))

    def linked_run_ids_for_campaign(self, campaign_id: str) -> set[str]:
        self._ensure_derived()
        return set(self._started_runs_by_campaign.get(campaign_id, ()))


_ACTIVE_FOLD_LOOKUP: contextvars.ContextVar[_FoldLookup | None] = contextvars.ContextVar(
    "_ACTIVE_FOLD_LOOKUP", default=None
)


@contextlib.contextmanager
def _fold_lookup_scope(lookup: _FoldLookup) -> Generator[None]:
    """Make `lookup` the ambient cache for `_compute_campaign_fold`.

    `_cached_campaign_fold` calls `_compute_campaign_fold(con, campaign_id)`
    with no extra argument: the wave-b test monkeypatches that function with a
    two-argument stand-in, so the batch cache reaches it through this scope.
    """
    token = _ACTIVE_FOLD_LOOKUP.set(lookup)
    try:
        yield
    finally:
        _ACTIVE_FOLD_LOOKUP.reset(token)


def _resolve_lookup(con: duckdb.DuckDBPyConnection, lookup: _FoldLookup | None) -> _FoldLookup:
    """Explicit `lookup` (if it is for `con`), else the ambient batch cache
    (if it is for `con`), else a fresh single-use cache."""
    if lookup is not None and lookup.con is con:
        return lookup
    if lookup is None:
        active = _ACTIVE_FOLD_LOOKUP.get()
        if active is not None and active.con is con:
            return active
    return _FoldLookup(con)


# --- Run fold----------------------------------------------------------


def _compute_campaign_fold(
    con: duckdb.DuckDBPyConnection,
    campaign_id: str,
    lookup: _FoldLookup | None = None,
) -> tuple[dict, list[dict]]:
    """Pure computation (no writes) of one campaign's fold -- shared by
    `_refold_run` (to look up a single member's `seq_position`/`evalue`) and
    `_refold_campaign` (to persist the `campaigns`/`campaign_runs` tables).
    Deriving both call sites from the SAME fresh computation, rather than
    reading back whatever `_refold_campaign` last persisted, is what keeps
    `runs.seq_position`/`runs.evalue` consistent regardless of which of the
    two entities (the run, or its campaign) happens to be refolded first in
    a given ingest batch.
    """
    lk = _resolve_lookup(con, lookup)
    campaign_events = lk.events_for_entity_key([campaign_id])
    run_added_events = lk.run_added_events_for_campaign(campaign_id)
    imported_member_events = lk.imported_member_events_for_campaign(campaign_id)
    linked_run_ids = lk.linked_run_ids_for_campaign(campaign_id)

    member_ids: set[str] = set(linked_run_ids)
    for ev in run_added_events + imported_member_events:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            member_ids.add(entity[1])
    member_run_events = {rid: lk.events_for_entity_key([rid]) for rid in member_ids}

    return fold_campaign(
        campaign_id,
        campaign_events,
        run_added_events,
        imported_member_events,
        linked_run_ids,
        member_run_events,
    )


def _campaign_ids_for_run(
    con: duckdb.DuckDBPyConnection, run_id: str, lookup: _FoldLookup | None = None
) -> set[str]:
    """Every campaign that currently counts `run_id` as a member (spec:
    "Any event on a member run marks its campaign(s) as affected") --
    reverse lookup of `_compute_campaign_fold`'s own membership sources.
    """
    return _resolve_lookup(con, lookup).campaign_ids_for_run(run_id)


def _campaign_member_run_ids(
    con: duckdb.DuckDBPyConnection, campaign_id: str, lookup: _FoldLookup | None = None
) -> set[str]:
    """Every run id counted as a member of `campaign_id` right now (the same
    union `_compute_campaign_fold` derives, exposed separately so the ingest
    loop can mark every current member's run entity for refold whenever the
    CAMPAIGN side changes -- e.g. a new `campaign.run_added`/`campaign.
    concluded` with no new event on the run entity itself)."""
    return _resolve_lookup(con, lookup).campaign_member_run_ids(campaign_id)


def _run_added_events_for_run(
    con: duckdb.DuckDBPyConnection, run_id: str, lookup: _FoldLookup | None = None
) -> list[dict]:
    return _resolve_lookup(con, lookup).run_added_events_for_run(run_id)


def _cached_campaign_fold(
    con: duckdb.DuckDBPyConnection,
    campaign_id: str,
    cache: dict[str, tuple[dict, list[dict]]],
) -> tuple[dict, list[dict]]:
    """`_compute_campaign_fold`, memoized per ingest batch (review finding,
    MEDIUM: computing one campaign's fold is O(members); before this cache,
    an ingest batch that refolded M members of one campaign recomputed the
    WHOLE campaign fold once per member INSIDE `_refold_run`, plus once more
    for the campaign's own persist step -- O(M) recomputations of an O(M)
    computation, i.e. O(M^2) per batch. `cache` is one plain dict created
    fresh in `_ingest_locked` and threaded through every `_refold_run`/
    `_refold_campaign` call in that batch, so each distinct campaign_id is
    computed at most once per batch, regardless of how many of its members
    or how many of its own direct events triggered a refold.
    """
    if campaign_id not in cache:
        cache[campaign_id] = _compute_campaign_fold(con, campaign_id)
    return cache[campaign_id]


def _refold_run(
    con: duckdb.DuckDBPyConnection,
    run_id: str,
    campaign_fold_cache: dict[str, tuple[dict, list[dict]]] | None = None,
    lookup: _FoldLookup | None = None,
) -> None:
    """Refold one run entity, then fill `campaign_id` (review finding, HIGH),
    `seq_position`, and `evalue` (wave a's stub) from that resolved
    campaign's fold, if any.

    `campaign_id` is NOT simply whatever `fold_run` (a single-entity, `run.
    started`/`run.finished`/`run.imported`-only fold) produced -- that fold
    never sees `campaign.run_added` events (entity `[campaign_id, run_id]`,
    a different entity key entirely), so it would silently ignore a later
    reassignment via `add_run_to_campaign` (spec BC-6). The resolved value
    here is the latest-by-`(ts, eid)` assignment across BOTH sources (see
    `fold_campaigns.resolve_run_campaign_id`), and `seq_position`/`evalue`
    are read from THAT campaign's fold -- not from whichever campaign the
    ingest loop happened to also touch this batch -- so the result is
    independent of refold order (AC-1/AC-20 extended to this cross-entity
    denormalization).

    `campaign_fold_cache` should be one dict shared across an entire ingest
    batch (see `_cached_campaign_fold`); omitted only for standalone/test
    callers, where a fresh, unshared cache is harmless.
    """
    if campaign_fold_cache is None:
        campaign_fold_cache = {}
    lk = _resolve_lookup(con, lookup)
    events = lk.events_for_entity_key([run_id])
    con.execute("DELETE FROM runs WHERE id = ?", [run_id])
    if not events:
        return
    row = fold_run(events)
    known_cids = lk.known_campaign_ids()
    row["campaign_id"] = resolve_run_campaign_id(
        events,
        lk.run_added_events_for_run(run_id),
        known_campaign_ids=known_cids,
    )
    receipt_row = con.execute(
        "SELECT origin_host, imported_at, import_method, bundle_sha256, external_campaign_ref "
        "FROM import_receipts WHERE run_id = ? "
        "ORDER BY imported_at DESC, bundle_sha256 DESC LIMIT 1",
        [run_id],
    ).fetchone()
    if receipt_row is not None:
        (
            rec_host,
            rec_imported_at,
            rec_method,
            rec_bundle_sha,
            rec_ext_cid,
        ) = receipt_row
        row["imported_from_host"] = rec_host
        row["imported_at"] = rec_imported_at
        row["import_method"] = rec_method
        row["bundle_sha256"] = rec_bundle_sha
        if not row.get("campaign_id") and rec_ext_cid:
            row["campaign_id"] = rec_ext_cid
    campaign_id = row.get("campaign_id")
    if campaign_id and campaign_id in known_cids:
        with _fold_lookup_scope(lk):
            _campaign_row, campaign_runs_rows = _cached_campaign_fold(
                con, campaign_id, campaign_fold_cache
            )
        for cr in campaign_runs_rows:
            if cr["run_id"] == run_id:
                row["seq_position"] = cr["seq_position"]
                row["evalue"] = cr["evalue"]
                break
    _insert_run_row(con, row)


def _refold_campaign(
    con: duckdb.DuckDBPyConnection,
    campaign_id: str,
    campaign_fold_cache: dict[str, tuple[dict, list[dict]]] | None = None,
    lookup: _FoldLookup | None = None,
) -> None:
    if campaign_fold_cache is None:
        campaign_fold_cache = {}
    lk = _resolve_lookup(con, lookup)
    with _fold_lookup_scope(lk):
        row, campaign_runs_rows = _cached_campaign_fold(con, campaign_id, campaign_fold_cache)
    con.execute("DELETE FROM campaigns WHERE id = ?", [campaign_id])
    con.execute("DELETE FROM campaign_runs WHERE campaign_id = ?", [campaign_id])
    if not row.get("mode"):
        # No campaign.created and no campaign.imported -- never insert a
        # phantom campaign (mode IS NULL) or orphaned campaign_runs rows
        # (tech_debt #3051).
        return
    _insert_row(con, "campaigns", CAMPAIGNS_COLUMNS, row)
    for cr in campaign_runs_rows:
        _insert_row(con, "campaign_runs", CAMPAIGN_RUNS_COLUMNS, cr)


def _refold_edge(
    con: duckdb.DuckDBPyConnection, entity_key: list[str], lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key(entity_key)
    folded = fold_edge(events)
    src, dst = entity_key[0], entity_key[1]
    etype = entity_key[2] if len(entity_key) > 2 else None
    if etype == "campaign":
        table, child_col, parent_col, columns = (
            "campaign_edges",
            "child_campaign_id",
            "parent_campaign_id",
            CAMPAIGN_EDGES_COLUMNS,
        )
    else:
        table, child_col, parent_col, columns = (
            "run_edges",
            "child_run_id",
            "parent_run_id",
            RUN_EDGES_COLUMNS,
        )
    con.execute(
        f"DELETE FROM {table} WHERE {child_col} = ? AND {parent_col} = ?",  # noqa: S608
        [src, dst],
    )
    if folded is None:
        return
    _insert_row(
        con,
        table,
        columns,
        {child_col: folded["src"], parent_col: folded["dst"]},
    )


def _refold_anchor(
    con: duckdb.DuckDBPyConnection, anchor_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([anchor_id])
    con.execute("DELETE FROM sidecar_anchors WHERE id = ?", [anchor_id])
    folded = fold_anchor(events)
    if folded is None:
        return
    folded["id"] = anchor_id
    _insert_row(con, "sidecar_anchors", SIDECAR_ANCHORS_COLUMNS, folded)


def _refold_blast_radius(
    con: duckdb.DuckDBPyConnection, record_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([record_id])
    con.execute("DELETE FROM blast_radius_ledger WHERE id = ?", [record_id])
    folded = fold_blast_radius(events)
    if folded is None:
        return
    _insert_row(con, "blast_radius_ledger", BLAST_RADIUS_LEDGER_COLUMNS, folded)


def _refold_trust_ledger(
    con: duckdb.DuckDBPyConnection, record_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([record_id])
    con.execute("DELETE FROM trust_ledger WHERE id = ?", [record_id])
    folded = fold_trust_ledger(events)
    if folded is None:
        return
    _insert_row(con, "trust_ledger", TRUST_LEDGER_COLUMNS, folded)


def _refold_archived_item(
    con: duckdb.DuckDBPyConnection, record_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([record_id])
    con.execute("DELETE FROM archived_items WHERE record_id = ?", [record_id])
    folded = fold_archived_item(events)
    if folded is None:
        return
    _insert_row(con, "archived_items", ARCHIVED_ITEMS_COLUMNS, folded)


def _refold_acknowledgment(
    con: duckdb.DuckDBPyConnection, record_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([record_id])
    con.execute("DELETE FROM acknowledgment_ledger WHERE id = ?", [record_id])
    folded = fold_acknowledgment(events)
    if folded is None:
        return
    _insert_row(con, "acknowledgment_ledger", ACKNOWLEDGMENT_LEDGER_COLUMNS, folded)


def _refold_supersession_edge(
    con: duckdb.DuckDBPyConnection, edge_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([edge_id])
    con.execute("DELETE FROM supersession_edges WHERE id = ?", [edge_id])
    folded = fold_supersession_edge(events)
    if folded is None:
        return
    _insert_row(con, "supersession_edges", SUPERSESSION_EDGES_COLUMNS, folded)


def _refold_submit(
    con: duckdb.DuckDBPyConnection, submit_id: str, lookup: _FoldLookup | None = None
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([submit_id])
    con.execute("DELETE FROM submits WHERE id = ?", [submit_id])
    folded = fold_submit(events)
    if folded is None:
        return
    _insert_row(con, "submits", SUBMITS_COLUMNS, folded)


def _output_copy_entity_key(ev: dict) -> tuple[str, str] | None:
    """Extract `(run_id, copy_id)` for any `output_copy.*` event.

    Standard envelopes carry `entity = [run_id, copy_id]`; if `entity` is
    incomplete, fall back to `data.run_id` / `data.copy_id` (or `copy_id_for`)
    so no stored `output_copy.recorded` event can silently skip folding.
    """
    entity = ev.get("entity") or []
    if len(entity) >= 2 and entity[0] and entity[1]:
        return (str(entity[0]), str(entity[1]))
    data = ev.get("data") or {}
    run_id = (entity[0] if entity else None) or data.get("run_id")
    copy_id = data.get("copy_id")
    if not copy_id and run_id and data.get("host") and data.get("path"):
        copy_id = copy_id_for(
            str(run_id),
            str(data.get("host")),
            data.get("profile"),
            str(data.get("path")),
        )
    if run_id and copy_id:
        return (str(run_id), str(copy_id))
    return None


def _refold_output_copy(
    con: duckdb.DuckDBPyConnection,
    run_id: str,
    copy_id: str,
    lookup: _FoldLookup | None = None,
) -> None:
    """Refold one ``[run_id, copy_id]``: the live row and the renamed-aside rows its ``superseded`` events name."""
    lk = _resolve_lookup(con, lookup)
    events = lk.events_for_entity_key([run_id, copy_id])
    if not events:
        events = [
            ev
            for ev in lk.by_kinds(OUTPUT_COPY_KINDS)
            if _output_copy_entity_key(ev) == (run_id, copy_id)
        ]
    con.execute(
        "DELETE FROM output_copies WHERE run_id = ? AND (copy_id = ? OR renamed_from = ?)",
        [run_id, copy_id, copy_id],
    )
    for row in fold_output_copy(events):
        _insert_row(con, "output_copies", OUTPUT_COPIES_COLUMNS, row)


def _refold_charter(
    con: duckdb.DuckDBPyConnection,
    project: str,
    lookup: _FoldLookup | None = None,
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([project])
    con.execute("DELETE FROM charter_confirmations WHERE project = ?", [project])
    con.execute("DELETE FROM charter_pivots WHERE project = ?", [project])
    for row in fold_charter_confirmations(events):
        _insert_row(con, "charter_confirmations", CHARTER_CONFIRMATIONS_COLUMNS, row)
    for row in fold_charter_pivots(events):
        _insert_row(con, "charter_pivots", CHARTER_PIVOTS_COLUMNS, row)


def _refold_bearings(
    con: duckdb.DuckDBPyConnection,
    project: str,
    reading_id: str,
    lookup: _FoldLookup | None = None,
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([project, reading_id])
    con.execute("DELETE FROM bearings_readings WHERE project = ? AND reading_id = ?", [project, reading_id])
    con.execute("DELETE FROM bearings_items WHERE project = ? AND reading_id = ?", [project, reading_id])
    for row in fold_bearings_readings(events):
        _insert_row(con, "bearings_readings", BEARINGS_READINGS_COLUMNS, row)
    for row in fold_bearings_items(events):
        _insert_row(con, "bearings_items", BEARINGS_ITEMS_COLUMNS, row)


def _refold_observation(
    con: duckdb.DuckDBPyConnection,
    obs_id: str,
    lookup: _FoldLookup | None = None,
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([obs_id])
    con.execute("DELETE FROM observations WHERE id = ?", [obs_id])
    con.execute("DELETE FROM observation_statuses WHERE obs_id = ?", [obs_id])
    obs_row, status_rows = fold_observation(events)
    if obs_row is not None:
        _insert_row(con, "observations", OBSERVATIONS_COLUMNS, obs_row)
    for srow in status_rows:
        _insert_row(con, "observation_statuses", OBSERVATION_STATUSES_COLUMNS, srow)


def _refold_appraisal(
    con: duckdb.DuckDBPyConnection,
    appraisal_id: str,
    lookup: _FoldLookup | None = None,
) -> None:
    events = _resolve_lookup(con, lookup).events_for_entity_key([appraisal_id])
    con.execute("DELETE FROM appraisals WHERE id = ?", [appraisal_id])
    row = fold_appraisal(events)
    if row is not None:
        _insert_row(con, "appraisals", APPRAISALS_COLUMNS, row)


def _check_no_wal(tmp_path: Path) -> None:
    """AC-19: refuse the swap when a `.wal` remains after `close()`."""
    wal_path = tmp_path.with_name(tmp_path.name + ".wal")
    if wal_path.exists():
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        with contextlib.suppress(OSError):
            wal_path.unlink()
        raise IngestWalRemainsError(
            f"{wal_path} still present after close; refusing the generation swap"
        )


def run_ingest(
    catalog_dir: Path | None = None,
    *,
    extra_roots: list[tuple[str, str, Path]] | None = None,
    require_log_mode: bool = True,
    lock_timeout_s: float | None = None,
) -> IngestReport:
    """Ingest every discovered root's new bytes into a fresh generation of
    `index.db`, then atomically swap it in.

    Skipped (returns `IngestReport(ran=False)`) on a cluster node
    (`SLURM_JOB_ID` set) or when `BTH_NO_INGEST=1`, and (unless
    `require_log_mode=False`) whenever the log-mode flag is off (spec:
    "`~/.bth/catalog/index.db` is never created before the switch").

    `extra_roots`: additional `(root_kind, root_id, log_dir)` triples folded
    in alongside whatever `discover_roots()` finds -- Migration step 4(a)
    passes the about-to-be-committed attempt's staging tree here, since the
    cut-over marker (which `discover_roots()`'s own staging auto-discovery
    keys off) is not written until step 4(b), one step later.

    `require_log_mode=False` is Migration step 4(a)'s own escape hatch: that
    build happens strictly BEFORE the marker is written, so `is_log_mode()`
    is still False at that point even though this ingest pass is exactly
    what makes the flag meaningful going forward.

    `lock_timeout_s`: bound the wait for the ingest lock (default: block).
    Raises `IngestLockTimeout` on expiry.
    """
    if os.environ.get("SLURM_JOB_ID") or os.environ.get("BTH_NO_INGEST") == "1":
        return IngestReport(ran=False)
    cd = catalog_dir or default_catalog_dir()
    if require_log_mode and not is_log_mode(cd):
        return IngestReport(ran=False)
    with ingest_lock(cd, timeout_s=lock_timeout_s):
        if require_log_mode and not is_log_mode(cd):
            return IngestReport(ran=False)
        return _ingest_locked(cd, extra_roots=extra_roots)


def ingest_after_write(
    catalog_dir: Path | None = None, *, lock_timeout_s: float = 60.0
) -> IngestReport | None:
    """Best-effort index refresh at the end of an event-writing command, so
    the event it just wrote is visible to every reader without `bth compact`
    (spec "When ingest runs"). Never raises: a failed refresh must not turn a
    finished run into a failed one; the next ingest folds the same events.

    The wait for the lock is bounded rather than skipped (spec: "skipped if the
    lock is held"): a holder that started before our event was appended will
    not fold it, so skipping would leave exactly this command's event invisible.
    Returns None when the refresh failed or timed out.
    """
    from bathos.telemetry import event

    t0 = time.monotonic()
    try:
        report = run_ingest(catalog_dir, lock_timeout_s=lock_timeout_s)
    except Exception as exc:  # noqa: BLE001 -- best-effort by contract
        logger.warning(
            "runlog: post-write index refresh skipped (%s: %s); run `bth compact` to refresh",
            type(exc).__name__,
            exc,
        )
        event(
            "ingest.after_write_failed",
            exc_type=type(exc).__name__,
            exc_msg=str(exc)[:300],
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        return None
    event(
        "ingest.after_write",
        ran=report.ran,
        new_events=report.new_events,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )
    return report


def _index_stats(db_path: Path) -> tuple[int, int, set[str]]:
    """Read `(run_count, event_count, project_names)` from an `index.db` file."""
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        try:
            row = con.execute("SELECT COUNT(*) FROM runs").fetchone()
            run_count = int(row[0]) if row is not None else 0
        except duckdb.CatalogException:
            run_count = 0
        try:
            row = con.execute("SELECT COUNT(*) FROM events").fetchone()
            event_count = int(row[0]) if row is not None else 0
        except duckdb.CatalogException:
            event_count = 0
        projects: set[str] = set()
        with contextlib.suppress(duckdb.CatalogException):
            for r in con.execute(
                "SELECT DISTINCT project_slug FROM runs "
                "WHERE project_slug IS NOT NULL AND project_slug != ''"
            ).fetchall():
                projects.add(str(r[0]))
        with contextlib.suppress(duckdb.CatalogException):
            for r in con.execute(
                "SELECT DISTINCT project FROM events WHERE project IS NOT NULL AND project != ''"
            ).fetchall():
                projects.add(str(r[0]))
        return run_count, event_count, projects
    finally:
        con.close()


def _backup_index_db(db_path: Path) -> None:
    """Create a timestamped backup of `index.db` before a full rebuild swap (keep max 3)."""
    if not db_path.exists():
        return
    try:
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup_path = db_path.parent / f"index.db.bak-{timestamp}"
        shutil.copy2(db_path, backup_path)
        bak_files = sorted(
            db_path.parent.glob("index.db.bak-*"),
            key=lambda p: p.stat().st_mtime,
        )
        for old_backup in bak_files[:-3]:
            old_backup.unlink()
    except Exception as exc:
        logger.warning("Failed to backup index.db before rebuild swap: %s", exc)


def _ingest_locked(
    cd: Path, *, extra_roots: list[tuple[str, str, Path]] | None = None
) -> IngestReport:
    cd.mkdir(parents=True, exist_ok=True)
    real_path = index_db_path(cd)
    tmp_path = cd / f"index.db.{uuid.uuid4().hex[:12]}.tmp"
    had_existing = real_path.exists()
    old_stats: tuple[int, int, set[str]] | None = None
    if had_existing:
        shutil.copy2(real_path, tmp_path)
        with contextlib.suppress(duckdb.Error):
            old_stats = _index_stats(tmp_path)

    try:
        roots = discover_roots(cd)
        if extra_roots:
            roots = [*roots, *extra_roots]

        report = fold_roots_into(tmp_path, roots)

        if had_existing and old_stats is not None:
            new_runs, new_events, _new_projects = _index_stats(tmp_path)
            old_runs, old_events, _old_projects = old_stats
            if new_runs < old_runs or new_events < old_events:
                raise IndexRebuildDataLossError(
                    f"Refusing index.db swap for {real_path}: staged index has "
                    f"{new_runs} run(s) and {new_events} event(s), fewer than "
                    f"existing index.db ({old_runs} run(s), {old_events} event(s))."
                )

        _check_no_wal(tmp_path)
        os.replace(tmp_path, real_path)
    except BaseException:
        # The generation copy is a full copy of index.db; a failed fold must not leave one
        # behind per attempt (ingest_after_write swallows the error, so a persistent failure
        # would otherwise leak a copy on every command). The live index.db is untouched.
        tmp_path.unlink(missing_ok=True)
        Path(f"{tmp_path}.wal").unlink(missing_ok=True)
        raise

    return report


def rebuild_index(
    catalog_dir: Path | None = None,
    *,
    allow_data_loss: bool = False,
    require_log_mode: bool = True,
    lock_timeout_s: float | None = None,
) -> IngestReport:
    """Rebuild `index.db` from all discovered log segments with fail-closed count verification.

    Refuses if running on a SLURM node (`SLURM_JOB_ID`), under `BTH_NO_INGEST=1`,
    outside log mode (when `require_log_mode=True`), or if the rebuilt index would
    drop runs, events, or projects present in an existing `index.db` (unless
    `allow_data_loss=True`).
    """
    if os.environ.get("SLURM_JOB_ID") or os.environ.get("BTH_NO_INGEST") == "1":
        raise IndexRebuildScopeError(
            "Refusing index.db rebuild on a SLURM node or with BTH_NO_INGEST=1: "
            "not in full-catalog rebuild scope."
        )
    cd = catalog_dir or default_catalog_dir()
    if require_log_mode and not is_log_mode(cd):
        raise IndexRebuildScopeError("index.db rebuild is only supported in log mode.")

    with ingest_lock(cd, timeout_s=lock_timeout_s):
        if require_log_mode and not is_log_mode(cd):
            raise IndexRebuildScopeError("index.db rebuild is only supported in log mode.")
        cd.mkdir(parents=True, exist_ok=True)
        real_path = index_db_path(cd)
        had_existing = real_path.exists()
        old_stats: tuple[int, int, set[str]] | None = None
        if had_existing:
            try:
                old_stats = _index_stats(real_path)
            except duckdb.Error as exc:
                if not allow_data_loss:
                    raise IndexRebuildDataLossError(
                        f"Existing {real_path} could not be read for count verification "
                        f"({exc}); refusing rebuild without allow_data_loss=True."
                    ) from exc

        tmp_path = cd / f"index.db.{uuid.uuid4().hex[:12]}.tmp"
        try:
            roots = discover_roots(cd)
            report = fold_roots_into(tmp_path, roots)

            if had_existing and old_stats is not None and not allow_data_loss:
                old_runs, old_events, old_projects = old_stats
                new_runs, new_events, new_projects = _index_stats(tmp_path)
                missing_projects = sorted(old_projects - new_projects)
                if new_runs < old_runs or new_events < old_events or missing_projects:
                    raise IndexRebuildDataLossError(
                        f"Refusing index.db rebuild for {real_path}: rebuilt index has "
                        f"{new_runs} run(s) and {new_events} event(s) "
                        f"(projects={sorted(new_projects)}), which would drop data from "
                        f"existing index.db ({old_runs} run(s), {old_events} event(s), "
                        f"missing_projects={missing_projects}). Verify all project roots in "
                        "~/.bth/projects.toml and import-staging/imported segments are "
                        "discoverable, or pass allow_data_loss=True (--allow-data-loss) "
                        "to override."
                    )

            _check_no_wal(tmp_path)
            if had_existing:
                _backup_index_db(real_path)
            os.replace(tmp_path, real_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            Path(f"{tmp_path}.wal").unlink(missing_ok=True)
            raise

        return report


def _receipt_row_tuple(receipt: dict) -> tuple:
    return tuple(receipt.get(col) for col in IMPORT_RECEIPTS_COLUMNS)


def _load_existing_receipts(con: duckdb.DuckDBPyConnection) -> dict[tuple[str, str], tuple]:
    cols = ", ".join(IMPORT_RECEIPTS_COLUMNS)
    rows = con.execute(f"SELECT {cols} FROM import_receipts").fetchall()  # noqa: S608 -- internal constant
    return {(r[0], r[1]): r for r in rows}


def _upsert_import_receipt(con: duckdb.DuckDBPyConnection, row_tuple: tuple) -> None:
    cols = ", ".join(IMPORT_RECEIPTS_COLUMNS)
    placeholders = ", ".join("?" for _ in IMPORT_RECEIPTS_COLUMNS)
    updates = ", ".join(
        f"{c} = EXCLUDED.{c}" for c in IMPORT_RECEIPTS_COLUMNS if c not in ("run_id", "bundle_sha256")
    )
    con.execute(
        f"INSERT INTO import_receipts ({cols}) VALUES ({placeholders}) "  # noqa: S608 -- internal constant
        f"ON CONFLICT (run_id, bundle_sha256) DO UPDATE SET {updates}",
        list(row_tuple),
    )


def fold_roots_into(db_path: Path, roots: list[tuple[str, str, Path]]) -> IngestReport:
    """Build (or incrementally re-fold, if `db_path` already exists and is a
    valid index.db) one DuckDB file from exactly `roots` -- the common
    builder behind both `_ingest_locked` (the real `index.db`, generation-
    swapped in by its caller) and Migration steps 3/4(a) (a throwaway
    staging-only build, and the pre-switch "project logs plus staged
    events" build, respectively -- spec "reuse it and do not reimplement...
    the folds").

    Does NOT do the atomic swap or the AC-19 `.wal` check -- callers that
    write onto the real `index.db` (`_ingest_locked`) do both themselves
    around this call; a throwaway build (Migration) has no swap to do.
    """
    new_events = 0
    skipped = 0
    quarantined = 0
    affected_run_ids: set[str] = set()
    affected_campaign_ids: set[str] = set()
    candidate_run_cids: set[str] = set()
    affected_edge_keys: set[tuple[str, ...]] = set()
    affected_anchor_ids: set[str] = set()
    affected_blast_radius_ids: set[str] = set()
    affected_trust_ledger_ids: set[str] = set()
    affected_archived_item_ids: set[str] = set()
    affected_ack_ids: set[str] = set()
    affected_submit_ids: set[str] = set()
    affected_supersession_ids: set[str] = set()
    affected_output_copy_keys: set[tuple[str, str]] = set()
    affected_charter_projects: set[str] = set()
    affected_bearings_keys: set[tuple[str, str]] = set()
    affected_observation_ids: set[str] = set()
    affected_appraisal_ids: set[str] = set()

    con = duckdb.connect(str(db_path))
    in_txn = False
    try:
        init_index_schema(con)
        existing = _load_existing_events(con)
        existing_receipts = _load_existing_receipts(con)
        watermarks = _load_watermarks(con)

        # One transaction for the whole fold (inserts, refolds, watermarks):
        # a failure leaves `db_path` at its pre-fold state. Callers only ever
        # fold into a throwaway copy, so the commit is the only visible effect.
        con.execute("BEGIN")
        in_txn = True
        _save_missing_hashes(con, existing)
        # Event rows are collected here and bulk-inserted once after the
        # segment loop; duplicate eids are caught by the in-memory `existing`
        # map, and `pending_imports` stands in for legacy rows not inserted yet.
        pending_event_rows: list[list] = []
        pending_imports: dict[str, dict] = {}
        moved_watermarks: dict[tuple[str, str, str], tuple[int, int]] = {}

        for root_kind, root_id, log_dir in roots:
            if not log_dir.is_dir():
                continue
            if root_kind == "imported":
                for rec_path in sorted(log_dir.glob("*.receipt.json")):
                    try:
                        rec_obj = json.loads(rec_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        logger.warning("runlog: skipping unreadable import receipt %s", rec_path)
                        continue
                    if not isinstance(rec_obj, dict):
                        continue
                    rec_run_id = rec_obj.get("run_id")
                    rec_bundle_sha = rec_obj.get("bundle_sha256")
                    if not isinstance(rec_run_id, str) or not rec_run_id or not isinstance(rec_bundle_sha, str) or not rec_bundle_sha:
                        continue
                    rec_tuple = _receipt_row_tuple(rec_obj)
                    rec_key = (rec_run_id, rec_bundle_sha)
                    if existing_receipts.get(rec_key) != rec_tuple:
                        _upsert_import_receipt(con, rec_tuple)
                        existing_receipts[rec_key] = rec_tuple
                        affected_run_ids.add(rec_run_id)
            for seg in sorted(log_dir.glob("*.jsonl")):
                if is_telemetry_log_filename(seg.name):
                    logger.debug("runlog: skipping diagnostic telemetry file %s", seg)
                    continue
                wm_key = (root_kind, root_id, seg.name)
                prev_offset = watermarks.get(wm_key, 0)
                size = seg.stat().st_size
                if size < prev_offset:
                    logger.warning(
                        "runlog: skipping shrunk segment %s (size=%d < watermark=%d)",
                        seg,
                        size,
                        prev_offset,
                    )
                    continue
                lines, new_offset = _read_new_lines(seg, prev_offset)
                for byte_offset, raw in lines:
                    if not raw.strip():
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        _insert_quarantine(con, str(seg), byte_offset, "invalid_json", raw)
                        quarantined += 1
                        continue
                    err = _validate_envelope(obj)
                    if err:
                        _insert_quarantine(con, str(seg), byte_offset, err, raw)
                        quarantined += 1
                        continue
                    try:
                        candidate_sha = compute_envelope_sha256(obj)
                    except (TypeError, ValueError):
                        _insert_quarantine(con, str(seg), byte_offset, "invalid_json", raw)
                        quarantined += 1
                        continue
                    eid = obj["eid"]
                    prior = existing.get(eid)
                    if prior is not None:
                        if prior == candidate_sha or _is_same_legacy_record(
                            con, obj, pending_imports
                        ):
                            skipped += 1
                        else:
                            _insert_quarantine(con, str(seg), byte_offset, "eid_conflict", raw)
                            quarantined += 1
                        continue
                    pending_event_rows.append(_event_row(obj))
                    existing[eid] = candidate_sha
                    if obj.get("origin") == "migration":
                        pending_imports[eid] = obj
                    new_events += 1

                    kind = obj["kind"]
                    entity = obj["entity"]
                    if kind in _RUN_KINDS and len(entity) == 1:
                        affected_run_ids.add(entity[0])
                        if kind in _RUN_STARTED_KINDS:
                            cid = (obj["data"] or {}).get("campaign_id")
                            if cid:
                                candidate_run_cids.add(cid)
                    elif (kind in _CAMPAIGN_DIRECT_KINDS and len(entity) == 1) or (
                        kind in _CAMPAIGN_MEMBER_KINDS and len(entity) >= 2
                    ):
                        affected_campaign_ids.add(entity[0])
                    elif kind in _EDGE_KINDS and len(entity) >= 2:
                        affected_edge_keys.add(tuple(entity))
                    elif kind in _ANCHOR_KINDS and len(entity) == 1:
                        affected_anchor_ids.add(entity[0])
                    elif kind in _BLAST_RADIUS_KINDS and len(entity) == 1:
                        affected_blast_radius_ids.add(entity[0])
                    elif kind in _TRUST_LEDGER_KINDS and len(entity) == 1:
                        affected_trust_ledger_ids.add(entity[0])
                    elif kind in _ARCHIVED_ITEM_KINDS and len(entity) == 1:
                        affected_archived_item_ids.add(entity[0])
                    elif kind in _ACKNOWLEDGMENT_KINDS and len(entity) == 1:
                        affected_ack_ids.add(entity[0])
                    elif kind in _SUBMIT_KINDS and len(entity) == 1:
                        affected_submit_ids.add(entity[0])
                    elif kind in _SUPERSESSION_KINDS and len(entity) == 1:
                        affected_supersession_ids.add(entity[0])
                    elif kind in _OUTPUT_COPY_KINDS:
                        oc_key = _output_copy_entity_key(obj)
                        if oc_key is not None:
                            affected_output_copy_keys.add(oc_key)
                    elif kind in _CHARTER_KINDS and len(entity) == 1:
                        affected_charter_projects.add(entity[0])
                    elif kind in _BEARINGS_KINDS and len(entity) == 2:
                        affected_bearings_keys.add((entity[0], entity[1]))
                    elif kind in _OBSERVATION_KINDS and len(entity) == 1:
                        affected_observation_ids.add(entity[0])
                    elif kind in _APPRAISAL_KINDS and len(entity) == 1:
                        affected_appraisal_ids.add(entity[0])
                if new_offset != prev_offset:
                    watermarks[wm_key] = new_offset
                    moved_watermarks[wm_key] = (size, new_offset)

        _save_watermarks(con, moved_watermarks)
        # Every event is now in `events`; the refold section below only ever
        # writes derived tables, so one lookup cache is valid for all of it.
        _bulk_insert_events(con, pending_event_rows)
        # Ensure any stored output_copy.recorded event missing from output_copies
        # (e.g. from an earlier index.db or skipped fold) is folded into output_copies.
        present_oc = set(con.execute("SELECT run_id, copy_id FROM output_copies").fetchall())
        for raw_ent, raw_data in con.execute(
            "SELECT entity, data FROM events WHERE kind = 'output_copy.recorded'"
        ).fetchall():
            try:
                ent = json.loads(raw_ent) if isinstance(raw_ent, str) else (raw_ent or [])
                dat = json.loads(raw_data) if isinstance(raw_data, str) else (raw_data or {})
            except (ValueError, TypeError):
                continue
            oc_key = _output_copy_entity_key({"entity": ent, "data": dat})
            if oc_key is not None and oc_key not in present_oc:
                affected_output_copy_keys.add(oc_key)
        lookup = _FoldLookup(con)
        known_cids = lookup.known_campaign_ids()
        for cid in candidate_run_cids:
            resolved_cid = lookup.resolve_campaign_id(cid)
            if resolved_cid and resolved_cid in known_cids:
                affected_campaign_ids.add(resolved_cid)
        affected_campaign_ids = {
            lookup.resolve_campaign_id(c) or c for c in affected_campaign_ids
        }

        # "Any event on a member run marks its campaign(s) as affected" --
        # and symmetrically, any campaign-side change must refold every
        # current member run (so its seq_position/evalue denormalization
        # stays in sync even when the run entity itself got no new event
        # this batch). External campaign refs (not in known_campaign_ids)
        # are skipped so single-run imports do not trigger phantom refolds.
        for run_id in list(affected_run_ids):
            for cid in _campaign_ids_for_run(con, run_id, lookup=lookup):
                if cid in known_cids:
                    affected_campaign_ids.add(cid)
        for campaign_id in list(affected_campaign_ids):
            affected_run_ids |= _campaign_member_run_ids(con, campaign_id, lookup=lookup)

        # One batched read of every entity history the refolds will touch,
        # instead of one query per entity (any key missed here is still
        # fetched on demand, so this is only a performance measure).
        lookup.prefetch_entity_keys(
            [[r] for r in affected_run_ids]
            + [[c] for c in affected_campaign_ids]
            + [list(k) for k in affected_edge_keys]
            + [[a] for a in affected_anchor_ids]
            + [[b] for b in affected_blast_radius_ids]
            + [[t] for t in affected_trust_ledger_ids]
            + [[a] for a in affected_archived_item_ids]
            + [[a] for a in affected_ack_ids]
            + [[s] for s in affected_submit_ids]
            + [[s] for s in affected_supersession_ids]
            + [list(k) for k in affected_output_copy_keys]
            + [[p] for p in affected_charter_projects]
            + [list(k) for k in affected_bearings_keys]
            + [[o] for o in affected_observation_ids]
            + [[a] for a in affected_appraisal_ids]
        )

        # Shared across every refold in this batch (review finding, MEDIUM):
        # see `_cached_campaign_fold` -- a campaign touched by several
        # members' refolds, or by both a member refold and its own direct
        # persist, is computed exactly once.
        campaign_fold_cache: dict[str, tuple[dict, list[dict]]] = {}
        with _fold_lookup_scope(lookup):
            for run_id in affected_run_ids:
                _refold_run(con, run_id, campaign_fold_cache=campaign_fold_cache, lookup=lookup)
            for campaign_id in affected_campaign_ids:
                _refold_campaign(
                    con, campaign_id, campaign_fold_cache=campaign_fold_cache, lookup=lookup
                )
            for edge_key in affected_edge_keys:
                _refold_edge(con, list(edge_key), lookup=lookup)
            for anchor_id in affected_anchor_ids:
                _refold_anchor(con, anchor_id, lookup=lookup)
            for record_id in affected_blast_radius_ids:
                _refold_blast_radius(con, record_id, lookup=lookup)
            for record_id in affected_trust_ledger_ids:
                _refold_trust_ledger(con, record_id, lookup=lookup)
            for record_id in affected_archived_item_ids:
                _refold_archived_item(con, record_id, lookup=lookup)
            for record_id in affected_ack_ids:
                _refold_acknowledgment(con, record_id, lookup=lookup)
            for submit_id in affected_submit_ids:
                _refold_submit(con, submit_id, lookup=lookup)
            for s_id in affected_supersession_ids:
                _refold_supersession_edge(con, s_id, lookup=lookup)
            for oc_run_id, oc_copy_id in affected_output_copy_keys:
                _refold_output_copy(con, oc_run_id, oc_copy_id, lookup=lookup)
            for project in affected_charter_projects:
                _refold_charter(con, project, lookup=lookup)
            for b_project, b_reading_id in affected_bearings_keys:
                _refold_bearings(con, b_project, b_reading_id, lookup=lookup)
            for obs_id in affected_observation_ids:
                _refold_observation(con, obs_id, lookup=lookup)
            for appr_id in affected_appraisal_ids:
                _refold_appraisal(con, appr_id, lookup=lookup)
            reconcile_campaign_runs(
                con, lookup=lookup, campaign_fold_cache=campaign_fold_cache
            )

        con.execute("COMMIT")
        in_txn = False
        con.execute("CHECKPOINT")
    except BaseException:
        if in_txn:
            with contextlib.suppress(duckdb.Error):
                con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return IngestReport(
        new_events=new_events,
        skipped_existing=skipped,
        quarantined=quarantined,
        roots_scanned=len(roots),
        entities_refolded=len(affected_run_ids),
    )


def read_folded_tables(db_path: Path, tables: dict[str, list[str]]) -> dict[str, dict]:
    """Read every row of `tables` (name -> primary-key column list) out of a
    DuckDB file at `db_path`, keyed by its primary key tuple.

    AC-18 exemption seam: Migration step 3 ("build and diff", `bathos.
    runlog.migrate._build_and_diff`) needs to read back a throwaway
    staging-only index built by `fold_roots_into` -- this function keeps
    that one `duckdb.connect()` call inside the ingest module (AC-18's
    "no module other than `bathos.index` and the ingest path") rather than
    in `migrate.py` itself.
    """
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        out: dict[str, dict] = {}
        for table, keys in tables.items():
            try:
                cur = con.execute(f"SELECT * FROM {table}")  # noqa: S608 -- internal constant
            except duckdb.CatalogException:
                out[table] = {}
                continue
            cols = [d[0] for d in cur.description]
            rows: dict[tuple, dict] = {}
            for r in cur.fetchall():
                row = dict(zip(cols, r, strict=True))
                key = tuple(row.get(k) for k in keys)
                rows[key] = row
            out[table] = rows
        return out
    finally:
        con.close()


def reconcile_campaign_runs(
    con: duckdb.DuckDBPyConnection,
    lookup: _FoldLookup | None = None,
    campaign_fold_cache: dict[str, tuple[dict, list[dict]]] | None = None,
) -> dict[str, int]:
    """Repair orphaned and prefix-mismatched `campaign_runs` / phantom `campaigns` rows.

    Reassigns unambiguous prefix `campaign_id`s onto their canonical `campaigns.id` by
    refolding the target campaign and its member runs, and removes any remaining orphaned
    `campaign_runs` rows (or `campaigns` rows with `mode IS NULL`) that have no backing
    `campaign.created`/`campaign.imported` event.
    """
    orphan_rows = con.execute(
        "SELECT cr.campaign_id, cr.run_id FROM campaign_runs cr "
        "LEFT JOIN campaigns c ON cr.campaign_id = c.id "
        "WHERE c.id IS NULL OR c.mode IS NULL"
    ).fetchall()
    phantom_cids = [
        r[0]
        for r in con.execute("SELECT id FROM campaigns WHERE mode IS NULL").fetchall()
        if r[0]
    ]
    bad_run_cids = con.execute(
        "SELECT r.id, r.campaign_id FROM runs r "
        "LEFT JOIN campaigns c ON r.campaign_id = c.id "
        "WHERE COALESCE(r.campaign_id, '') <> '' AND (c.id IS NULL OR c.mode IS NULL)"
    ).fetchall()
    if not orphan_rows and not phantom_cids and not bad_run_cids:
        return {"reassigned": 0, "deleted_orphans": 0, "deleted_phantom_campaigns": 0}

    lk = _resolve_lookup(con, lookup)
    if campaign_fold_cache is None:
        campaign_fold_cache = {}

    known = lk.known_campaign_ids()
    reassigned = 0
    deleted_orphans = 0
    deleted_phantoms = 0
    refold_campaigns: set[str] = set()
    refold_runs: set[str] = set()

    bad_cids = {cid for cid, _rid in orphan_rows if cid} | set(phantom_cids)
    for bad_cid, run_id in orphan_rows:
        resolved = lk.resolve_campaign_id(bad_cid) if bad_cid else None
        if resolved and resolved in known and resolved != bad_cid:
            reassigned += 1
            refold_campaigns.add(resolved)
            if run_id:
                refold_runs.add(run_id)
        else:
            deleted_orphans += 1

    for bad_cid in bad_cids:
        con.execute("DELETE FROM campaign_runs WHERE campaign_id = ?", [bad_cid])
        res = con.execute("DELETE FROM campaigns WHERE id = ? AND mode IS NULL", [bad_cid])
        del_row = res.fetchone()
        if del_row and del_row[0]:
            deleted_phantoms += int(del_row[0])

    for run_id, raw_cid in bad_run_cids:
        resolved = lk.resolve_campaign_id(raw_cid)
        if resolved and resolved in known and resolved != raw_cid:
            refold_campaigns.add(resolved)
            refold_runs.add(run_id)

    with _fold_lookup_scope(lk):
        for cid in refold_campaigns:
            refold_runs |= _campaign_member_run_ids(con, cid, lookup=lk)
            _refold_campaign(con, cid, campaign_fold_cache=campaign_fold_cache, lookup=lk)
        for rid in refold_runs:
            _refold_run(con, rid, campaign_fold_cache=campaign_fold_cache, lookup=lk)

    return {
        "reassigned": reassigned,
        "deleted_orphans": deleted_orphans,
        "deleted_phantom_campaigns": deleted_phantoms,
    }


def reconcile_index_campaign_runs(
    catalog_dir: Path | None = None, *, lock_timeout_s: float | None = 60.0
) -> dict[str, int]:
    """Safely reconcile orphaned/prefix-mismatched `campaign_runs` in `index.db` via generation swap."""
    cd = catalog_dir or default_catalog_dir()
    real_path = index_db_path(cd)
    if not real_path.exists():
        return {"reassigned": 0, "deleted_orphans": 0, "deleted_phantom_campaigns": 0}
    with ingest_lock(cd, timeout_s=lock_timeout_s):
        tmp_path = cd / f"index.db.{uuid.uuid4().hex[:12]}.tmp"
        shutil.copy2(real_path, tmp_path)
        try:
            con = duckdb.connect(str(tmp_path))
            in_txn = False
            try:
                init_index_schema(con)
                con.execute("BEGIN")
                in_txn = True
                counts = reconcile_campaign_runs(con)
                con.execute("COMMIT")
                in_txn = False
                con.execute("CHECKPOINT")
            except BaseException:
                if in_txn:
                    with contextlib.suppress(duckdb.Error):
                        con.execute("ROLLBACK")
                raise
            finally:
                con.close()
            _check_no_wal(tmp_path)
            os.replace(tmp_path, real_path)
            return counts
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            Path(f"{tmp_path}.wal").unlink(missing_ok=True)
            raise


def refold_output_copies_in_con(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Detect and refold any `output_copy.*` events whose rows are missing or differ in `output_copies`."""
    events = _fetch_events_by_kinds(con, OUTPUT_COPY_KINDS)
    cols = ", ".join(OUTPUT_COPIES_COLUMNS)
    actual: dict[str, dict] = {
        r[0]: dict(zip(OUTPUT_COPIES_COLUMNS, r, strict=True))
        for r in con.execute(f"SELECT {cols} FROM output_copies").fetchall()  # noqa: S608
    }

    by_entity: dict[tuple[str, str], list[dict]] = {}
    for ev in events:
        key = _output_copy_entity_key(ev)
        if key is not None:
            by_entity.setdefault(key, []).append(ev)

    expected_by_entity: dict[tuple[str, str], list[dict]] = {}
    expected_rows: dict[str, dict] = {}
    for key, evs in by_entity.items():
        folded_rows = fold_output_copy(evs)
        expected_by_entity[key] = folded_rows
        for row in folded_rows:
            expected_rows[row["copy_id"]] = row

    refolded_entities = 0
    rows_written = 0
    lk = _FoldLookup(con)
    for (run_id, copy_id), folded_rows in expected_by_entity.items():
        needs_refold = False
        for want in folded_rows:
            got = actual.get(want["copy_id"])
            if got is None or any(want.get(c) != got.get(c) for c in OUTPUT_COPIES_COLUMNS):
                needs_refold = True
                break
        if needs_refold:
            _refold_output_copy(con, run_id, copy_id, lookup=lk)
            refolded_entities += 1
            rows_written += len(folded_rows)

    orphan_ids = sorted(set(actual) - set(expected_rows))
    deleted_orphans = 0
    for cid in orphan_ids:
        con.execute("DELETE FROM output_copies WHERE copy_id = ?", [cid])
        deleted_orphans += 1

    return {
        "refolded_entities": refolded_entities,
        "rows_written": rows_written,
        "deleted_orphans": deleted_orphans,
    }


def refold_index_output_copies(
    catalog_dir: Path | None = None, *, lock_timeout_s: float | None = 60.0
) -> dict[str, int]:
    """Safely refold missing or drifted `output_copies` rows in `index.db` via generation swap."""
    cd = catalog_dir or default_catalog_dir()
    real_path = index_db_path(cd)
    if not real_path.exists():
        return {"refolded_entities": 0, "rows_written": 0, "deleted_orphans": 0}
    with ingest_lock(cd, timeout_s=lock_timeout_s):
        tmp_path = cd / f"index.db.{uuid.uuid4().hex[:12]}.tmp"
        shutil.copy2(real_path, tmp_path)
        try:
            con = duckdb.connect(str(tmp_path))
            in_txn = False
            try:
                init_index_schema(con)
                con.execute("BEGIN")
                in_txn = True
                counts = refold_output_copies_in_con(con)
                con.execute("COMMIT")
                in_txn = False
                con.execute("CHECKPOINT")
            except BaseException:
                if in_txn:
                    with contextlib.suppress(duckdb.Error):
                        con.execute("ROLLBACK")
                raise
            finally:
                con.close()
            _check_no_wal(tmp_path)
            os.replace(tmp_path, real_path)
            return counts
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            Path(f"{tmp_path}.wal").unlink(missing_ok=True)
            raise


def delete_staging_watermarks(catalog_dir: Path, attempt: str) -> None:
    """Delete the `staging` root kind's `ingest_watermarks` rows for one
    migration attempt from the real `index.db` (Migration step 4(e): "delete
    the staging directory and its `ingest_watermarks` rows"). No-op if
    `index.db` does not exist. AC-18 exemption seam, same rationale as
    `read_folded_tables`.
    """
    real_path = index_db_path(catalog_dir)
    if not real_path.exists():
        return
    con = duckdb.connect(str(real_path))
    try:
        con.execute(
            "DELETE FROM ingest_watermarks WHERE root_kind = 'staging' AND root_id LIKE ?",
            [f"{attempt}/%"],
        )
        con.execute("CHECKPOINT")
    finally:
        con.close()


__all__ = [
    "IndexRebuildDataLossError",
    "IndexRebuildScopeError",
    "IngestReport",
    "IngestWalRemainsError",
    "delete_staging_watermarks",
    "discover_roots",
    "fold_roots_into",
    "ingest_lock",
    "ingest_lock_path",
    "read_folded_tables",
    "rebuild_index",
    "reconcile_campaign_runs",
    "reconcile_index_campaign_runs",
    "refold_index_output_copies",
    "refold_output_copies_in_con",
    "remote_root_id",
    "run_ingest",
    "staging_roots_for_attempt",
]
