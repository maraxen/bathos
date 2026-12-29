from __future__ import annotations

import fcntl
import importlib.metadata
import json
import logging
import os
import sys
from collections import defaultdict
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb

from bathos.index import connect_read
from bathos.schema import capped_evalue_sql, lookup_run_failed_reason
from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS, NEUTRAL_OUTCOME_LABELS, compute_evalue
from bathos.telemetry import event

logger = logging.getLogger(__name__)


class CampaignError(Exception):
    pass


class BreakdownRefused(CampaignError, RuntimeError):  # noqa: N818 -- spec 261026 D3 name
    """A run cited by a claim-bound campaign failed the breakdown gate (spec 261026 D3).

    `.code` is a `BathosErrorCode`: BREAKDOWN_MISSING, SIDECAR_UNVERIFIABLE or
    FORK_RECORD_MISSING. A `RuntimeError` too, so `register_claim`'s callers that catch
    `RuntimeError` still see it; catch it first where the specific code matters.
    """

    def __init__(self, code, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Campaign:
    id: str
    project_slug: str
    name: str
    mode: str  # "exploration" | "confirmation" | "sequential"
    question: str | None = None
    hypothesis: str | None = None
    status: str = "open"
    started_at: str = ""
    concluded_at: str | None = None
    conclusion: str | None = None
    outcome_label: str | None = None
    parent_campaign_id: str | None = None
    stopping_threshold: float | None = None
    negative_check: str | None = None
    claim_path: str | None = None
    claim_sha256: str | None = None
    claim_mode: str | None = None


def _open_db(catalog_dir) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(Path(catalog_dir) / "bathos.db"))


def write_campaign_cool(campaign: Campaign, catalog_dir: Path) -> Path:
    """Atomic write-then-rename of `{catalog}/campaigns/{id}.json`."""
    dest_dir = Path(catalog_dir) / "campaigns"
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"{campaign.id}.json"
    tmp = dest_dir / f"{campaign.id}.json.tmp"
    tmp.write_text(json.dumps(asdict(campaign), indent=2, sort_keys=True) + "\n")
    tmp.replace(target)
    return target


def _campaign_from_payload(payload: dict) -> Campaign:
    return Campaign(
        id=payload["id"],
        project_slug=payload.get("project_slug", ""),
        name=payload.get("name", ""),
        mode=payload.get("mode", "exploration"),
        question=payload.get("question"),
        hypothesis=payload.get("hypothesis"),
        status=payload.get("status", "open"),
        started_at=payload.get("started_at", ""),
        concluded_at=payload.get("concluded_at"),
        conclusion=payload.get("conclusion"),
        outcome_label=payload.get("outcome_label"),
        parent_campaign_id=payload.get("parent_campaign_id"),
        stopping_threshold=payload.get("stopping_threshold"),
        negative_check=payload.get("negative_check"),
        claim_path=payload.get("claim_path"),
        claim_sha256=payload.get("claim_sha256"),
        claim_mode=payload.get("claim_mode"),
    )


def read_cool_campaigns(catalog_dir: Path) -> list[Campaign]:
    logger = logging.getLogger(__name__)
    dest_dir = Path(catalog_dir) / "campaigns"
    if not dest_dir.exists():
        return []
    campaigns: list[Campaign] = []
    seen: set[str] = set()
    for path in dest_dir.glob("*.json"):
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Skipping unreadable campaign JSON %s: %s", path, e)
            event("catalog.campaign_json_unreadable", path=str(path))
            continue
        if not isinstance(payload, dict) or "id" not in payload:
            logger.warning("Skipping campaign JSON missing id: %s", path)
            continue
        if path.stem != payload["id"]:
            logger.warning(
                "Skipping campaign JSON whose filename %s does not match id %s",
                path.name,
                payload["id"],
            )
            continue
        if payload["id"] in seen:
            continue
        seen.add(payload["id"])
        campaigns.append(_campaign_from_payload(payload))
    return campaigns


def ingest_cool_campaigns(db, catalog_dir: Path) -> int:
    """Upsert cool-tier campaign JSON into the warm `campaigns` table."""
    cool_campaigns = read_cool_campaigns(catalog_dir)
    if not cool_campaigns:
        return 0
    db.execute(
        """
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
            negative_check TEXT,
            claim_path TEXT,
            claim_sha256 TEXT,
            claim_mode TEXT
        )
        """
    )
    n = 0
    for campaign in cool_campaigns:
        db.execute(
            """
            INSERT INTO campaigns (
                id, project_slug, name, mode, question, hypothesis, status,
                started_at, concluded_at, conclusion, outcome_label,
                parent_campaign_id, stopping_threshold, negative_check,
                claim_path, claim_sha256, claim_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                project_slug = excluded.project_slug,
                name = COALESCE(NULLIF(excluded.name, ''), campaigns.name),
                mode = campaigns.mode,
                question = COALESCE(NULLIF(excluded.question, ''), campaigns.question),
                hypothesis = COALESCE(NULLIF(excluded.hypothesis, ''), campaigns.hypothesis),
                status = CASE WHEN campaigns.status = 'concluded' THEN campaigns.status ELSE excluded.status END,
                started_at = COALESCE(NULLIF(excluded.started_at, ''), campaigns.started_at),
                concluded_at = CASE WHEN campaigns.status = 'concluded' THEN campaigns.concluded_at ELSE excluded.concluded_at END,
                conclusion = CASE WHEN campaigns.status = 'concluded' THEN campaigns.conclusion ELSE excluded.conclusion END,
                outcome_label = CASE WHEN campaigns.status = 'concluded' THEN campaigns.outcome_label ELSE excluded.outcome_label END,
                parent_campaign_id = excluded.parent_campaign_id,
                stopping_threshold = COALESCE(campaigns.stopping_threshold, excluded.stopping_threshold),
                negative_check = COALESCE(NULLIF(campaigns.negative_check, ''), NULLIF(excluded.negative_check, '')),
                claim_path = COALESCE(NULLIF(campaigns.claim_path, ''), NULLIF(excluded.claim_path, '')),
                claim_sha256 = COALESCE(NULLIF(campaigns.claim_sha256, ''), NULLIF(excluded.claim_sha256, '')),
                claim_mode = COALESCE(NULLIF(campaigns.claim_mode, ''), NULLIF(excluded.claim_mode, ''))
            """,
            [
                campaign.id,
                campaign.project_slug,
                campaign.name,
                campaign.mode,
                campaign.question,
                campaign.hypothesis,
                campaign.status,
                campaign.started_at,
                campaign.concluded_at,
                campaign.conclusion,
                campaign.outcome_label,
                campaign.parent_campaign_id,
                campaign.stopping_threshold,
                campaign.negative_check,
                campaign.claim_path,
                campaign.claim_sha256,
                campaign.claim_mode,
            ],
        )
        n += 1
    return n


# A database that compaction built, or that a campaign was written to, holds at least one of these.
_BASE_TABLES = ("runs", "campaign_runs")
# Tables that a writer other than compaction creates in ``bathos.db`` on its own.
_SIDE_TABLES = (
    "sidecar_anchors",
    "campaigns",
    "blast_radius_ledger",
    "trust_ledger",
    "archived_items",
    "stepback_reviews",
    "stepback_escalations",
)


def ensure_base_tables(catalog_dir: Path) -> None:
    """Compact a ``bathos.db`` that was created without the catalog's own tables.

    Parity, anchor and ledger writes each create ``bathos.db`` with only their table. Such a file
    is treated like a missing one: ``compact`` builds the tables and fills them from the cool tier.
    An empty ``runs`` table would not do, as readers take it to mean the warm tier is complete.
    Legacy (pre cut-over) catalogs only.
    """
    catalog_dir = Path(catalog_dir)
    if not (catalog_dir / "bathos.db").is_file():
        return
    try:
        con = connect_read(catalog_dir, read_only=True, wire_validity=False)
        try:
            found = {
                str(row[0])
                for row in con.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                ).fetchall()
            }
        finally:
            con.close()
    except duckdb.Error:
        return  # busy or damaged: the caller's own open reports it
    if found.isdisjoint(_BASE_TABLES) and (not found or not found.isdisjoint(_SIDE_TABLES)):
        from bathos.compact import compact

        compact(catalog_dir)


def connect_catalog_db(catalog_dir: Path, *, read_only: bool = True):
    """Open the catalog if available; otherwise return None.

    `read_only=True` (the majority of this function's 8+ call sites, spread
    across mcp.py/cli_cyclopts.py/blast_radius.py) goes through
    `bathos.index.connect_read` -- AC-18's one flag-gated read entry point.
    Flag off, this reproduces the old "open bathos.db read-only, or None if
    it isn't there yet" contract exactly. Flag on, it returns a connection
    over the folded index instead (its `campaigns`/`campaign_runs`/... views,
    empty until the first ingest), so every read-only caller of this
    function -- `bth campaign list`/`show` among them -- sees the folded
    index once the flag flips, with no caller-side change. A caller's
    pre-existing `if db is None: return []`-style short circuit still fires
    before cut-over; once the flag is on there is always a (possibly empty)
    index to query, so it stops firing -- an empty result reads the same as
    "not connected" did for every current caller (`by_campaign`/similar
    lookups over zero rows), which is why no caller needed to change.

    `read_only=False` (writes): flag off, a raw read-write `duckdb.connect`
    (AC-18 allow-list: `campaigns.py`/`connect_catalog_db`), because this
    module's write sites (`create_campaign`, `conclude_campaign`, ...) write
    through it on their flag-off branch. Flag on, those same sites only emit
    events (`emit_or_legacy`) and read, so this returns the index read view
    too: cut-over renames `bathos.db` away, and a stray legacy write must
    fail rather than land in a frozen file (debt #2843).
    """
    path = Path(catalog_dir) / "bathos.db"
    if _log_mode(catalog_dir):
        return connect_read(catalog_dir, read_only=True)
    if not path.exists():
        return None
    ensure_base_tables(catalog_dir)
    if read_only:
        return connect_read(catalog_dir, read_only=True)
    return duckdb.connect(str(path), read_only=False)


def _log_mode(catalog_dir: Path | None) -> bool:
    """The flag fixed by the enclosing `unit_of_work`, else a fresh read.

    Inside a unit of work the flag is read once per call tree; re-reading it
    here could disagree with what the write sites decide (debt #2843).
    """
    from bathos.runlog.emit import current_mode, in_unit_of_work
    from bathos.runlog.mode import is_log_mode

    return current_mode() if in_unit_of_work() else is_log_mode(catalog_dir)


def campaign_add_lock_path(catalog_dir: Path) -> Path:
    return Path(catalog_dir) / "campaign_add.lock"


@contextmanager
def campaign_add_lock(catalog_dir: Path) -> Generator[None]:
    """Serialise log-mode `campaign add`s on one catalog (debt #2843).

    The add reads the index (threshold, membership) and then emits events
    based on it. The writers lock is shared, so without this two adds can
    both read the same index and emit a conflicting `campaign.threshold_set`.
    Legacy mode got this from `bathos.db`'s exclusive write lock. SLURM jobs
    skip it, as they skip the writers lock.
    """
    if os.environ.get("SLURM_JOB_ID"):
        yield
        return
    path = campaign_add_lock_path(catalog_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _fold_pending_events(catalog_dir: Path) -> None:
    """Fold log events not yet in the index before a campaign add reads it.

    The previous write's own post-write ingest is best-effort, and library
    callers and SLURM-written events never trigger one (debt #2843). Where
    `run_ingest` is a no-op by design (a SLURM job, `BTH_NO_INGEST=1`) the add
    reads the index as it stands.
    """
    from bathos.runlog.ingest import run_ingest

    try:
        # The enclosing unit of work already fixed log mode; don't re-read it.
        run_ingest(catalog_dir, require_log_mode=False, lock_timeout_s=60.0)
    except Exception as e:  # noqa: BLE001 -- surfaced to the caller as a CampaignError
        raise CampaignError(
            f"Could not bring the index up to date before adding to the campaign "
            f"({type(e).__name__}: {e}); retry, or run `bth compact` to see the ingest error."
        ) from e


def _resolve_existing_campaign_id(known_ids: set[str] | list[str], candidate: str) -> str | None:
    """Resolve an exact or unambiguous (>=4 char) prefix campaign ID against `known_ids`."""
    if not candidate:
        return None
    if candidate in known_ids:
        return candidate
    if len(candidate) < 4:
        return None
    matches = [cid for cid in known_ids if cid.startswith(candidate)]
    if len(matches) == 1:
        return matches[0]
    return None


def _known_campaign_ids(db, catalog_dir: Path | None = None) -> set[str]:
    """Collect known campaign IDs from `campaigns` table and optional cool JSON."""
    ids: set[str] = set()
    if db is not None:
        with suppress(duckdb.Error):
            ids.update(r[0] for r in db.execute("SELECT id FROM campaigns").fetchall() if r[0])
    if catalog_dir is not None:
        ids.update(c.id for c in read_cool_campaigns(catalog_dir) if c.id)
    return ids


def union_campaign_member_ids(
    db, campaign_id: str, catalog_dir: Path | None, *, cool_runs=None
) -> list[str]:
    """Warm campaign_runs union cool parquet rows stamped with campaign_id.

    `cool_runs` is a pre-read `read_runs` list, so a caller that already scanned the cool tier
    (conclude's breakdown gate) does not scan it again."""
    ids: set[str] = set()
    if db is not None:
        try:
            for (rid,) in db.execute(
                "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [campaign_id]
            ).fetchall():
                if rid:
                    ids.add(rid)
        except duckdb.Error:
            pass
    if catalog_dir is not None:
        if cool_runs is None and _log_mode(catalog_dir):
            # In log mode, index.db already holds folded runs (including runs.campaign_id);
            # avoid scanning legacy cool-tier Parquet fragments on every claim/campaign call.
            read_db = db
            owns_db = False
            if read_db is None:
                read_db = connect_read(catalog_dir, read_only=True)
                owns_db = True
            known_ids: set[str] | None = None
            try:
                try:
                    rows = read_db.execute(
                        "SELECT id, campaign_id FROM runs "
                        "WHERE campaign_id IS NOT NULL AND campaign_id != ''"
                    ).fetchall()
                except duckdb.Error:
                    rows = []
                for rid, r_cid in rows:
                    if not rid or not r_cid:
                        continue
                    if r_cid == campaign_id:
                        ids.add(rid)
                    elif campaign_id.startswith(r_cid) and len(r_cid) >= 4:
                        if known_ids is None:
                            known_ids = _known_campaign_ids(read_db, catalog_dir)
                            known_ids.add(campaign_id)
                        if _resolve_existing_campaign_id(known_ids, r_cid) == campaign_id:
                            ids.add(rid)
            finally:
                if owns_db:
                    read_db.close()
            return sorted(ids)

        from bathos.catalog import read_runs

        known_ids = None
        cool_pool = cool_runs
        if cool_pool is None:
            cool_pool = [] if _log_mode(catalog_dir) else read_runs(catalog_dir)
        for run in cool_pool:
            if not run.campaign_id:
                continue
            if run.campaign_id == campaign_id:
                ids.add(run.id)
                continue
            if campaign_id.startswith(run.campaign_id) and len(run.campaign_id) >= 4:
                if known_ids is None:
                    known_ids = _known_campaign_ids(db, catalog_dir)
                    known_ids.add(campaign_id)
                if _resolve_existing_campaign_id(known_ids, run.campaign_id) == campaign_id:
                    ids.add(run.id)
    return sorted(ids)


def prepare_catalog_for_conclude(catalog_dir: Path) -> None:
    """Ensure warm rows and campaign_runs membership exist for conclude and threshold checks."""
    from bathos.catalog import read_runs
    from bathos.compact import compact

    catalog_dir = Path(catalog_dir)
    if _log_mode(catalog_dir):
        # After cut-over `compact` is only this ingest; the cool->warm
        # campaign ingest below would write into the frozen `bathos.db`
        # (debt #2841). Called directly so the mode is not re-read (#2843).
        from bathos.runlog.ingest import run_ingest

        run_ingest(catalog_dir, require_log_mode=False)
        return
    db_path = catalog_dir / "bathos.db"
    ensure_base_tables(catalog_dir)
    cool = read_runs(catalog_dir)
    if not db_path.exists():
        compact(catalog_dir)
        return
    con = connect_read(catalog_dir, read_only=True)
    try:
        warm_ids = {r[0] for r in con.execute("SELECT id FROM runs").fetchall()}
    except duckdb.Error:
        warm_ids = set()
    finally:
        con.close()
    if any(run.id not in warm_ids for run in cool):
        compact(catalog_dir)
        return
    con = duckdb.connect(str(db_path))
    try:
        ingest_cool_campaigns(con, catalog_dir)
        link_cool_runs_to_campaigns(con, cool, catalog_dir=catalog_dir)
    finally:
        con.close()


CAMPAIGN_MODES: tuple[str, ...] = ("exploration", "confirmation", "sequential")


def _modes_phrase() -> str:
    quoted = [repr(m) for m in CAMPAIGN_MODES]
    return ", ".join(quoted[:-1]) + f", or {quoted[-1]}"


def create_campaign(
    db,
    name: str,
    project_slug: str,
    mode: str,
    question: str | None = None,
    hypothesis: str | None = None,
    parent_campaign_id: str | None = None,
    catalog_dir: Path | None = None,
    *,
    cwd: Path | None = None,
    avenue_id: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    scope_n: int | str | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    is_headroom_campaign: bool = False,
    workspace_root: Path | str | None = None,
) -> Campaign:
    """AC-25: behind the runlog flag, emits `campaign.created` instead of the
    warm INSERT + cool-JSON write; flag off performs only the legacy writes,
    unchanged. `cwd` resolves the runlog project/root when the flag is on
    (defaults to `Path.cwd()` via `resolve_log_root`)."""
    from bathos.direction import (
        AVENUE_ID_RE,
        DirectionCampaignRecord,
        check_avenue_circling_before_create,
        check_headroom_before_screen,
        save_direction_record,
    )
    from bathos.runlog.emit import current_mode, emit_or_legacy, unit_of_work

    if mode not in CAMPAIGN_MODES:
        raise CampaignError(f"mode must be {_modes_phrase()}, got {mode!r}")

    clean_avenue = (avenue_id or "").strip()
    if clean_avenue and not AVENUE_ID_RE.fullmatch(clean_avenue):
        raise CampaignError(f"avenue_id {clean_avenue!r} must match {AVENUE_ID_RE.pattern}")
    clean_role = (metric_role or "").strip()
    if clean_role not in ("", "intermediate", "end"):
        raise CampaignError(
            f"metric_role must be '', 'intermediate', or 'end', got {metric_role!r}"
        )

    ws_root = (
        Path(workspace_root).expanduser().resolve()
        if workspace_root is not None and str(workspace_root).strip()
        else (Path(cwd).resolve() if cwd is not None else None)
    )

    headroom_res = check_headroom_before_screen(
        project_slug=project_slug,
        target_metric=target_metric,
        metric_role=clean_role,
        end_metric=end_metric,
        headroom_run_id=headroom_run_id,
        headroom_waiver=headroom_waiver,
        headroom_waiver_owner=headroom_waiver_owner,
        catalog_dir=catalog_dir,
        workspace_root=ws_root,
        db=db,
    )
    for w in headroom_res.get("warnings", []):
        print(f"WARNING: {w}")

    check_avenue_circling_before_create(
        avenue_id=clean_avenue,
        mode=mode,
        target_metric=target_metric,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_change=scope_change,
        project_root=ws_root,
        catalog_dir=catalog_dir,
        db=db,
    )

    if parent_campaign_id:
        resolved_parent = _resolve_existing_campaign_id(
            _known_campaign_ids(db, catalog_dir), parent_campaign_id
        )
        if resolved_parent is not None:
            parent_campaign_id = resolved_parent
    campaign_id = str(uuid4())
    started_at = datetime.now(UTC).isoformat()
    campaign = Campaign(
        id=campaign_id,
        project_slug=project_slug,
        name=name,
        mode=mode,
        question=question,
        hypothesis=hypothesis,
        status="open",
        started_at=started_at,
        parent_campaign_id=parent_campaign_id,
    )

    def _legacy_write() -> None:
        db.execute(
            "INSERT INTO campaigns (id, project_slug, name, mode, question, hypothesis, status, started_at, parent_campaign_id) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            [
                campaign_id,
                project_slug,
                name,
                mode,
                question,
                hypothesis,
                started_at,
                parent_campaign_id,
            ],
        )
        # Same position as before step 2b: after the INSERT, before the cool write.
        # Use campaign_name field since 'name' is reserved by logging.LogRecord
        event("campaign.create", campaign_id=campaign_id, campaign_name=name)
        if catalog_dir is not None:
            write_campaign_cool(campaign, catalog_dir)

    with unit_of_work(catalog_dir):
        emit_or_legacy(
            kind="campaign.created",
            entity=[campaign_id],
            data=asdict(campaign),
            legacy_write=_legacy_write,
            cwd=cwd,
        )
        if current_mode():
            event("campaign.create", campaign_id=campaign_id, campaign_name=name)

    has_dir_fields = any(
        [
            clean_avenue,
            (target_metric or "").strip(),
            clean_role,
            (end_metric or "").strip(),
            (headroom_run_id or "").strip(),
            (headroom_waiver or "").strip(),
            (headroom_waiver_owner or "").strip(),
            scope_n is not None and str(scope_n).strip() != "",
            (scope_model or "").strip(),
            (scope_regime or "").strip(),
            (scope_change or "").strip(),
            is_headroom_campaign,
        ]
    )
    if has_dir_fields and catalog_dir is not None:
        scope_dict: dict[str, Any] = {}
        if scope_n is not None and str(scope_n).strip() != "":
            scope_dict["n"] = scope_n
        if (scope_model or "").strip():
            scope_dict["model"] = scope_model.strip()
        if (scope_regime or "").strip():
            scope_dict["regime"] = scope_regime.strip()
        dir_rec = DirectionCampaignRecord(
            campaign_id=campaign_id,
            project_slug=project_slug,
            avenue_id=clean_avenue,
            target_metric=(target_metric or "").strip(),
            metric_role=clean_role,
            end_metric=(end_metric or "").strip(),
            headroom_run_id=(headroom_run_id or "").strip(),
            headroom_waiver=(headroom_waiver or "").strip(),
            headroom_waiver_owner=(headroom_waiver_owner or "").strip(),
            scope=scope_dict,
            scope_change=(scope_change or "").strip(),
            is_headroom_campaign=is_headroom_campaign,
            created_at=started_at,
            updated_at=started_at,
        )
        save_direction_record(dir_rec, catalog_dir)
    return campaign


def campaign_add_warnings_for_run(run) -> list[str]:
    """One warning when a run's stored gate record does not say its code was pushed (#4272).
    Advisory only: the add is never refused for it."""
    import json as _json

    meta = run.get("metadata") if isinstance(run, dict) else getattr(run, "metadata", None)
    if isinstance(meta, str):
        try:
            meta = _json.loads(meta) if meta else {}
        except ValueError:
            meta = {}
    gate = meta.get("pushed_gate") if isinstance(meta, dict) else None
    if not isinstance(gate, dict) or gate.get("status") == "passed":
        return []
    run_id = run.get("id", "") if isinstance(run, dict) else getattr(run, "id", "")
    return [
        f"warning: run {str(run_id)[:8]}: not verified as pushed "
        f"(gate status {gate.get('status')}); the campaign add was kept"
    ]


def campaign_add_warnings(run_id: str, catalog_dir: Path, db=None) -> list[str]:
    """`campaign_add_warnings_for_run` for a stored run, looked up as `bth show` does (index in
    log mode), or on ``db`` when the caller holds the warm catalog open. Never raises."""
    from bathos.query import get_run

    try:
        if db is not None:
            row = db.execute("SELECT metadata FROM runs WHERE id = ?", [run_id]).fetchone()
            if row:
                found = {"id": run_id, "metadata": row[0]}
                if warned := campaign_add_warnings_for_run(found):
                    return warned
                return _no_record_warning(row[0], run_id)
        run = get_run(run_id, Path(catalog_dir), allow_cool_fallback=True)
    except Exception:  # noqa: BLE001 - advisory only; the add must not fail for it
        return []
    if run is None:
        return []
    return campaign_add_warnings_for_run(run) or _no_record_warning(run.metadata, run_id)


def _no_record_warning(meta, run_id: str) -> list[str]:
    """A stored run with no gate record was never checked: say so rather than stay silent."""
    stored = _json_or_empty(meta) if isinstance(meta, str) else (meta or {})
    if "pushed_gate" in stored:
        return []
    return [
        f"warning: run {run_id[:8]}: no pushed-branch record, so nothing was checked; "
        "the campaign add was kept"
    ]


def _json_or_empty(text: str) -> dict:
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def add_run_to_campaign(
    db,
    campaign_id: str,
    run_id: str,
    catalog_dir: Path | None = None,
    *,
    cwd: Path | None = None,
    proposed_tasks: int | list[object] | str | None = None,
) -> None:
    """Add run to campaign (idempotent). For sequential campaigns, computes e-value and applies threshold lock.

    AC-25: two write sites behind the runlog flag -- `campaign.threshold_set`
    (only when a sidecar's `popper_stopping_threshold` locks the campaign's
    previously-unset threshold) and `campaign.run_added` (the `campaign_runs`
    insert plus the run's own `campaign_id` backfill, which the flag-on fold
    instead derives from this same event -- see "Fold rules": campaign
    membership is the union of `campaign.run_added`, `campaign_run.imported`,
    and `run.started.data.campaign_id`). `cwd` resolves the runlog project/root
    when the flag is on (defaults to `Path.cwd()` via `resolve_log_root`).

    Once the run is attached, the step-back triggers are evaluated for the campaign
    (FR-12, Decision D1): a fired trigger raises an advisory level and prints a warning, and
    never blocks or fails the add. `proposed_tasks` is the array/batch size being launched,
    for the scale-up trigger.
    """
    from bathos.runlog.emit import current_mode, unit_of_work

    hook_db = None
    with unit_of_work(catalog_dir):
        # Flag on, the legacy `bathos.db` a caller hands in is frozen at
        # cut-over: campaigns and runs recorded since then live only in the
        # folded index (debt #2841). Read from the index instead, current as
        # of now and with no other add between the read and the emit (#2843).
        if catalog_dir is not None and current_mode():
            with campaign_add_lock(catalog_dir):
                _fold_pending_events(catalog_dir)
                read_db = connect_read(catalog_dir)
                try:
                    _add_run_to_campaign_impl(read_db, campaign_id, run_id, catalog_dir, cwd=cwd)
                finally:
                    read_db.close()
        elif db is None and catalog_dir is not None:
            prepare_catalog_for_conclude(catalog_dir)
            owned_db = connect_catalog_db(catalog_dir, read_only=False)
            if owned_db is None:
                raise CampaignError(
                    f"Catalog database not found at {Path(catalog_dir) / 'bathos.db'}; "
                    "run `bth compact` first"
                )
            try:
                _add_run_to_campaign_impl(owned_db, campaign_id, run_id, catalog_dir, cwd=cwd)
            finally:
                owned_db.close()
        else:
            _add_run_to_campaign_impl(db, campaign_id, run_id, catalog_dir, cwd=cwd)
            # A connection the caller still holds open is the only one DuckDB lets us read on.
            hook_db = db
    if catalog_dir is not None:
        import sys as _sys

        for line in campaign_add_warnings(run_id, catalog_dir, db=hook_db):
            print(line, file=_sys.stderr)
    run_stepback_triggers_nonblocking(
        campaign_id,
        catalog_dir,
        db=hook_db,
        cwd=cwd,
        proposed_tasks=proposed_tasks,
        source="add_run_to_campaign",
    )


def run_stepback_triggers_nonblocking(
    campaign_id: str,
    catalog_dir: Path | None,
    *,
    db=None,
    cwd: Path | None = None,
    proposed_tasks: int | list[object] | str | None = None,
    source: str = "lifecycle",
) -> dict[str, Any] | None:
    """Evaluate the campaign's step-back triggers at a lifecycle seam; never raises.

    Run completion and `campaign add` call this (FR-12, Decision D1: advisory, non-blocking).
    Any failure -- no catalog to persist to, an unreadable sidecar, a broken index -- is logged and
    swallowed, so it can never fail the run or the add that triggered it. Returns the engine
    result, or None when nothing was evaluated.
    """
    if catalog_dir is None or not campaign_id:
        return None
    try:
        from bathos.stepback.engine import run_stepback_triggers

        res = run_stepback_triggers(
            campaign_id,
            catalog_dir=catalog_dir,
            db=db,
            workspace_root=cwd,
            proposed_tasks=proposed_tasks,
            require_sidecar=False,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "step-back trigger evaluation (%s) skipped for campaign %s: %s",
            source,
            str(campaign_id)[:8],
            exc,
        )
        return None
    if res.get("escalated"):
        level = res.get("escalation_level")
        print(
            f"WARNING: step-back triggers fired on campaign {str(res.get('campaign_id', campaign_id))[:8]}"
            f" ({', '.join(res.get('active_triggers') or []) or 'no named trigger'}): "
            f"advisory raised to Level {level}. Review with "
            f"`bth stepback review --campaign-id {res.get('campaign_id', campaign_id)}`.",
            file=sys.stderr,
        )
    return res


def _unimported_legacy_run(catalog_dir: Path | None, run_id: str) -> bool:
    """True if `run_id` exists only as a legacy cool fragment (debt #2841).

    After cut-over, a fragment pulled from a host that is not cut over (or
    written by an older bathos) never reaches the index until
    `bth migrate --import-legacy` turns it into a `run.imported` event.
    """
    if catalog_dir is None:
        return False
    from bathos.catalog import iter_run_fragments

    name = f"run_{run_id}.parquet"
    return any(f.name == name for f in iter_run_fragments(Path(catalog_dir) / "runs"))


def _unimported_legacy_campaign(catalog_dir: Path | None, campaign_id: str) -> bool:
    """True if `campaign_id` exists only as a legacy cool campaign JSON or frozen DB row (debt #2841)."""
    if catalog_dir is None or not campaign_id:
        return False
    cat_path = Path(catalog_dir)
    if any(
        c.id == campaign_id or c.id.startswith(campaign_id) for c in read_cool_campaigns(cat_path)
    ):
        return True
    from bathos.index import connect_legacy

    for db_name in ("bathos.db.frozen", "bathos.db"):
        legacy_db = cat_path / db_name
        if not legacy_db.is_file():
            continue
        opened = connect_legacy(legacy_db)
        if isinstance(opened, dict):
            continue
        try:
            rows = opened.execute("SELECT id FROM campaigns").fetchall()
            if any(r[0] and (r[0] == campaign_id or r[0].startswith(campaign_id)) for r in rows):
                return True
        except duckdb.Error:
            pass
        finally:
            opened.close()
    return False


def _parse_run_metadata_dict(raw_meta: object) -> dict[str, object]:
    """Parse a run's JSON metadata payload into a dict, returning {} on absence/error."""
    if isinstance(raw_meta, dict):
        return raw_meta
    if isinstance(raw_meta, str) and raw_meta.strip() and raw_meta.strip() != "{}":
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _read_run_metadata_for_evalue(db, run_id: str, raw_meta: object = None) -> dict[str, object]:
    """Resolve run result metadata for continuous e-value lookup.

    Prefers ``raw_meta`` (from `runs.metadata` or cool `Run.metadata`), falling back
    to querying `runs.metadata` or log-mode `run.finished` events on ``db``.
    """
    parsed = _parse_run_metadata_dict(raw_meta)
    if parsed or db is None:
        return parsed
    try:
        rows = db.execute("SELECT metadata FROM runs WHERE id = ?", [run_id]).fetchall()
        if rows:
            parsed = _parse_run_metadata_dict(rows[0][0])
            if parsed:
                return parsed
    except duckdb.Error:
        pass
    try:
        ev_rows = db.execute(
            "SELECT data FROM events WHERE kind = 'run.finished' AND entity_key = ? "
            "ORDER BY ts DESC, eid DESC LIMIT 1",
            [json.dumps([run_id])],
        ).fetchall()
        if ev_rows:
            ev_data = json.loads(ev_rows[0][0]) if isinstance(ev_rows[0][0], str) else ev_rows[0][0]
            if isinstance(ev_data, dict):
                return _parse_run_metadata_dict(ev_data.get("metadata"))
    except (duckdb.Error, json.JSONDecodeError, TypeError):
        pass
    return {}


def _check_exploratory_parity_run_for_claim_campaign(
    *,
    campaign_id: str,
    run_id: str,
    resolved_sidecar: Any,
    run_raw_metadata: object,
    gate_root: Path,
    run_declaration_blob_sha256: str = "",
) -> None:
    """Refuse adding a run bound to an exploratory parity record into a claim-bound campaign (WP51)."""
    import tomllib

    from bathos.parity.ledger import KIND_DECLARATION, read_entries
    from bathos.parity.store import ParityStore, resolve_parity_store, resolve_start_dir

    meta = _parse_run_metadata_dict(run_raw_metadata)
    if str(meta.get("parity_mode") or "").strip() == "exploratory":
        raise CampaignError(
            f"Cannot add run {run_id[:8]} to claim-bound campaign {campaign_id[:8]}: "
            "run belongs to an exploratory parity record (spec §3.13, §3.17.2, WP51)"
        )

    parity_rec_id = ""
    parity_decl_rel = ""
    if resolved_sidecar is not None:
        parity_rec_id = str(getattr(resolved_sidecar, "parity_record", "") or "").strip()
        parity_decl_rel = str(getattr(resolved_sidecar, "parity_declaration", "") or "").strip()
    if not parity_rec_id:
        raw_rec = meta.get("parity_record") or meta.get("record_id")
        raw_parity = meta.get("parity")
        if isinstance(raw_rec, str) and raw_rec.strip():
            parity_rec_id = raw_rec.strip()
        elif isinstance(raw_parity, dict):
            parity_rec_id = str(raw_parity.get("record") or "").strip()

    decl_blob_sha = run_declaration_blob_sha256.strip().lower()
    if not parity_rec_id and not parity_decl_rel and not decl_blob_sha:
        return

    decl_candidates: list[Path] = []
    if parity_decl_rel:
        decl_candidates.append((gate_root / parity_decl_rel).resolve())
        sc_path = (
            getattr(resolved_sidecar, "source_path", None) if resolved_sidecar is not None else None
        )
        if sc_path is not None:
            decl_candidates.append((Path(sc_path).parent / parity_decl_rel).resolve())

    for cand in decl_candidates:
        if cand.is_file():
            try:
                parsed = tomllib.loads(cand.read_bytes().decode("utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                continue
            parity_sec = parsed.get("parity") if isinstance(parsed, dict) else None
            if (
                isinstance(parity_sec, dict)
                and str(parity_sec.get("mode") or "").strip() == "exploratory"
            ):
                rec_label = str(parity_sec.get("record_id") or parity_rec_id or cand.name)
                raise CampaignError(
                    f"Cannot add run {run_id[:8]} to claim-bound campaign {campaign_id[:8]}: "
                    f"run belongs to exploratory parity record {rec_label!r} (spec §3.13, §3.17.2, WP51)"
                )

    if not parity_rec_id and not decl_blob_sha:
        return

    try:
        store_res = resolve_parity_store(start_dir=resolve_start_dir(gate_root))
    except Exception:
        return
    if store_res.path is None:
        return

    store = ParityStore(
        store_res.path, max_files=store_res.max_files, max_bytes=store_res.max_bytes
    )
    if decl_blob_sha and store.has(decl_blob_sha):
        try:
            parsed_blob = tomllib.loads(store.get_bytes(decl_blob_sha).decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            parsed_blob = {}
        parity_sec = parsed_blob.get("parity") if isinstance(parsed_blob, dict) else None
        if (
            isinstance(parity_sec, dict)
            and str(parity_sec.get("mode") or "").strip() == "exploratory"
        ):
            rec_label = str(parity_sec.get("record_id") or parity_rec_id or decl_blob_sha[:12])
            raise CampaignError(
                f"Cannot add run {run_id[:8]} to claim-bound campaign {campaign_id[:8]}: "
                f"run belongs to exploratory parity record {rec_label!r} (spec §3.13, §3.17.2, WP51)"
            )
    if not parity_rec_id:
        return
    latest_sha = ""
    for le in read_entries(store.root):
        if le.kind == KIND_DECLARATION and le.record_id == parity_rec_id:
            latest_sha = str(le.declaration_sha256 or "").strip().lower()
    if not latest_sha:
        reg_file = store.root / "registrations" / f"{parity_rec_id}.json"
        if reg_file.is_file():
            try:
                latest_sha = (
                    str(
                        json.loads(reg_file.read_text(encoding="utf-8")).get("declaration_sha256")
                        or ""
                    )
                    .strip()
                    .lower()
                )
            except (OSError, ValueError, TypeError):
                latest_sha = ""
    if not latest_sha:
        first_file = store.root / "declarations" / parity_rec_id / "first.json"
        if first_file.is_file():
            try:
                latest_sha = (
                    str(
                        json.loads(first_file.read_text(encoding="utf-8")).get("declaration_sha256")
                        or ""
                    )
                    .strip()
                    .lower()
                )
            except (OSError, ValueError, TypeError):
                latest_sha = ""
    if latest_sha and store.has(latest_sha):
        try:
            parsed = tomllib.loads(store.get_bytes(latest_sha).decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            parsed = {}
        parity_sec = parsed.get("parity") if isinstance(parsed, dict) else None
        if (
            isinstance(parity_sec, dict)
            and str(parity_sec.get("mode") or "").strip() == "exploratory"
        ):
            raise CampaignError(
                f"Cannot add run {run_id[:8]} to claim-bound campaign {campaign_id[:8]}: "
                f"run belongs to exploratory parity record {parity_rec_id!r} (spec §3.13, §3.17.2, WP51)"
            )


def _add_run_to_campaign_impl(
    db,
    campaign_id: str,
    run_id: str,
    catalog_dir: Path | None = None,
    *,
    cwd: Path | None = None,
) -> None:
    from bathos.runlog.emit import current_mode, emit_or_legacy

    log_mode = current_mode()
    if db is None:
        raise CampaignError("No catalog database connection available")
    # Flag on: the cool campaign JSONs were imported at cut-over and new
    # campaigns are events only, so the index is the sole source of ids.
    try:
        campaign_id = _resolve_campaign_id(
            db, campaign_id, catalog_dir=None if log_mode else catalog_dir
        )
    except CampaignError as e:
        if (
            log_mode
            and "not found" in str(e)
            and _unimported_legacy_campaign(catalog_dir, campaign_id)
        ):
            raise CampaignError(
                f"Campaign not found in the log index: {campaign_id}. It exists only as a "
                "legacy campaign record (synced from a host that is not cut over, or "
                "predating cut-over); run `bth migrate --import-legacy`, then retry."
            ) from e
        if "Campaign not found:" in str(e) and catalog_dir is not None:
            mode_label = "log" if log_mode else "legacy"
            raise CampaignError(
                f"Campaign not found: {campaign_id} "
                f"(catalog={catalog_dir}, mode={mode_label}; "
                "run `bth campaign ls` to list existing campaigns)"
            ) from e
        raise
    # Flag on: events only -- the cool->warm ingest is a legacy write (spec "Mode").
    if catalog_dir is not None and not log_mode:
        ingest_cool_campaigns(db, catalog_dir)
    campaign_rows = db.execute(
        "SELECT mode, started_at, stopping_threshold FROM campaigns WHERE id = ?", [campaign_id]
    ).fetchall()
    if not campaign_rows:
        raise CampaignError(f"Campaign not found: {campaign_id}")
    campaign_mode, campaign_started_at, campaign_threshold = campaign_rows[0]
    campaign_project_slug = ""
    try:
        proj_row = db.execute(
            "SELECT project_slug FROM campaigns WHERE id = ?", [campaign_id]
        ).fetchone()
        if proj_row and proj_row[0]:
            campaign_project_slug = str(proj_row[0])
    except (duckdb.BinderException, duckdb.CatalogException):
        pass
    # A catalog from before claim registration has no claim_path column: nothing is claim-bound.
    try:
        claim_row = db.execute(
            "SELECT claim_path FROM campaigns WHERE id = ?", [campaign_id]
        ).fetchone()
    except (duckdb.BinderException, duckdb.CatalogException):
        # DuckDB reports a missing column as a BinderException (a missing table as a
        # CatalogException); any other error is a real failure and propagates.
        claim_row = None
    campaign_claim_path = claim_row[0] if claim_row else None

    run_sidecar_sha256 = ""
    run_raw_metadata: object = None
    try:
        run_rows = db.execute(
            "SELECT timestamp, outcome, sidecar_path, sidecar_sha256, metadata FROM runs WHERE id = ?",
            [run_id],
        ).fetchall()
        if run_rows:
            run_timestamp, run_outcome, run_sidecar_path, raw_sha, run_raw_metadata = run_rows[0]
            run_sidecar_sha256 = raw_sha or ""
    except duckdb.BinderException:
        try:
            run_rows = db.execute(
                "SELECT timestamp, outcome, sidecar_path, sidecar_sha256 FROM runs WHERE id = ?",
                [run_id],
            ).fetchall()
        except duckdb.BinderException:
            run_rows = [
                (*r, "")
                for r in db.execute(
                    "SELECT timestamp, outcome, sidecar_path FROM runs WHERE id = ?", [run_id]
                ).fetchall()
            ]
        if run_rows:
            run_timestamp, run_outcome, run_sidecar_path, raw_sha = run_rows[0]
            run_sidecar_sha256 = raw_sha or ""
    if not run_rows:
        if log_mode and _unimported_legacy_run(catalog_dir, run_id):
            raise CampaignError(
                f"Run not found in the log index: {run_id}. It exists only as a legacy "
                "cool fragment (pulled from a host that is not cut over, or written by an "
                "older bathos); run `bth migrate --import-legacy`, then retry."
            )
        raise CampaignError(f"Run not found: {run_id}")

    run_project_slug = ""
    try:
        rproj_row = db.execute("SELECT project_slug FROM runs WHERE id = ?", [run_id]).fetchone()
        if rproj_row and rproj_row[0]:
            run_project_slug = str(rproj_row[0])
    except (duckdb.BinderException, duckdb.CatalogException):
        pass
    if campaign_project_slug and run_project_slug and campaign_project_slug != run_project_slug:
        print(
            f"Warning: cross-project attachment: run {run_id} belongs to project "
            f"{run_project_slug!r}, but campaign {campaign_id} belongs to project "
            f"{campaign_project_slug!r}.",
            file=sys.stderr,
        )

    from pathlib import Path as _P

    from bathos.sidecar import SidecarError, resolve_sidecar_for_run, snapshot_sidecar_declaration

    cat_path = _P(catalog_dir) if catalog_dir else None
    resolved_sidecar = None
    if run_sidecar_path or run_sidecar_sha256 or log_mode:
        try:
            resolved_sidecar = resolve_sidecar_for_run(
                run_sidecar_path,
                catalog_dir=cat_path,
                sidecar_sha256=run_sidecar_sha256,
                run_id=run_id,
                db=db,
            )
        except SidecarError:
            resolved_sidecar = None
    if resolved_sidecar is not None and cat_path is not None:
        snapshot_sidecar_declaration(
            resolved_sidecar, cat_path, run_id=run_id, sha256=run_sidecar_sha256
        )

    from bathos.errors import HIDDEN_STATE_TO_EXCEPTION, ResultHiddenError
    from bathos.validity import resolve_validity

    v_map = resolve_validity([run_id], cat_path or _P.cwd(), db=db)
    v = v_map.get(run_id)
    if v and v.is_hidden:
        exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
        raise exc_cls(
            f"Cannot add run {run_id} to campaign: run is hidden ({v.state}): {v.reason or ''}",
            run_id=run_id,
            state=v.state,
            defect_id=v.defect_id,
            reason=v.reason,
            replacement_id=v.replacement_id,
        )
    # OD-6: Warn-only on estimand mixing
    if v and v.estimand_marker:
        pkg = v.estimand_marker.split(":")[0]
        ex_members = union_campaign_member_ids(db, campaign_id, cat_path)
        if ex_members:
            ex_vmap = resolve_validity(ex_members, cat_path or _P.cwd(), db=db)
            ex_markers = {
                ev.estimand_marker
                for ev in ex_vmap.values()
                if ev.estimand_marker and ev.estimand_marker.startswith(f"{pkg}:")
            }
            if ex_markers and v.estimand_marker not in ex_markers:
                print(
                    f"Warning: adding run {run_id} introduces mixed estimand epochs for {pkg}: "
                    f"{v.estimand_marker} vs existing {sorted(ex_markers)}. "
                    "Campaign conclude will require --allow-mixed-estimand justification.",
                    file=sys.stderr,
                )

    # ── STEPBACK REVIEW & ESCALATION LIFECYCLE HOOK (Decision D1) ───────────────
    # Non-blocking advisory warning by default; blocks only when opt-in enforce=true.
    from bathos.stepback.catalog import get_escalation_state
    from bathos.stepback.escalation import get_execution_advisory

    try:
        esc_state = get_escalation_state(campaign_id, catalog_dir=catalog_dir, db=db)
        advisory = get_execution_advisory(campaign_id, esc_state)
        if advisory is not None:
            level_label = {
                1: "Advisory Warning (Level 1)",
                2: "Step-Back Hold (Level 2)",
                3: "Human Chair Escalation (Level 3)",
            }.get(esc_state.current_level, f"Level {esc_state.current_level}")
            reason = esc_state.active_triggers or "Active escalation"
            print(
                f"WARNING: Active step-back {level_label} on campaign {campaign_id[:8]}! Reason: {reason}",
                file=sys.stderr,
            )

            enforce = bool(advisory["blocked"])
            if not enforce and resolved_sidecar is not None:
                stepback_cfg = getattr(resolved_sidecar, "stepback", {})
                if isinstance(stepback_cfg, dict):
                    enf_val = stepback_cfg.get("enforce")
                    if (isinstance(enf_val, bool) and enf_val) or str(enf_val).strip().lower() in (
                        "1",
                        "true",
                        "yes",
                    ):
                        enforce = True

            if enforce and esc_state.current_level >= 2:
                raise CampaignError(
                    f"Cannot add run {run_id[:8]} to campaign {campaign_id[:8]}: "
                    f"step-back enforcement enabled and campaign has active {level_label}"
                )
    except CampaignError:
        raise
    except Exception as e:
        logging.getLogger(__name__).debug(f"Stepback escalation check in add_run skipped: {e}")

    run_decl_blob_sha = ""
    try:
        decl_row = db.execute(
            "SELECT declaration_blob_sha256 FROM runs WHERE id = ?", [run_id]
        ).fetchone()
        if decl_row and decl_row[0]:
            run_decl_blob_sha = str(decl_row[0]).strip().lower()
    except (duckdb.BinderException, duckdb.CatalogException):
        pass

    # Spec 261026 D3: a run entering a claim-bound campaign (claim_path IS NOT NULL) must have
    # declared [breakdown] for the worst-case aggregates its verdict reads. Refused before
    # `threshold_set` below so a refused add leaves no trace.
    if campaign_claim_path:
        from pathlib import Path as _Path  # `Path` is rebound locally further down this function

        from bathos.breakdown_gate import check_runs, fetch_member_runs, refuse_on_findings
        from bathos.workspace import resolve_workspace

        gate_root = resolve_workspace(cwd or _Path.cwd()).fs_root
        _check_exploratory_parity_run_for_claim_campaign(
            campaign_id=campaign_id,
            run_id=run_id,
            resolved_sidecar=resolved_sidecar,
            run_raw_metadata=run_raw_metadata,
            gate_root=gate_root,
            run_declaration_blob_sha256=run_decl_blob_sha,
        )
        refuse_on_findings(
            check_runs(
                fetch_member_runs(
                    db,
                    [run_id],
                    catalog_dir,
                    cool_runs=[] if log_mode else None,
                    log_mode=log_mode,
                ),
                gate_root,
                db=db,
                log_mode=log_mode,
            ),
            f"Cannot add run {run_id[:8]} to claim-bound campaign {campaign_id[:8]}",
        )

    # Enforce temporal ordering for confirmation campaigns
    if campaign_mode == "confirmation":
        try:
            campaign_dt = datetime.fromisoformat(campaign_started_at)
            if campaign_dt.tzinfo is None:
                campaign_dt = campaign_dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            campaign_dt = None

        # The index stores `runs.timestamp` as VARCHAR; the legacy warm tier
        # as TIMESTAMP. Accept both so the ordering check holds in log mode.
        run_dt = run_timestamp if isinstance(run_timestamp, datetime) else None
        if isinstance(run_timestamp, str):
            with suppress(ValueError):
                run_dt = datetime.fromisoformat(run_timestamp)
        if run_dt is not None and run_dt.tzinfo is None:
            run_dt = run_dt.replace(tzinfo=UTC)

        if campaign_dt is not None and run_dt is not None and run_dt < campaign_dt:
            raise CampaignError(
                f"Cannot add run {run_id} to confirmation campaign {campaign_id}: "
                f"run timestamp ({run_dt.isoformat()}) predates campaign creation ({campaign_dt.isoformat()})"
            )

    if campaign_mode == "sequential":
        # Compute e-value from sidecar (preferring live file, falling back to frozen snapshot)
        evalue = 1.0
        sidecar_stopping_threshold = None
        if resolved_sidecar is not None:
            result_values = (
                _read_run_metadata_for_evalue(db, run_id, run_raw_metadata)
                if resolved_sidecar.popper_continuous is not None
                else None
            )
            evalue = (
                1.0
                if run_outcome in ("invalid_measurement", "invariant_fail")
                or run_outcome in EPISTEMIC_OUTCOME_LABELS
                else compute_evalue(
                    resolved_sidecar,
                    run_outcome or "unknown",
                    result_values=result_values,
                    run_failed=lookup_run_failed_reason(db, run_id) is not None,
                )
            )
            sidecar_stopping_threshold = resolved_sidecar.popper_stopping_threshold

        # Assign seq_position (1-based, monotonically increasing per campaign)
        pos_row = db.execute(
            "SELECT COALESCE(MAX(seq_position), 0) + 1 FROM campaign_runs WHERE campaign_id = ?",
            [campaign_id],
        ).fetchone()
        seq_position = pos_row[0] if pos_row else 1

        # Threshold lock logic (only locks for non-error/non-unknown/non-epistemic outcomes)
        is_neutral_outcome = (
            run_outcome is None or run_outcome == "error" or run_outcome in NEUTRAL_OUTCOME_LABELS
        )
        if not is_neutral_outcome:
            if (
                campaign_threshold is None
                and sidecar_stopping_threshold is not None
                # A failed run is no evidence, so it does not set the campaign's threshold.
                and lookup_run_failed_reason(db, run_id) is None
            ):
                # Lock threshold from this sidecar (AC-25: campaign.threshold_set)
                def _threshold_legacy_write() -> None:
                    db.execute(
                        "UPDATE campaigns SET stopping_threshold = ? WHERE id = ?",
                        [sidecar_stopping_threshold, campaign_id],
                    )
                    if catalog_dir is not None:
                        refreshed = get_campaign(db, campaign_id, catalog_dir=catalog_dir)
                        if refreshed is not None:
                            write_campaign_cool(refreshed, catalog_dir)

                emit_or_legacy(
                    kind="campaign.threshold_set",
                    entity=[campaign_id],
                    data={"stopping_threshold": sidecar_stopping_threshold},
                    legacy_write=_threshold_legacy_write,
                    cwd=cwd,
                )
                campaign_threshold = sidecar_stopping_threshold
            elif campaign_threshold is not None and sidecar_stopping_threshold is not None:
                if sidecar_stopping_threshold != campaign_threshold:
                    n_runs = db.execute(
                        "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND seq_position IS NOT NULL",
                        [campaign_id],
                    ).fetchone()[0]
                    raise CampaignError(
                        f"Cannot change stopping_threshold for campaign {campaign_id[:8]}: "
                        f"{n_runs} non-error run(s) already added (threshold locked at {campaign_threshold}). "
                        f"To use a different threshold, create a new campaign with "
                        f"--parent {campaign_id[:8]} to preserve lineage."
                    )
    else:
        evalue = None
        seq_position = None

    # AC-25: campaign.run_added -- the campaign_runs insert plus the run's own
    # campaign_id backfill (skipped when the flag is on; the fold derives
    # membership from this event instead, see "Fold rules").
    def _run_added_legacy_write() -> None:
        if campaign_mode == "sequential":
            db.execute(
                "INSERT INTO campaign_runs (campaign_id, run_id, evalue, seq_position) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                [campaign_id, run_id, evalue, seq_position],
            )
        else:
            db.execute(
                "INSERT INTO campaign_runs (campaign_id, run_id, evalue, seq_position) VALUES (?, ?, NULL, NULL) ON CONFLICT DO NOTHING",
                [campaign_id, run_id],
            )
        if catalog_dir is not None:
            from bathos.catalog import read_runs, write_run

            for run in read_runs(catalog_dir):
                if run.id == run_id:
                    run.campaign_id = campaign_id
                    write_run(run, catalog_dir)
                    break

    run_added_data: dict[str, object] = {
        "campaign_id": campaign_id,
        "run_id": run_id,
        "evalue": evalue,
        "seq_position": seq_position,
    }
    if resolved_sidecar is not None:
        run_added_data["sidecar"] = resolved_sidecar.to_declaration()

    emit_or_legacy(
        kind="campaign.run_added",
        entity=[campaign_id, run_id],
        data=run_added_data,
        legacy_write=_run_added_legacy_write,
        cwd=cwd,
    )


def link_cool_runs_to_campaigns(
    db, cool_runs, catalog_dir: Path | None = None, campaign_id: str | None = None
) -> None:
    """Insert campaign_runs from parquet campaign_id; fill sequential e-values.

    Does not enforce confirmation temporal ordering — cool fragments already stamped membership.
    Sequential rank is the union of parquet campaign_id stamps and warm campaign_runs.
    Catalog-wide compact skips a campaign on threshold mismatch instead of aborting.
    Resolves unique prefix campaign IDs and skips orphaned references with no campaign row.
    """
    from types import SimpleNamespace

    from bathos.sidecar import SidecarError, resolve_sidecar_for_run

    logger = logging.getLogger(__name__)
    known_campaign_ids = {r[0] for r in db.execute("SELECT id FROM campaigns").fetchall() if r[0]}

    members = []
    resolved_cids: dict[str, str] = {}
    for r in cool_runs:
        if not r.campaign_id:
            continue
        target_cid = _resolve_existing_campaign_id(known_campaign_ids, r.campaign_id)
        if target_cid is None:
            logger.warning(
                "Skipping cool run %s referencing missing/ambiguous campaign_id %r",
                r.id,
                r.campaign_id,
            )
            continue
        if campaign_id is not None and target_cid != campaign_id:
            continue
        resolved_cids[r.id] = target_cid
        members.append(r)

    for run in members:
        db.execute(
            """
            INSERT INTO campaign_runs (campaign_id, run_id)
            VALUES (?, ?)
            ON CONFLICT DO NOTHING
            """,
            [resolved_cids[run.id], run.id],
        )

    def _run_sort_key(r):
        ts = r.timestamp
        if ts is None:
            ts = datetime.min.replace(tzinfo=UTC)
        elif getattr(ts, "tzinfo", None) is None:
            ts = ts.replace(tzinfo=UTC)
        return (ts, r.id)

    cids: set[str] = set(resolved_cids.values())
    try:
        for row in db.execute("SELECT DISTINCT campaign_id FROM campaign_runs").fetchall():
            if row[0] and row[0] in known_campaign_ids:
                cids.add(row[0])
    except duckdb.Error:
        pass
    if campaign_id is not None:
        cids = {campaign_id}

    parquet_by_cid: dict[str, list] = defaultdict(list)
    for run in members:
        parquet_by_cid[resolved_cids[run.id]].append(run)

    for cid in cids:
        mode_row = db.execute(
            "SELECT mode, stopping_threshold FROM campaigns WHERE id = ?", [cid]
        ).fetchone()
        if not mode_row or mode_row[0] != "sequential":
            continue
        by_id: dict[str, Any] = {}
        for run in parquet_by_cid.get(cid, []):
            by_id[run.id] = run
        try:
            try:
                cr_rows = db.execute(
                    """
                    SELECT cr.run_id, r.timestamp, r.sidecar_path, r.outcome, r.sidecar_sha256, r.metadata
                    FROM campaign_runs cr
                    INNER JOIN runs r ON cr.run_id = r.id
                    WHERE cr.campaign_id = ?
                    """,
                    [cid],
                ).fetchall()
            except duckdb.BinderException:
                try:
                    cr_rows = [
                        (*row, "{}")
                        for row in db.execute(
                            """
                            SELECT cr.run_id, r.timestamp, r.sidecar_path, r.outcome, r.sidecar_sha256
                            FROM campaign_runs cr
                            INNER JOIN runs r ON cr.run_id = r.id
                            WHERE cr.campaign_id = ?
                            """,
                            [cid],
                        ).fetchall()
                    ]
                except duckdb.BinderException:
                    cr_rows = [
                        (*row, "", "{}")
                        for row in db.execute(
                            """
                            SELECT cr.run_id, r.timestamp, r.sidecar_path, r.outcome
                            FROM campaign_runs cr
                            INNER JOIN runs r ON cr.run_id = r.id
                            WHERE cr.campaign_id = ?
                            """,
                            [cid],
                        ).fetchall()
                    ]
            for run_id, ts, sidecar_path, outcome, sidecar_sha256, run_meta in cr_rows:
                if run_id not in by_id:
                    by_id[run_id] = SimpleNamespace(
                        id=run_id,
                        timestamp=ts,
                        sidecar_path=sidecar_path,
                        sidecar_sha256=sidecar_sha256 or "",
                        outcome=outcome,
                        metadata=run_meta or "{}",
                        campaign_id=cid,
                    )
        except duckdb.Error:
            pass
        ordered = sorted(by_id.values(), key=_run_sort_key)
        campaign_threshold = mode_row[1]
        planned: list[tuple] = []
        mismatch: CampaignError | None = None
        pending_threshold = campaign_threshold
        for i, run in enumerate(ordered, start=1):
            sidecar_stopping_threshold = None
            evalue = None
            try:
                sidecar = resolve_sidecar_for_run(
                    run.sidecar_path,
                    catalog_dir=catalog_dir,
                    sidecar_sha256=getattr(run, "sidecar_sha256", "") or "",
                    run_id=run.id,
                    db=db,
                )
                if sidecar is not None:
                    # invalid_measurement and invariant_fail are non-verdicts: neutral, like observed.
                    result_values = (
                        _read_run_metadata_for_evalue(db, run.id, getattr(run, "metadata", None))
                        if sidecar.popper_continuous is not None
                        else None
                    )
                    evalue = (
                        1.0
                        if run.outcome in ("invalid_measurement", "invariant_fail")
                        or run.outcome in EPISTEMIC_OUTCOME_LABELS
                        else compute_evalue(
                            sidecar,
                            run.outcome or "unknown",
                            result_values=result_values,
                            run_failed=lookup_run_failed_reason(db, run.id) is not None,
                        )
                    )
                    sidecar_stopping_threshold = sidecar.popper_stopping_threshold
            except (SidecarError, ValueError):
                evalue = None
            is_neutral_outcome = (
                run.outcome is None
                or run.outcome == "error"
                or run.outcome in NEUTRAL_OUTCOME_LABELS
            )
            if (
                not is_neutral_outcome
                and pending_threshold is not None
                and sidecar_stopping_threshold is not None
                and sidecar_stopping_threshold != pending_threshold
            ):
                n_runs = db.execute(
                    "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND seq_position IS NOT NULL",
                    [cid],
                ).fetchone()[0]
                mismatch = CampaignError(
                    f"Cannot change stopping_threshold for campaign {cid[:8]}: "
                    f"{n_runs} non-error run(s) already added (threshold locked at {pending_threshold}). "
                    f"To use a different threshold, create a new campaign with "
                    f"--parent {cid[:8]} to preserve lineage."
                )
                break
            lock_threshold = None
            if (
                not is_neutral_outcome
                and pending_threshold is None
                and sidecar_stopping_threshold is not None
                and lookup_run_failed_reason(db, run.id) is None
            ):
                lock_threshold = sidecar_stopping_threshold
                pending_threshold = sidecar_stopping_threshold
            planned.append((evalue, i, run.id, lock_threshold))
        if mismatch is not None:
            if campaign_id is not None:
                raise mismatch
            event("catalog.sequential_threshold_mismatch", campaign_id=cid, error=str(mismatch))
            continue
        for evalue, i, run_id, lock_threshold in planned:
            if lock_threshold is not None:
                db.execute(
                    "UPDATE campaigns SET stopping_threshold = ? WHERE id = ?",
                    [lock_threshold, cid],
                )
                if catalog_dir is not None:
                    refreshed = get_campaign(db, cid, catalog_dir=catalog_dir)
                    if refreshed is not None:
                        write_campaign_cool(refreshed, catalog_dir)
            db.execute(
                """
                UPDATE campaign_runs SET evalue = COALESCE(?, evalue), seq_position = ?
                WHERE campaign_id = ? AND run_id = ?
                """,
                [evalue, i, cid, run_id],
            )


def _superseded_run_ids(db) -> list[str]:
    """Ids of superseded runs. Their e-values are not evidence: the successor's are."""
    for sql in (
        "SELECT entity_id FROM supersession_edges WHERE entity_type = 'run'",
        "SELECT from_id FROM supersession_edges WHERE from_type = 'run'",
    ):
        with suppress(duckdb.Error):
            return [r[0] for r in db.execute(sql).fetchall()]
    return []


def _campaign_threshold_met(db, campaign_id: str, stopping_threshold: float) -> bool:
    """Return True if all scripts in the campaign have E_n >= stopping_threshold."""
    excluded = ", ".join(
        f"'{lbl}'" for lbl in sorted({"error", "unknown", *EPISTEMIC_OUTCOME_LABELS})
    )
    rows = db.execute(
        f"""
        SELECT EXP(SUM(CASE WHEN list_contains(?, cr.run_id) THEN LEAST(LN({capped_evalue_sql()}), 0)
            ELSE LN({capped_evalue_sql()}) END)
            FILTER (WHERE r.outcome NOT IN ({excluded})))
        FROM campaign_runs cr
        INNER JOIN runs r ON cr.run_id = r.id
        WHERE cr.campaign_id = ?
        GROUP BY COALESCE(NULLIF(r.script_sha256, ''), r.sidecar_path, '_ungrouped')
    """,
        [_superseded_run_ids(db), campaign_id],
    ).fetchall()
    if not rows:
        return False
    return all((row[0] is not None and row[0] >= stopping_threshold) for row in rows)


def _resolve_campaign_id(db, campaign_id: str, catalog_dir: Path | None = None) -> str:
    """Resolve a full or short (prefix) campaign ID to a full UUID.

    Unions cool-tier JSON ids with warm `campaigns.id` before exact/prefix match
    so a partial sync cannot uniquely resolve a prefix that is ambiguous in DuckDB.
    """
    campaign_id = campaign_id.strip()
    if not campaign_id:
        raise CampaignError("Campaign not found: <empty>")
    ids: list[str] = []
    if catalog_dir is not None:
        ids.extend(c.id for c in read_cool_campaigns(catalog_dir))
    if db is not None:
        with suppress(duckdb.Error):
            ids.extend(r[0] for r in db.execute("SELECT id FROM campaigns").fetchall())
    unique = list(dict.fromkeys(ids))
    exact = [i for i in unique if i == campaign_id]
    if exact:
        return exact[0]
    prefix = [i for i in unique if i.startswith(campaign_id)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        matches = ", ".join(i[:8] for i in prefix)
        raise CampaignError(f"Ambiguous campaign ID prefix {campaign_id!r} matches: {matches}")
    raise CampaignError(f"Campaign not found: {campaign_id}")


def count_seeds_for_script(db, script_sha256: str) -> int:
    """Count distinct non-null seeds recorded across runs of a given script_sha256.

    B2-02 (AC-16): the data the stats-battery gate (B2-01) needs to enforce ">=3-seed
    ICC replication" at conclude. This function only counts; the hard-block enforcement
    itself lives in B2-01's stats_gates.py, not here.
    """
    rows = db.execute(
        "SELECT COUNT(DISTINCT seed) FROM runs WHERE script_sha256 = ? AND seed IS NOT NULL",
        [script_sha256],
    ).fetchall()
    return rows[0][0] if rows else 0


def count_runs_for_script(db, script_sha256: str) -> int:
    """Count total runs recorded for a given script_sha256.

    B2-02 (AC-16): the data the stats-battery gate (B2-01) needs to enforce the
    "N>=29-per-script_sha256" power floor at conclude.
    """
    rows = db.execute(
        "SELECT COUNT(*) FROM runs WHERE script_sha256 = ?",
        [script_sha256],
    ).fetchall()
    return rows[0][0] if rows else 0


@dataclass(frozen=True)
class ConcludedRunInfo:
    """One campaign member run's identity + artifact pointers, as known to bathos
    at conclude time -- enough for a hook to locate the run's output without
    re-querying the catalog itself."""

    run_id: str
    output_path: str | None
    sidecar_path: str | None
    content_hash: str | None


@dataclass(frozen=True)
class CampaignConcludeEvent:
    """Payload passed to every ``bathos.campaign_conclude_hooks`` entry point.

    See the "Post-conclude hooks" section of conclude_campaign()'s docstring for
    the full contract (call signature, ordering/timing, non-propagation guarantee).
    """

    campaign_id: str
    outcome_label: str
    members: tuple[ConcludedRunInfo, ...]


def _output_metadata_content_hash(metadata_json: str | None, output_path: str | None) -> str | None:
    """The sha256 recorded for ``output_path`` in a run's output_metadata JSON array.

    output_metadata entries are produced 1:1 with output_paths, keyed by "path"
    (see bathos.compact._collect_output_metadata / the compaction write path) --
    NOT necessarily all hash-bearing, since a >100MB or unreadable output is
    recorded with sha256 omitted. Matching must be by path, not by "first entry
    with a truthy hash": for a multi-output run where output_paths[0] itself has
    no recorded hash but a later output does, returning that later hash would
    silently pair ConcludedRunInfo.output_path with the wrong file's content_hash.
    """
    if not metadata_json or not output_path:
        return None
    try:
        entries = json.loads(metadata_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, dict) and entry.get("path") == output_path and entry.get("sha256"):
            return entry["sha256"]
    return None


def _resolve_member_run_infos(db, run_ids: list[str]) -> tuple[ConcludedRunInfo, ...]:
    """Best-effort, single-query lookup of every member run's output/sidecar path
    and content hash.

    Reuses the already-open warm-tier connection rather than re-deriving from the
    catalog, and batches all member runs into one IN-list query rather than one
    query per run -- conclude_campaign() must not scale linearly with campaign
    membership just to build the hook payload. Any lookup failure (missing table,
    missing row, missing/malformed output_metadata) degrades to None fields rather
    than raising -- this feeds an advisory hook payload, not a gate, so it must
    never be able to break conclude_campaign().
    """
    if not run_ids:
        return ()

    rows_by_id: dict[str, tuple] = {}
    try:
        placeholders = ", ".join("?" for _ in run_ids)
        for row in db.execute(
            f"SELECT id, output_paths, sidecar_path, output_metadata FROM runs "
            f"WHERE id IN ({placeholders})",
            run_ids,
        ).fetchall():
            rows_by_id[row[0]] = row[1:]
    except duckdb.Error:
        rows_by_id = {}

    infos = []
    for run_id in run_ids:
        output_path: str | None = None
        sidecar_path: str | None = None
        content_hash: str | None = None
        row = rows_by_id.get(run_id)
        if row:
            paths, sidecar, metadata_json = row
            if paths:
                output_path = paths[0]
            if sidecar:
                sidecar_path = sidecar
            content_hash = _output_metadata_content_hash(metadata_json, output_path)
        infos.append(
            ConcludedRunInfo(
                run_id=run_id,
                output_path=output_path,
                sidecar_path=sidecar_path,
                content_hash=content_hash,
            )
        )
    return tuple(infos)


def _run_campaign_conclude_hooks(
    db,
    campaign_id: str,
    outcome_label: str,
    catalog_dir: Path | None,
    member_ids: list[str] | None = None,
) -> None:
    """Discover and invoke ``bathos.campaign_conclude_hooks`` entry points.

    Must be called only after the campaign is durably marked concluded. Hook
    failures are caught and printed as warnings -- they can never propagate out
    of conclude_campaign(), and can never affect its return value or the
    campaign's concluded state. See conclude_campaign()'s docstring for the
    full contract.

    ``member_ids``, if given, is reused as-is instead of re-querying the catalog
    -- the caller passes this when it already resolved membership earlier in the
    same conclude_campaign() call (e.g. for the Union Gate), so the same warm
    ``campaign_runs``-union-cool-parquet scan doesn't run twice.

    Connection handling: ``db`` (the writable connection conclude_campaign() was
    given) is closed here, after member-info resolution but before any hook is
    invoked. DuckDB refuses a second (even read-only) connection to the same
    catalog file while a writable one is open in the same process -- and a hook
    is expected to open its own connection to resolve/verify things against the
    catalog (this is exactly what affigit-wire's phase1_preflight gate does).
    Closing proactively, rather than leaving that conflict for the first hook to
    discover, is safe here specifically because this is conclude_campaign()'s
    final action: nothing in conclude_campaign() or its callers (bathos's own CLI
    and MCP tool surfaces) touches ``db`` again after this call returns -- both
    callers' own ``finally: db.close()`` on an already-closed connection is a
    documented DuckDB no-op, not an error.
    """
    try:
        hooks = importlib.metadata.entry_points(group="bathos.campaign_conclude_hooks")
    except Exception as e:
        print(f"WARNING: could not discover campaign_conclude_hooks: {e}")
        return

    if not hooks:
        return

    try:
        if member_ids is None:
            member_ids = union_campaign_member_ids(db, campaign_id, catalog_dir)
        members = _resolve_member_run_infos(db, member_ids)
    except Exception as e:
        print(f"WARNING: could not resolve campaign_conclude_hooks member run info: {e}")
        return
    payload = CampaignConcludeEvent(
        campaign_id=campaign_id, outcome_label=outcome_label, members=members
    )

    try:
        db.close()
    except Exception as e:
        print(f"WARNING: could not close catalog connection before campaign_conclude_hooks: {e}")

    for hook_ep in hooks:
        try:
            hook = hook_ep.load()
            hook(payload)
        except Exception as e:
            print(f"WARNING: campaign_conclude_hook '{hook_ep.name}' failed: {e}")


def evaluate_campaign_stepback_outcomes(
    db, campaign_id: str, catalog_dir: Path | None
) -> list[dict[str, Any]]:
    """Downstream outcome of each step-back review the campaign received (FR-12).

    For every review filed on the campaign, scores what the campaign's *later* runs did with
    `evaluate_downstream_outcomes`. Recorded at conclude so the review's advice can be audited
    against what actually happened. Never raises: an unreadable catalog just yields no entries.
    """
    try:
        from bathos.stepback.analysis import evaluate_downstream_outcomes
        from bathos.stepback.catalog import list_reviews
        from bathos.stepback.engine import (
            _as_utc,
            _run_id,
            _run_timestamps,
            member_runs_chronological,
        )

        reviews = [
            r for r in list_reviews(catalog_dir=catalog_dir, db=db) if r.campaign_id == campaign_id
        ]
        if not reviews or catalog_dir is None:
            return []
        members = union_campaign_member_ids(db, campaign_id, catalog_dir)
        runs = member_runs_chronological(db, members, catalog_dir) if members else []
        stamps = _run_timestamps(db, [rid for rid in (_run_id(r) for r in runs) if rid], catalog_dir)
        outcomes: list[dict[str, Any]] = []
        for review in reviews:
            reviewed_at = _as_utc(review.created_at)
            later = [
                r
                for r in runs
                if reviewed_at is not None
                and (rid := _run_id(r)) is not None
                and (ts := stamps.get(rid)) is not None
                and ts > reviewed_at
            ]
            ev = evaluate_downstream_outcomes(review, later)
            outcomes.append(
                {
                    "review_id": ev.review_id,
                    "recommendation": review.recommendation,
                    "subsequent_runs_count": ev.subsequent_runs_count,
                    "excess_spend_avoided": ev.excess_spend_avoided,
                    "predictive_validity": ev.predictive_validity,
                    "trajectory_slope": ev.trajectory_slope,
                    "vacuous_pass_intercepted": ev.vacuous_pass_intercepted,
                }
            )
        return outcomes
    except Exception as exc:
        logging.getLogger(__name__).debug("step-back outcome evaluation skipped for %s: %s", campaign_id, exc)
        return []


def conclude_campaign(
    db,
    campaign_id: str,
    outcome_label: str,
    conclusion: str,
    workspace_root=None,
    force_verdict: bool = False,
    negative_check: str | None = None,
    negative_outcome_pattern=None,
    catalog_dir: Path | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    ack_unresolved_arms: str = "",
    ack_margin_burn: str = "",
    strict_direction: bool | None = None,
    deciding_check: str = "",
    deciding_check_cost: Any = None,
    escalation_packet_id: str = "",
    stop_basis: dict[str, Any] | None = None,
) -> None:
    """Mark campaign as concluded. Thin wrapper: fixes the runlog mode for this
    unit of work (AC-25), then delegates to `_conclude_campaign_impl` for the
    actual behavior. See that function's docstring for details."""
    from bathos.runlog.emit import unit_of_work

    with unit_of_work(catalog_dir):
        _conclude_campaign_impl(
            db,
            campaign_id,
            outcome_label,
            conclusion,
            workspace_root=workspace_root,
            force_verdict=force_verdict,
            negative_check=negative_check,
            negative_outcome_pattern=negative_outcome_pattern,
            catalog_dir=catalog_dir,
            ack_suspect=ack_suspect,
            ack_unverifiable=ack_unverifiable,
            allow_mixed_estimand=allow_mixed_estimand,
            ack_unresolved_arms=ack_unresolved_arms,
            ack_margin_burn=ack_margin_burn,
            strict_direction=strict_direction,
            deciding_check=deciding_check,
            deciding_check_cost=deciding_check_cost,
            escalation_packet_id=escalation_packet_id,
            stop_basis=stop_basis,
        )


def _conclude_campaign_impl(
    db,
    campaign_id: str,
    outcome_label: str,
    conclusion: str,
    workspace_root=None,
    force_verdict: bool = False,
    negative_check: str | None = None,
    negative_outcome_pattern=None,
    catalog_dir: Path | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    ack_unresolved_arms: str = "",
    ack_margin_burn: str = "",
    strict_direction: bool | None = None,
    deciding_check: str = "",
    deciding_check_cost: Any = None,
    escalation_packet_id: str = "",
    stop_basis: dict[str, Any] | None = None,
) -> None:
    """Mark campaign as concluded.

    If campaign has a registered claim file, runs Union Gate to validate discriminability.
    Union Gate behavior depends on campaign mode:
    - exploration: checks run, prints warning if uncovered
    - confirmation/sequential: downgrades verdict to 'confounded' if uncovered (unless force_verdict)
    - claim_path IS NULL: skips Union Gate entirely (opt-in model)

    BP-3: if a claim is registered AND outcome_label matches the negative-outcome vocabulary
    (see bathos.claim.is_negative_outcome), negative_check must be non-blank or this raises.
    Like Union Gate, this is opt-in on claim registration (claim_path IS NULL skips it too) --
    a campaign with no claim-tier adoption is unaffected.

    Args:
        db: DuckDB connection
        campaign_id: Campaign ID (prefix or full UUID)
        outcome_label: Verdict to record
        conclusion: Summary text
        workspace_root: Path to workspace (defaults to resolve_workspace().fs_root)
        force_verdict: If True, bypass Union Gate confounded downgrade (records claim_mode='bypassed')
        negative_check: Falsification backing / hedge for a negative outcome_label (BP-3)
        negative_outcome_pattern: Optional compiled regex override for the negative-outcome vocabulary

    Raises:
        CampaignError: If a claim is registered, outcome_label is a negative claim, and
            negative_check is blank.

    Post-conclude hooks:
        After the campaign is durably marked concluded (DB committed, cool-tier
        JSON re-synced, telemetry emitted), this function discovers and invokes
        every entry point registered under the ``bathos.campaign_conclude_hooks``
        group (via ``importlib.metadata.entry_points``). This lets external
        packages react to a concluded campaign -- e.g. attempting a real
        promotion -- without bathos taking a hard dependency on them.

        Each entry point must resolve to a callable of signature::

            def hook(event: bathos.campaigns.CampaignConcludeEvent) -> None: ...

        ``CampaignConcludeEvent`` carries ``campaign_id``, the final
        ``outcome_label`` (post any Union-Gate/parity-confound/review-coverage/
        obligation-gate downgrade), and ``members``: a tuple of
        ``ConcludedRunInfo(run_id, output_path, sidecar_path, content_hash)`` for
        every run in the campaign's union membership (warm ``campaign_runs`` union
        cool-tier parquet rows, per union_campaign_member_ids()). Any of
        ``output_path``/``sidecar_path``/``content_hash`` may be None when bathos
        cannot resolve it (e.g. the run predates compaction, or has no recorded
        output SHA).

        Ordering/timing guarantees: hooks run once per conclude_campaign() call,
        strictly after the campaign's concluded state is committed -- a hook can
        rely on immediately re-querying bathos and seeing the campaign as
        concluded. Hooks run synchronously, in the order importlib.metadata
        returns them (unspecified across ties), and conclude_campaign() blocks
        until every hook has returned or raised.

        Connection handling: the ``db`` connection passed into conclude_campaign()
        is closed before any hook is invoked (DuckDB does not allow a second
        connection, even read-only, to the same catalog file while a writable one
        is open in-process) -- a hook that needs to query the catalog must open
        its own connection via ``connect_catalog_db``/``duckdb.connect``. This is
        safe because hook dispatch is conclude_campaign()'s final action.

        Non-propagation guarantee: a hook that raises, that fails to load, or
        whose entry-point group itself cannot be resolved, NEVER raises out of
        conclude_campaign() and NEVER changes the campaign's concluded status or
        this function's (None) return value. Each such failure is caught and
        printed as a ``WARNING: campaign_conclude_hook '<name>' failed: ...``
        line, matching this function's existing print()-based warning pattern.
        A downstream consumer's bug must never break bathos's own conclusion
        contract. See ``.praxia/docs/decisions/`` for the design rationale.
    """
    from pathlib import Path

    from bathos.claim import (
        check_decision_scope,
        check_sha,
        factor_coverage_check,
        is_negative_outcome,
        parse_claim,
        resolve_claim_path,
        untested_assumptions,
    )
    from bathos.runlog.emit import emit_or_legacy
    from bathos.workspace import resolve_workspace

    full_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
    # Reused by _run_campaign_conclude_hooks() at the end of this function, if the
    # Union Gate below already resolved membership -- avoids a second identical
    # catalog scan (warm campaign_runs union cool-tier parquet) for the same call.
    precomputed_member_ids: list[str] | None = None
    precomputed_gate_runs: dict[str, Any] | None = None

    from bathos.runlog.emit import current_mode as _current_mode

    # Flag on: events only -- the cool->warm ingest/link is a legacy write (spec "Mode").
    if catalog_dir is not None and not _log_mode(catalog_dir):
        from bathos.catalog import read_runs

        ingest_cool_campaigns(db, catalog_dir)
        link_cool_runs_to_campaigns(
            db, read_runs(catalog_dir), catalog_dir=catalog_dir, campaign_id=full_id
        )

    # Check if campaign has a registered claim
    row = db.execute(
        "SELECT claim_path, claim_sha256, mode FROM campaigns WHERE id=?", [full_id]
    ).fetchone()

    claim_path_rel = None
    registered_sha = None
    campaign_mode = None

    if row:
        claim_path_rel, registered_sha, campaign_mode = row[0], row[1], row[2]
        if not claim_path_rel:
            claim_path_rel = None
        if not registered_sha:
            registered_sha = None

    # Unconditional validity check of all campaign members (AC-P1-10)
    member_ids = union_campaign_member_ids(db, full_id, catalog_dir)
    precomputed_member_ids = member_ids

    # #3097 Epistemic non-building gate & structural metadata validation
    from bathos.epistemic import (
        check_epistemic_blockers_for_campaign,
        validate_epistemic_outcome_payload,
    )

    ep_ws_root = (
        Path(workspace_root).expanduser().resolve()
        if workspace_root is not None
        else resolve_workspace(Path.cwd()).fs_root
    )
    ep_warnings = check_epistemic_blockers_for_campaign(
        campaign_id=full_id,
        campaign_mode=campaign_mode or "exploration",
        outcome_label=outcome_label,
        member_run_ids=member_ids,
        claim_path_rel=claim_path_rel,
        workspace_root=ep_ws_root,
        catalog_dir=catalog_dir,
        db=db,
    )
    for ep_w in ep_warnings:
        print(f"WARNING: Epistemic gate ({full_id[:8]}): {ep_w}")

    validated_epistemic: dict[str, Any] | None = None
    if outcome_label in EPISTEMIC_OUTCOME_LABELS:
        ep_payload: dict[str, Any] = {}
        if outcome_label == "undecidable_with_this_data":
            ep_payload = {
                "deciding_check": deciding_check,
                "deciding_check_cost": deciding_check_cost,
            }
        elif outcome_label == "escalated":
            ep_payload = {"escalation_packet_id": escalation_packet_id}
        elif outcome_label == "stopped_no_decision_change":
            ep_payload = {"stop_basis": stop_basis}
        validated_epistemic = validate_epistemic_outcome_payload(
            outcome_label,
            ep_payload,
            workspace_root=ep_ws_root,
        )
    if member_ids:
        from bathos.errors import (
            HIDDEN_STATE_TO_EXCEPTION,
            EstimandBoundaryMixedError,
            ResultHiddenError,
            ResultSuspectUnacknowledgedError,
            ResultUnverifiableUnacknowledgedError,
        )
        from bathos.index import record_acknowledgment
        from bathos.validity import resolve_validity

        cat_path = Path(catalog_dir) if catalog_dir else None
        validity_map = resolve_validity(
            member_ids, cat_path or Path.cwd(), db=db, workspace_root=workspace_root
        )
        for mid, v in validity_map.items():
            if v.is_hidden:
                exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
                raise exc_cls(
                    f"Cannot conclude campaign {full_id[:8]}: member run {mid} is hidden ({v.state}): {v.reason or ''}",
                    run_id=mid,
                    state=v.state,
                    defect_id=v.defect_id,
                    reason=v.reason,
                    replacement_id=v.replacement_id,
                )
            if v.state == "suspect":
                if not ack_suspect.strip():
                    raise ResultSuspectUnacknowledgedError(
                        f"Cannot conclude campaign {full_id[:8]}: member run {mid} is suspect: {v.reason or ''}. "
                        "Pass --ack-suspect '<reason>' to acknowledge.",
                        run_id=mid,
                        reason=v.reason,
                    )
                record_acknowledgment(
                    catalog_dir,
                    kind="validity.acknowledged",
                    entity_type="campaign",
                    entity_id=full_id,
                    run_ids=[mid],
                    surface="campaign_conclude",
                    reason=ack_suspect.strip(),
                )
            elif v.state == "unverifiable":
                if not ack_unverifiable.strip():
                    raise ResultUnverifiableUnacknowledgedError(
                        f"Cannot conclude campaign {full_id[:8]}: member run {mid} is unverifiable: {v.reason or ''}. "
                        "Pass --ack-unverifiable '<reason>' to acknowledge.",
                        run_id=mid,
                        reason=v.reason,
                    )
                record_acknowledgment(
                    catalog_dir,
                    kind="validity.acknowledged",
                    entity_type="campaign",
                    entity_id=full_id,
                    run_ids=[mid],
                    surface="campaign_conclude",
                    reason=ack_unverifiable.strip(),
                )

        # Estimand Boundary Check (OD-6):
        markers_by_pkg: dict[str, set[str]] = {}
        for mid, v in validity_map.items():
            if v.estimand_marker:
                pkg = v.estimand_marker.split(":")[0]
                markers_by_pkg.setdefault(pkg, set()).add(v.estimand_marker)

        for pkg, markers in markers_by_pkg.items():
            if len(markers) > 1:
                if not allow_mixed_estimand.strip():
                    raise EstimandBoundaryMixedError(
                        f"Campaign {full_id[:8]} member runs span multiple estimand epochs for {pkg}: {sorted(markers)}. "
                        "Pass --allow-mixed-estimand '<reason>' to justify pooling across the boundary.",
                        epochs=sorted(markers),
                    )
                record_acknowledgment(
                    catalog_dir,
                    kind="validity.estimand_override_recorded",
                    entity_type="campaign",
                    entity_id=full_id,
                    run_ids=member_ids,
                    surface="campaign_conclude",
                    reason=allow_mixed_estimand.strip(),
                )

    # ── DIRECTION GATE ON NEGATIVE CONCLUSION (#3353) ──────────────────────
    if is_negative_outcome(outcome_label, negative_outcome_pattern):
        import contextlib

        from bathos.config import load_direction_config
        from bathos.direction import (
            _format_unresolved_warnings,
            is_placeholder_ack,
            scan_unrun_arms_and_stale_campaigns,
        )
        from bathos.errors import DirectionUnresolvedWorkError

        dir_ws_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else resolve_workspace(Path.cwd()).fs_root
        )
        eff_dir_mode = campaign_mode
        if eff_dir_mode is None and catalog_dir is not None:
            cool_c = next((c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None)
            if cool_c is not None:
                eff_dir_mode = cool_c.mode

        scan = scan_unrun_arms_and_stale_campaigns(
            workspace_root,
            catalog_dir,
            campaign_id=full_id,
            db=db,
        )
        unrun_arms = scan["avenue_scoped"]["unrun_arms"]
        stale_siblings = scan["avenue_scoped"]["stale_open_campaigns"]
        if unrun_arms or stale_siblings:
            dir_warnings = _format_unresolved_warnings(unrun_arms, stale_siblings)
            for dw in dir_warnings:
                print(f"WARNING: Direction check ({full_id[:8]}): {dw}")
            event(
                "direction.negative_gate_triggered",
                campaign_id=full_id,
                outcome_label=outcome_label,
                unrun_count=len(unrun_arms),
                stale_count=len(stale_siblings),
            )
            d_cfg = load_direction_config(dir_ws_root)
            is_strict_dir = (
                (eff_dir_mode in ("confirmation", "sequential") or d_cfg.strict_negative_conclude)
                if strict_direction is None
                else strict_direction
            )
            ack_clean = (ack_unresolved_arms or "").strip()
            if ack_clean:
                if is_placeholder_ack(ack_clean):
                    raise DirectionUnresolvedWorkError(
                        f"Placeholder --ack-unresolved-arms rationale {ack_clean!r} rejected while concluding "
                        f"campaign {full_id[:8]} negative ({outcome_label!r}): {'; '.join(dir_warnings)}",
                        unrun_arms=unrun_arms,
                        stale_open_campaigns=stale_siblings,
                        avenue_id=scan.get("avenue_id", ""),
                    )
                event(
                    "direction.unresolved_acknowledged",
                    campaign_id=full_id,
                    rationale=ack_clean,
                    unrun_count=len(unrun_arms),
                    stale_count=len(stale_siblings),
                )
                with contextlib.suppress(Exception):
                    from bathos.index import record_acknowledgment as _rec_dir_ack

                    _rec_dir_ack(
                        catalog_dir,
                        kind="direction.unresolved_acknowledged",
                        entity_type="campaign",
                        entity_id=full_id,
                        run_ids=member_ids,
                        surface="campaign_conclude",
                        reason=ack_clean,
                    )
            elif force_verdict:
                event(
                    "direction.unresolved_acknowledged",
                    campaign_id=full_id,
                    rationale="force_verdict=True",
                    unrun_count=len(unrun_arms),
                    stale_count=len(stale_siblings),
                )
                print(
                    f"WARNING: Direction unresolved work bypassed via force_verdict on campaign {full_id[:8]}"
                )
            elif is_strict_dir:
                raise DirectionUnresolvedWorkError(
                    f"Cannot conclude campaign {full_id[:8]} as negative ({outcome_label!r}) while unresolved "
                    f"work remains: {'; '.join(dir_warnings)}. Run or archive them, or pass --ack-unresolved-arms '<rationale>'.",
                    unrun_arms=unrun_arms,
                    stale_open_campaigns=stale_siblings,
                    avenue_id=scan.get("avenue_id", ""),
                )

    # AC-08: Union Gate short-circuits if claim_path IS NULL (opt-in adoption ladder)
    if claim_path_rel and registered_sha and outcome_label not in EPISTEMIC_OUTCOME_LABELS:
        # Resolve workspace root if not provided
        if workspace_root is None:
            workspace_root = resolve_workspace(Path.cwd()).fs_root

        abs_path = resolve_claim_path(claim_path_rel, workspace_root)

        # AC-08: File-not-found is always an error, never a silent bypass
        if not abs_path.exists():
            raise RuntimeError(
                f"claim.bth.toml not found at {abs_path} — file may have been moved or deleted. "
                "Set BTH_WORKSPACE_ROOT or pass workspace_root to locate it."
            )

        # AC-11: SHA integrity check at conclude
        check_sha(claim_path_rel, registered_sha, workspace_root)

        # Parse the claim
        claim = parse_claim(abs_path)

        # One scan of the cool tier serves the membership union and the breakdown gate below.
        from bathos.catalog import read_runs as _read_cool_runs

        if catalog_dir is None or _log_mode(catalog_dir):
            cool_runs = None
        else:
            cool_runs = _read_cool_runs(catalog_dir)
        members = union_campaign_member_ids(db, full_id, catalog_dir, cool_runs=cool_runs)
        if not members:
            raise CampaignError(
                f"Cannot conclude campaign {full_id[:8]}: empty membership with a registered claim"
            )
        precomputed_member_ids = members

        # Spec 261026 D3 breakdown gate: every claim-bound member's run-time sidecar must cover the
        # worst-case aggregates its verdict reads. Confirmation/sequential campaigns RAISE (a
        # deliberate departure from the downgrade-to-confounded style of the gates below, per the
        # user's decision) and `force_verdict` does not bypass; exploration only warns. Placed
        # before any outcome mutation and outside any `try`.
        from bathos.breakdown_gate import (
            check_near_bound,
            check_runs,
            fetch_member_runs,
            format_findings,
            refuse_on_findings,
        )

        gate_log_mode = _log_mode(catalog_dir)
        # log_mode: empty cool pool skips fetch_member_runs' global read_runs() fallback.
        gate_cool_runs = [] if gate_log_mode else cool_runs
        gate_runs = fetch_member_runs(
            db, members, catalog_dir, cool_runs=gate_cool_runs, log_mode=gate_log_mode
        )
        precomputed_gate_runs = gate_runs
        gate_findings = check_runs(gate_runs, workspace_root, db=db, log_mode=gate_log_mode)
        # D6: a near-bound member needs a discharged fork record that says it is cited
        gate_findings += check_near_bound(gate_runs, workspace_root, db=db, log_mode=gate_log_mode)
        if gate_findings:
            gate_where = f"Cannot conclude claim-bound campaign {full_id[:8]}"
            if campaign_mode == "exploration":
                print(f"WARNING: {format_findings(gate_findings, gate_where)}")
            else:
                refuse_on_findings(gate_findings, gate_where)

        # BP-3: negative-claim backing check (opt-in via claim registration, same as Union Gate)
        if (
            is_negative_outcome(outcome_label, negative_outcome_pattern)
            and not (negative_check or "").strip()
        ):
            raise CampaignError(
                f"outcome '{outcome_label}' is a negative claim — provide --negative-check with "
                "the falsification backing or hedge for this conclusion, or use a less definitive "
                "outcome label"
            )

        def _record_claim_bypass() -> None:
            def _claim_bypassed_legacy_write() -> None:
                db.execute("UPDATE campaigns SET claim_mode='bypassed' WHERE id=?", [full_id])

            emit_or_legacy(
                kind="campaign.claim_bypassed",
                entity=[full_id],
                data={"claim_mode": "bypassed"},
                legacy_write=_claim_bypassed_legacy_write,
                cwd=workspace_root,
            )

        # #2202: Claim assumption-status gate — refuse unless every status-annotated assumption
        # has status == 'tested' or an explicit waiver / --force-verdict override.
        untested = untested_assumptions(claim, workspace_root=workspace_root)
        if untested:
            details = []
            for a in untested:
                aid = a.get("id", "?")
                astatus = a.get("status", "")
                halt_if = a.get("halt_if", "")
                part = f"{aid} (status={astatus!r})"
                if halt_if:
                    part += f" [halt_if: {halt_if}]"
                details.append(part)
            msg = (
                f"Cannot conclude campaign {full_id[:8]}: governing claim has untested/non-tested "
                f"assumption(s): {'; '.join(details)}. Mark status = 'tested', add a waiver reason "
                "on the assumption. The command line has no bypass; only Python "
                "conclude_campaign(..., force_verdict=True) records an override."
            )
            if campaign_mode == "exploration":
                print(f"WARNING: {msg}")
            elif force_verdict:
                print(f"WARNING: Assumption gate bypassed — {'; '.join(details)}")
                _record_claim_bypass()
            else:
                raise CampaignError(msg)

        # #2199: Structured decision_scope vs tested scope gate.
        if claim.decision_scope:
            scope_res = check_decision_scope(db, full_id, claim)
            if scope_res["verdict"] != "covered":
                scope_parts = [
                    f"{u['axis']} missing {u['missing_levels']} (tested: {u['tested_levels']})"
                    for u in scope_res["uncovered"]
                ]
                for hc in scope_res.get("hash_conflicts", []):
                    scope_parts.append(
                        f"position/aperture label {hc['label']!r} maps to multiple hashes {hc['hashes']}"
                    )
                msg = (
                    f"Cannot conclude campaign {full_id[:8]}: claim decision_scope is not a subset "
                    f"of tested scope ({'; '.join(scope_parts)}). Run the missing levels. The "
                    "command line has no bypass; only Python "
                    "conclude_campaign(..., force_verdict=True) records an override."
                )
                if campaign_mode == "exploration":
                    print(f"WARNING: {msg}")
                elif force_verdict:
                    print(f"WARNING: Decision scope gate bypassed — {'; '.join(scope_parts)}")
                    _record_claim_bypass()
                else:
                    raise CampaignError(msg)

        # #2200: Declared-vs-analyzed factor coverage & n_units_informative check.
        fc_res = factor_coverage_check(
            db, full_id, claim, workspace_root=workspace_root, catalog_dir=catalog_dir
        )
        for fc_warn in fc_res["warnings"]:
            print(f"WARNING: Factor coverage: {fc_warn}")
        if fc_res["errors"]:
            msg = (
                f"Cannot conclude campaign {full_id[:8]}: factor/arm coverage check failed: "
                f"{'; '.join(fc_res['errors'])}"
            )
            if campaign_mode == "exploration":
                print(f"WARNING: {msg}")
            elif force_verdict:
                print(f"WARNING: Factor coverage gate bypassed — {'; '.join(fc_res['errors'])}")
                _record_claim_bypass()
            else:
                raise CampaignError(msg)

        # F2 PARITY CONFOUND CHECK (before Union Gate)
        # Check for uncontrolled reference_parity confounds and downgrade if needed
        from bathos.claim import parity_confound_check

        parity_result = parity_confound_check(
            abs_path, db, campaign_id=full_id, catalog_dir=catalog_dir
        )
        parity_confounds = parity_result.get("confounds", [])

        for confound in parity_confounds:
            if confound.get("partial_coverage"):
                notes = [
                    m
                    for m in (confound.get("regime_mismatches") or [])
                    if str(m).startswith("partial_coverage:")
                ]
                if notes:
                    print(f"WARNING: Parity confound '{confound['label']}': {'; '.join(notes)}")

        for confound in parity_confounds:
            for line in confound.get("disclosures") or []:
                print(f"Parity confound '{confound['label']}': {line}")

        # Downgrade verdict to 'confounded' if any parity confound is uncontrolled
        # (except for exploration mode, which only warns)
        parity_uncontrolled = [c for c in parity_confounds if c["status"] == "uncontrolled"]
        # CR-8: an independence refusal is always shown, in every campaign mode (including none);
        # the per-mode downgrade policy below is unchanged.
        from bathos.parity.cleanroom_claim import is_cleanroom_text

        for confound in parity_uncontrolled:
            for refusal in confound.get("port_provenance_errors") or []:
                if is_cleanroom_text(str(refusal)):
                    print(str(refusal))
        if parity_uncontrolled:
            if campaign_mode in ("confirmation", "sequential"):
                # Hard downgrade for confirmation/sequential
                for confound in parity_uncontrolled:
                    regime_status = confound.get("regime_status", "not_declared")
                    mismatches = confound.get("regime_mismatches") or []
                    detail = ""
                    if regime_status == "scope-differs" and mismatches:
                        detail = f" (regime_status={regime_status}: {'; '.join(mismatches)})"
                    elif regime_status and regime_status != "not_declared":
                        detail = f" (regime_status={regime_status})"
                    flag_reasons = confound.get("flag_reasons") or []
                    if flag_reasons and regime_status != "scope-differs":
                        detail = f" ({'; '.join(str(r) for r in flag_reasons)})"
                    print(f"Parity confound check: '{confound['label']}' is uncontrolled{detail}")
                print("Parity confound check: verdict downgraded to 'confounded'")
                outcome_label = "confounded"
            elif campaign_mode == "exploration":
                # Advisory warning for exploration
                for confound in parity_uncontrolled:
                    regime_status = confound.get("regime_status", "not_declared")
                    mismatches = confound.get("regime_mismatches") or []
                    detail = ""
                    if regime_status == "scope-differs" and mismatches:
                        detail = f" (regime_status={regime_status}: {'; '.join(mismatches)})"
                    flag_reasons = confound.get("flag_reasons") or []
                    if flag_reasons and not detail:
                        detail = f" ({'; '.join(str(r) for r in flag_reasons)})"
                    print(
                        f"WARNING: Parity confound '{confound['label']}' is uncontrolled{detail} "
                        "(exploration mode, no downgrade)"
                    )
            else:
                # Existing parity policy (#4081): when campaign_mode is None (or not one of the
                # gated/exploration modes), CR-8 independence refusals are still printed above,
                # and outcome_label is not downgraded.
                pass

        # REVIEW COVERAGE GATE (build-order step 3, spec §4)
        # Every hypothesis and confound must be covered by >=1 [review] entry naming it.
        # Same downgrade posture as the parity/synthetic-recovery checks above:
        # confirmation/sequential downgrade, exploration warns only.
        from bathos.claim import review_coverage_check

        # §7 scopes this gate to confirmation/sequential only. Running it on exploration
        # campaigns would add a warning line to a mode the spec never asked it to touch.
        review_result = (
            review_coverage_check(db, full_id, claim, workspace_root=workspace_root)
            if campaign_mode in ("confirmation", "sequential")
            else None
        )
        if review_result is not None and review_result["verdict"] != "covered":
            detail = (
                "claim declares no hypotheses or confounds to cover"
                if review_result["verdict"] == "empty_slate"
                else "uncovered: " + ", ".join(review_result["uncovered"])
            )
            # ENFORCEMENT IS OPT-IN, and deliberately so. §7 sequences this gate behind step 2
            # having produced real [review] entries: "the coverage gate should be calibrated
            # against observed data". Enforcing on day one would downgrade EVERY existing
            # confirmatory campaign to 'confounded', since no sidecar authored before step 2
            # can carry a [review] block — which is a retroactive verdict change, not a gate.
            # Set BTH_REVIEW_COVERAGE_ENFORCE=1 once real entries exist. Until then the gate
            # runs, reports, and changes no verdict.
            from bathos.config import resolve_flag

            enforcing = resolve_flag(
                "BTH_REVIEW_COVERAGE_ENFORCE",
                "claim",
                "review_coverage_enforce",
                workspace_root,
            )
            if enforcing:
                print(f"Review coverage gate: {detail}")
                print("Review coverage gate: verdict downgraded to 'confounded'")
                outcome_label = "confounded"
            else:
                print(
                    f"WARNING: Review coverage gate: {detail} "
                    "(advisory until [claim] review_coverage_enforce = true, or "
                    "BTH_REVIEW_COVERAGE_ENFORCE=1)"
                )
        # Reported unconditionally: a sidecar that could not be read is NOT evidence that
        # review is absent, and the reader must be able to tell those apart.
        if review_result is not None and review_result["sidecars_unreadable"]:
            print(
                f"WARNING: Review coverage gate: {review_result['sidecars_unreadable']} member "
                f"sidecar(s) could not be read; coverage was computed from "
                f"{review_result['sidecars_read']} readable sidecar(s)"
            )

        # BP-2 SYNTHETIC_RECOVERY CONFOUND CHECK (before Union Gate)
        # Check for uncontrolled synthetic_recovery confounds (stale/red/unknown gate) and downgrade if needed
        from bathos.gate import synthetic_recovery_confound_check

        synth_result = synthetic_recovery_confound_check(claim, workspace_root)
        synth_confounds = synth_result.get("confounds", [])

        # Downgrade verdict to 'confounded' if any synthetic_recovery confound is uncontrolled
        # (except for exploration mode, which only warns) -- same pattern as parity confounds above
        synth_uncontrolled = [c for c in synth_confounds if c["status"] == "uncontrolled"]
        if synth_uncontrolled:
            if campaign_mode in ("confirmation", "sequential"):
                # Hard downgrade for confirmation/sequential
                for confound in synth_uncontrolled:
                    print(
                        f"Synthetic-recovery confound check: '{confound['label']}' is uncontrolled "
                        f"(gate '{confound['gate_name']}' is {confound['gate_state']})"
                    )
                print("Synthetic-recovery confound check: verdict downgraded to 'confounded'")
                outcome_label = "confounded"
            elif campaign_mode == "exploration":
                # Advisory warning for exploration
                for confound in synth_uncontrolled:
                    print(
                        f"WARNING: Synthetic-recovery confound '{confound['label']}' is uncontrolled "
                        f"(gate '{confound['gate_name']}' is {confound['gate_state']}) "
                        "(exploration mode, no downgrade)"
                    )

        # Scope premise sensitivity gate (#3711): check ALL non-hidden campaign members
        # (including members not mapped to a specific claim_discriminates clause).
        from bathos.premises import check_campaign_premise_sensitivity

        prem_res = check_campaign_premise_sensitivity(
            db, full_id, catalog_dir=catalog_dir, workspace_root=workspace_root
        )
        if not prem_res.ok:
            prem_details = "; ".join(
                f"run {f.run_id[:8]} premise {f.premise_id}: {f.reason}"
                for f in prem_res.failures[:5]
            )
            if campaign_mode in ("confirmation", "sequential"):
                if force_verdict:
                    print(f"Scope premise sensitivity gate bypassed — {prem_details}")
                    _record_claim_bypass()
                else:
                    print(
                        "Scope premise sensitivity gate: verdict downgraded to 'confounded' — "
                        f"{prem_details}"
                    )
                    outcome_label = "confounded"
            elif campaign_mode == "exploration":
                print(
                    f"WARNING: Scope premise sensitivity check unresolved — {prem_details} "
                    "(exploration mode, no downgrade)"
                )

        from bathos.coverage_gate import check_campaign_measure_and_estimand_gates

        me_audit = check_campaign_measure_and_estimand_gates(
            db,
            full_id,
            claim=claim,
            catalog_dir=catalog_dir,
            workspace_root=workspace_root,
        )
        if not me_audit.ok:
            me_details = "; ".join(me_audit.errors[:5])
            if campaign_mode in ("confirmation", "sequential"):
                if force_verdict:
                    print(f"Measure/calibration/estimand gate bypassed — {me_details}")
                    _record_claim_bypass()
                else:
                    print(
                        "Measure/calibration/estimand gate: verdict downgraded to 'confounded' — "
                        f"{me_details}"
                    )
                    outcome_label = "confounded"
            elif campaign_mode == "exploration":
                print(
                    f"WARNING: Measure/calibration/estimand check unresolved — {me_details} "
                    "(exploration mode, no downgrade)"
                )

        # Run Union Gate (which may also downgrade if clauses are uncovered)
        from bathos.claim import (
            describe_contradiction,
            format_clause_list,
            run_union_gate_detailed,
        )

        ug_res = run_union_gate_detailed(
            db, full_id, claim, workspace_root=workspace_root, catalog_dir=catalog_dir
        )
        uncovered = ug_res.uncovered_clauses
        uncovered_display = format_clause_list(claim, uncovered)

        if ug_res.contradicted_clauses:
            print(
                f"Union Gate: contradicted clause(s): {format_clause_list(claim, ug_res.contradicted_clauses)}"
            )
        for item in ug_res.contradicting_runs:
            (clause_ref,) = format_clause_list(claim, [item["clause_id"]])
            print(f"Union Gate: {describe_contradiction(item, clause_ref)}")
        for excluded_run in ug_res.not_counted_runs:
            print(
                f"Union Gate: run {excluded_run['run_id'][:8]} is not counted: "
                f"{excluded_run['reason']}"
            )
        if ug_res.laundering_tripwires:
            print(
                f"Union Gate: laundering tripwire flagged {len(ug_res.laundering_tripwires)} run(s)"
            )

        # AC-08: Gate behavior by campaign mode
        if uncovered:
            if campaign_mode in ("confirmation", "sequential"):
                if force_verdict:
                    # AC-09: Bypass with audit trail
                    print(f"Union Gate bypassed — unmapped clauses: {uncovered_display}")
                    outcome_label = outcome_label  # Keep researcher's label
                    _record_claim_bypass()
                else:
                    # AC-08: Soft-block downgrade to confounded
                    print(
                        "Union Gate: verdict downgraded to 'confounded' — "
                        f"unmapped clauses: {uncovered_display}"
                    )
                    outcome_label = "confounded"
            elif campaign_mode == "exploration":
                # AC-08: Warning-only for exploration
                print(
                    f"WARNING: Union Gate — unmapped clauses: {uncovered_display} "
                    "(exploration mode, no downgrade)"
                )

        # OBLIGATION TRIGGER 4 (§5.4): a [review] entry that vouched for a hypothesis the
        # run's own outcome disfavours. The highest-value trigger and the safest to enable --
        # it can only fire where a [review] entry already exists, so it cannot reach anything
        # authored before build-order step 2. Opt-in via BTH_OBLIGATION_CITATION_CONTRADICTED.
        #
        # Evaluated here rather than at run end because only conclude holds both the catalog
        # and the claim, which is where the discriminability map lives (decision D1).
        from bathos.obligations import maybe_open, trigger_enabled

        if trigger_enabled("citation_contradicted", workspace_root):
            try:
                from bathos.claim import contradicted_citations

                cc = contradicted_citations(db, full_id, claim, workspace_root=workspace_root)
                # One obligation per run, not per citation: open_obligation is idempotent on
                # (entity, trigger), so several contradicted refs on one run collapse into a
                # single obligation whose detail names them all.
                by_run: dict[str, list[str]] = {}
                for rec in cc["contradicted"]:
                    by_run.setdefault(rec["run_id"], []).append(f"{rec['ref']}→{rec['bears_on']}")
                for rid, refs in by_run.items():
                    maybe_open(
                        workspace_root,
                        "run",
                        rid,
                        "citation_contradicted",
                        detail="contradicted: " + ", ".join(refs),
                    )
                if cc["contradicted"]:
                    print(
                        f"Citation contradiction: {len(cc['contradicted'])} 'supports' "
                        f"citation(s) contradicted across {len(by_run)} run(s)"
                    )
                # §8b: a trigger that COULD NOT fire must not read as a clean bill of health.
                if cc["indeterminate"]:
                    print(
                        f"WARNING: Citation contradiction: {len(cc['indeterminate'])} of "
                        f"{cc['supports_seen']} 'supports' citation(s) were indeterminate — no "
                        "discriminability row covers the observed label, so nothing can be "
                        "concluded either way"
                    )
            except Exception as e:  # never let a trigger break conclude
                print(f"WARNING: citation contradiction check failed: {e}")

        # AC-12: emit claim-coverage JSON sidecar after union gate
        verdict_str = "covered" if not uncovered else "confounded"
        bypass_reason = "force_verdict flag" if force_verdict else None
        emit_claim_coverage_report(
            db,
            catalog_dir if catalog_dir is not None else Path.home() / ".bth" / "catalog",
            full_id,
            verdict_str,
            uncovered,
            claim,
            bypass_reason=bypass_reason,
            contradicted_clauses=ug_res.contradicted_clauses,
            clause_verdicts=ug_res.clause_verdicts,
            exploratory_excluded_runs=ug_res.exploratory_excluded_runs,
            laundering_tripwires=ug_res.laundering_tripwires,
            not_counted_runs=ug_res.not_counted_runs,
            contradicting_runs=ug_res.contradicting_runs,
        )
    else:
        from bathos.premises import check_campaign_premise_sensitivity

        prem_res = check_campaign_premise_sensitivity(
            db, full_id, catalog_dir=catalog_dir, workspace_root=workspace_root
        )
        if not prem_res.ok:
            prem_details = "; ".join(
                f"run {f.run_id[:8]} premise {f.premise_id}: {f.reason}"
                for f in prem_res.failures[:5]
            )
            if campaign_mode in ("confirmation", "sequential"):
                if force_verdict:
                    print(f"Scope premise sensitivity gate bypassed — {prem_details}")

                    def _no_claim_bypass_legacy_write() -> None:
                        db.execute(
                            "UPDATE campaigns SET claim_mode='bypassed' WHERE id=?", [full_id]
                        )

                    emit_or_legacy(
                        kind="campaign.claim_bypassed",
                        entity=[full_id],
                        data={"claim_mode": "bypassed"},
                        legacy_write=_no_claim_bypass_legacy_write,
                        cwd=workspace_root,
                    )
                else:
                    print(
                        "Scope premise sensitivity gate: verdict downgraded to 'confounded' — "
                        f"{prem_details}"
                    )
                    outcome_label = "confounded"
            elif campaign_mode == "exploration":
                print(
                    f"WARNING: Scope premise sensitivity check unresolved — {prem_details} "
                    "(exploration mode, no downgrade)"
                )

        from bathos.coverage_gate import check_campaign_measure_and_estimand_gates

        me_audit = check_campaign_measure_and_estimand_gates(
            db,
            full_id,
            claim=None,
            catalog_dir=catalog_dir,
            workspace_root=workspace_root,
        )
        if not me_audit.ok:
            me_details = "; ".join(me_audit.errors[:5])
            if campaign_mode in ("confirmation", "sequential"):
                if force_verdict:
                    print(f"Measure/calibration/estimand gate bypassed — {me_details}")

                    def _no_claim_me_bypass_legacy_write() -> None:
                        db.execute(
                            "UPDATE campaigns SET claim_mode='bypassed' WHERE id=?", [full_id]
                        )

                    emit_or_legacy(
                        kind="campaign.claim_bypassed",
                        entity=[full_id],
                        data={"claim_mode": "bypassed"},
                        legacy_write=_no_claim_me_bypass_legacy_write,
                        cwd=workspace_root,
                    )
                else:
                    print(
                        "Measure/calibration/estimand gate: verdict downgraded to 'confounded' — "
                        f"{me_details}"
                    )
                    outcome_label = "confounded"
            elif campaign_mode == "exploration":
                print(
                    f"WARNING: Measure/calibration/estimand check unresolved — {me_details} "
                    "(exploration mode, no downgrade)"
                )

    # ── MARGIN-BURN RATCHET GATE (#4023) ─────────────────────────────────
    exempt_margin_burn_run_ids: set[str] = set()
    try:
        from bathos.breakdown_gate import fetch_member_runs
        from bathos.direction import is_placeholder_waiver
        from bathos.errors import MarginBurnUnattestedError
        from bathos.index import record_acknowledgment
        from bathos.obligations import discharge
        from bathos.ratchet import evaluate_campaign_ratchets

        rb_ws_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else resolve_workspace(Path.cwd()).fs_root
        )
        rb_member_ids = (
            precomputed_member_ids
            if precomputed_member_ids is not None
            else union_campaign_member_ids(db, full_id, catalog_dir)
        )
        rb_log_mode = _log_mode(catalog_dir)
        rb_fetched = (
            precomputed_gate_runs
            if precomputed_gate_runs is not None
            else (
                fetch_member_runs(
                    db,
                    rb_member_ids,
                    catalog_dir,
                    cool_runs=[] if rb_log_mode else None,
                    log_mode=rb_log_mode,
                )
                if rb_member_ids
                else {}
            )
        )
        rb_runs = [r for r in rb_fetched.values() if r is not None]
        ratchet_summary = evaluate_campaign_ratchets(
            rb_runs,
            catalog_dir=catalog_dir,
            workspace_root=rb_ws_root,
            db=db,
            log_mode=rb_log_mode,
        )
        for pr in ratchet_summary.get("pareto_runs", []):
            if pr.get("justified"):
                exempt_margin_burn_run_ids.add(str(pr["run_id"]))
                discharge(
                    rb_ws_root,
                    f"run_{pr['run_id']}_margin_burn",
                    "campaign_conclude:ratchet_justification",
                )

        unattested_burn = ratchet_summary.get("unattested_burn_runs", [])
        if ratchet_summary.get("active") and unattested_burn:
            eff_rb_mode = campaign_mode
            if eff_rb_mode is None and catalog_dir is not None:
                cool_c = next(
                    (c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None
                )
                if cool_c is not None:
                    eff_rb_mode = cool_c.mode
            unattested_ids = [str(r["run_id"]) for r in unattested_burn]
            ids_str = ", ".join(rid[:8] for rid in unattested_ids[:5])
            details = "; ".join(
                f"{r['run_id'][:8]} ({r['status']}: {r['reason']})" for r in unattested_burn[:5]
            )
            is_exempt = outcome_label in EPISTEMIC_OUTCOME_LABELS or is_negative_outcome(
                outcome_label, negative_outcome_pattern
            )
            if is_exempt:
                print(
                    f"WARNING: Margin-burn ratchet unattested on {ids_str} ({details}); "
                    f"preserving non-downgraded outcome {outcome_label!r}"
                )
            elif eff_rb_mode in ("confirmation", "sequential"):
                ack_mb_clean = (ack_margin_burn or "").strip()
                if ack_mb_clean and is_placeholder_waiver(ack_mb_clean):
                    raise MarginBurnUnattestedError(
                        f"Placeholder --ack-margin-burn rationale {ack_mb_clean!r} rejected for "
                        f"campaign {full_id[:8]}: {details}"
                    )
                if ack_mb_clean or force_verdict:
                    ack_reason = ack_mb_clean or "force_verdict=True"
                    record_acknowledgment(
                        catalog_dir,
                        kind="validity.acknowledged",
                        entity_type="campaign",
                        entity_id=full_id,
                        run_ids=unattested_ids,
                        surface="campaign_conclude",
                        reason=ack_reason,
                    )
                    event(
                        "ratchet.burn_acknowledged",
                        campaign_id=full_id,
                        run_ids=unattested_ids,
                        reason=ack_reason,
                        force_verdict=bool(force_verdict),
                    )
                    if claim_path_rel and force_verdict and not ack_mb_clean:

                        def _rb_bypass_legacy_write() -> None:
                            db.execute(
                                "UPDATE campaigns SET claim_mode='bypassed' WHERE id=?",
                                [full_id],
                            )

                        emit_or_legacy(
                            kind="campaign.claim_bypassed",
                            entity=[full_id],
                            data={"claim_mode": "bypassed"},
                            legacy_write=_rb_bypass_legacy_write,
                            cwd=rb_ws_root,
                        )
                    for rid in unattested_ids:
                        exempt_margin_burn_run_ids.add(rid)
                        discharge(
                            rb_ws_root,
                            f"run_{rid}_margin_burn",
                            "campaign_conclude:ack_margin_burn",
                        )
                    print(f"Margin-burn ratchet acknowledged ({ack_reason}) for run(s) {ids_str}")
                else:
                    print(
                        f"Margin-burn ratchet gate (margin_burn_unattested): verdict downgraded to "
                        f"'confounded' — unattested run(s) {ids_str}: {details}"
                    )
                    outcome_label = "confounded"
            elif eff_rb_mode == "exploration":
                print(
                    f"WARNING: Margin-burn ratchet unresolved for run(s) {ids_str} — {details} "
                    "(exploration mode, no downgrade)"
                )
    except MarginBurnUnattestedError:
        raise
    except Exception as e:
        print(f"WARNING: could not evaluate margin-burn ratchet gate: {e}")

    # ── OBLIGATION GATE (D1: conclude is the only binding site) ──────────────────────────
    # Runs outside a campaign never reach here, which is the accepted cost §5 names: an
    # exploratory campaign that is never concluded never pays, and Signal 11 is what makes
    # that visible rather than silent.
    from bathos.obligations import (
        ENFORCE_FLAG,
        enforcement_enabled,
        list_obligations_for_scope,
        maybe_open,
    )

    # The gate must never be able to break a conclude: a campaign whose verdict is already
    # decided cannot be lost to a ledger read. Resolution is inside the guard because it is
    # the only step here that touches config and git.
    try:
        if workspace_root is None:
            workspace_root = resolve_workspace(Path.cwd()).fs_root
        member_ids = [
            r[0]
            for r in db.execute(
                "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [full_id]
            ).fetchall()
        ]
        open_obs = [
            ob
            for ob in list_obligations_for_scope(workspace_root, {full_id, *member_ids})
            if not (ob.trigger == "margin_burn" and ob.entity_id in exempt_margin_burn_run_ids)
        ]
    except Exception as e:
        print(f"WARNING: could not read the obligation ledger: {e}")
        open_obs = []

    if open_obs:
        for ob in open_obs:
            print(
                f"Open obligation: {ob.obligation_id} ({ob.trigger}, "
                f"{ob.age_days():.1f}d) — {ob.detail or 'no detail'}"
            )
        # Same split as the Review Coverage Gate: the check always runs and always reports;
        # only the verdict change is opt-in. Enforcing by default would let an obligation
        # opened by a newly-enabled trigger retroactively downgrade an unrelated campaign.
        if enforcement_enabled(workspace_root):
            if campaign_mode in ("confirmation", "sequential"):
                print(
                    f"Obligation gate: {len(open_obs)} open obligation(s) — "
                    "verdict downgraded to 'confounded'"
                )
                outcome_label = "confounded"
            elif campaign_mode == "exploration":
                print(
                    f"WARNING: Obligation gate: {len(open_obs)} open obligation(s) "
                    "(exploration mode, no downgrade)"
                )
        else:
            print(
                f"WARNING: Obligation gate: {len(open_obs)} open obligation(s) unexplained "
                f"(advisory until {ENFORCE_FLAG}=1)"
            )

    # ── STEPBACK REVIEW & ESCALATION GATE (Decision D1) ─────────────────
    # If an unaddressed Level 2 Hold or Level 3 Escalation is active:
    # Confirmation & sequential campaigns automatically downgrade conclusion verdict to 'confounded'
    # unless force_verdict is specified (which logs stepback_status = "bypassed").
    # Exploration campaigns emit a prominent warning banner without downgrade.
    from bathos.stepback.catalog import get_escalation_state
    from bathos.stepback.escalation import check_conclude_posture

    esc_state = get_escalation_state(full_id, catalog_dir=catalog_dir, db=db)
    stepback_bypassed = False
    stepback_downgraded = False
    if esc_state.current_level >= 2:
        level_name = (
            "Hold (Level 2)" if esc_state.current_level == 2 else "Human Chair Escalation (Level 3)"
        )
        eff_mode = campaign_mode
        if eff_mode is None and catalog_dir is not None:
            cool_c = next((c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None)
            if cool_c is not None:
                eff_mode = cool_c.mode
        if eff_mode in CAMPAIGN_MODES:
            should_downgrade, downgraded_verdict, posture = check_conclude_posture(
                {"mode": eff_mode}, esc_state, force_verdict=force_verdict
            )
            if posture == "bypassed":
                print(
                    f"WARNING: Step-back review {level_name} is active on campaign {full_id[:8]}! "
                    "Bypassed via --force-verdict."
                )
                stepback_bypassed = True
            elif should_downgrade and downgraded_verdict:
                print(f"Step-back review gate: Campaign {full_id[:8]} has an active {level_name}")
                print(f"Step-back review gate: verdict downgraded to '{downgraded_verdict}'")
                outcome_label = downgraded_verdict
                stepback_downgraded = True
            elif posture == "warning_unaddressed":
                print(
                    f"WARNING: Campaign {full_id[:8]} has an active step-back {level_name} at conclusion "
                    "(exploration mode, no downgrade)"
                )
    stepback_outcomes = evaluate_campaign_stepback_outcomes(db, full_id, catalog_dir)

    # OBLIGATION TRIGGER 2 (§5.2): the campaign concluded 'confounded' — whether the
    # researcher labelled it so directly, or one of the gates above downgraded it. Opened
    # AFTER the gate so a campaign cannot downgrade itself on an obligation this same
    # conclude created.
    if outcome_label == "confounded" and workspace_root is not None:
        try:
            maybe_open(
                workspace_root,
                "campaign",
                full_id,
                "campaign_confounded",
                detail=f"concluded confounded: {conclusion[:200]}" if conclusion else "",
            )
        except Exception as e:
            print(f"WARNING: could not open a campaign_confounded obligation: {e}")

    # Final update
    concluded_at = datetime.now(UTC).isoformat()
    exists = db.execute("SELECT 1 FROM campaigns WHERE id = ?", [full_id]).fetchone()
    if not exists and catalog_dir is not None:
        cool = next((c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None)
        if cool is not None:

            def _recovery_insert_legacy_write(_cool: Campaign = cool) -> None:
                db.execute(
                    """
                    INSERT INTO campaigns (
                        id, project_slug, name, mode, question, hypothesis, status,
                        started_at, concluded_at, conclusion, outcome_label,
                        parent_campaign_id, stopping_threshold, negative_check,
                        claim_path, claim_sha256, claim_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        _cool.id,
                        _cool.project_slug,
                        _cool.name,
                        _cool.mode,
                        _cool.question,
                        _cool.hypothesis,
                        _cool.status,
                        _cool.started_at,
                        _cool.concluded_at,
                        _cool.conclusion,
                        _cool.outcome_label,
                        _cool.parent_campaign_id,
                        _cool.stopping_threshold,
                        _cool.negative_check,
                        _cool.claim_path,
                        _cool.claim_sha256,
                        _cool.claim_mode,
                    ],
                )

            # AC-25: campaign.created (recovery insert -- a campaign that exists
            # only in cool JSON, e.g. created before cut-over, being materialized
            # into the warm table here for the first time).
            emit_or_legacy(
                kind="campaign.created",
                entity=[full_id],
                data=asdict(cool),
                legacy_write=_recovery_insert_legacy_write,
                cwd=workspace_root,
            )

    def _concluded_legacy_write() -> None:
        db.execute(
            "UPDATE campaigns SET status = 'concluded', concluded_at = ?, outcome_label = ?, conclusion = ?, negative_check = ? WHERE id = ?",
            [concluded_at, outcome_label, conclusion, negative_check, full_id],
        )
        db.commit()
        if catalog_dir is not None:
            refreshed = get_campaign(db, full_id, catalog_dir=catalog_dir)
            if refreshed is not None:
                write_campaign_cool(refreshed, catalog_dir)

    # AC-25: campaign.concluded
    concluded_data: dict[str, Any] = {
        "concluded_at": concluded_at,
        "outcome_label": outcome_label,
        "conclusion": conclusion,
        "negative_check": negative_check,
        "stepback_status": "bypassed"
        if stepback_bypassed
        else ("hold_downgraded" if stepback_downgraded else "nominal"),
    }
    if stepback_outcomes:
        concluded_data["stepback_outcomes"] = stepback_outcomes
    if validated_epistemic is not None:
        concluded_data["epistemic_outcome"] = validated_epistemic

    emit_or_legacy(
        kind="campaign.concluded",
        entity=[full_id],
        data=concluded_data,
        legacy_write=_concluded_legacy_write,
        cwd=workspace_root,
    )
    event("campaign.conclude", campaign_id=full_id, verdict=outcome_label)

    if catalog_dir is not None and _current_mode():
        # Hooks may re-query the catalog and must see the campaign concluded;
        # the unit-of-work refresh only runs after they return (debt #2843).
        from bathos.runlog.ingest import ingest_after_write

        ingest_after_write(catalog_dir)

    _run_campaign_conclude_hooks(
        db, full_id, outcome_label, catalog_dir, member_ids=precomputed_member_ids
    )


def _nz(value: str | None) -> str | None:
    return value if value else None


def _merge_warm_cool(warm: Campaign | None, cool: Campaign | None) -> Campaign | None:
    """Merge warm DuckDB and cool JSON using ingest warm-wins rules."""
    if warm is None:
        return cool
    if cool is None:
        return warm
    concluded = warm.status == "concluded"
    return Campaign(
        id=warm.id,
        project_slug=cool.project_slug or warm.project_slug,
        name=cool.name or warm.name,
        mode=warm.mode,
        question=cool.question if cool.question is not None else warm.question,
        hypothesis=cool.hypothesis if cool.hypothesis is not None else warm.hypothesis,
        status=warm.status if concluded else (cool.status or warm.status),
        started_at=cool.started_at or warm.started_at,
        concluded_at=warm.concluded_at if concluded else cool.concluded_at,
        conclusion=warm.conclusion if concluded else cool.conclusion,
        outcome_label=warm.outcome_label if concluded else cool.outcome_label,
        parent_campaign_id=cool.parent_campaign_id or warm.parent_campaign_id,
        stopping_threshold=(
            warm.stopping_threshold
            if warm.stopping_threshold is not None
            else cool.stopping_threshold
        ),
        negative_check=_nz(warm.negative_check) or _nz(cool.negative_check),
        claim_path=_nz(warm.claim_path) or _nz(cool.claim_path),
        claim_sha256=_nz(warm.claim_sha256) or _nz(cool.claim_sha256),
        claim_mode=_nz(warm.claim_mode) or _nz(cool.claim_mode),
    )


def get_campaign(db, campaign_id: str, catalog_dir: Path | None = None) -> Campaign | None:
    """Fetch campaign by ID from warm DuckDB merged with cool JSON."""
    try:
        full_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
    except CampaignError as e:
        if "Ambiguous" in str(e):
            raise
        return None
    warm: Campaign | None = None
    if db is not None:
        try:
            rows = db.execute(
                "SELECT id, project_slug, name, mode, question, hypothesis, status, started_at, concluded_at, conclusion, outcome_label, parent_campaign_id, stopping_threshold, negative_check, claim_path, claim_sha256, claim_mode FROM campaigns WHERE id = ?",
                [full_id],
            ).fetchall()
        except duckdb.CatalogException:
            # Fresh catalog DB before any campaign has been created/ingested has no `campaigns` table yet.
            rows = []
        except duckdb.Error:
            try:
                rows = db.execute(
                    "SELECT id, project_slug, name, mode, question, hypothesis, status, started_at, concluded_at, conclusion, outcome_label, parent_campaign_id, stopping_threshold, negative_check FROM campaigns WHERE id = ?",
                    [full_id],
                ).fetchall()
            except duckdb.CatalogException:
                rows = []
            except duckdb.Error:
                try:
                    rows = db.execute(
                        "SELECT id, project_slug, name, mode, question, hypothesis, status, started_at, concluded_at, conclusion, outcome_label, parent_campaign_id, stopping_threshold FROM campaigns WHERE id = ?",
                        [full_id],
                    ).fetchall()
                except duckdb.CatalogException:
                    rows = []
                if rows:
                    r = rows[0]
                    warm = Campaign(
                        id=r[0],
                        project_slug=r[1],
                        name=r[2],
                        mode=r[3],
                        question=r[4],
                        hypothesis=r[5],
                        status=r[6],
                        started_at=r[7],
                        concluded_at=r[8],
                        conclusion=r[9],
                        outcome_label=r[10],
                        parent_campaign_id=r[11],
                        stopping_threshold=r[12],
                    )
                rows = []
            else:
                if rows:
                    r = rows[0]
                    warm = Campaign(
                        id=r[0],
                        project_slug=r[1],
                        name=r[2],
                        mode=r[3],
                        question=r[4],
                        hypothesis=r[5],
                        status=r[6],
                        started_at=r[7],
                        concluded_at=r[8],
                        conclusion=r[9],
                        outcome_label=r[10],
                        parent_campaign_id=r[11],
                        stopping_threshold=r[12],
                        negative_check=r[13],
                    )
                rows = []
        if rows:
            r = rows[0]
            extra = r[14:] if len(r) > 14 else (None, None, None)
            warm = Campaign(
                id=r[0],
                project_slug=r[1],
                name=r[2],
                mode=r[3],
                question=r[4],
                hypothesis=r[5],
                status=r[6],
                started_at=r[7],
                concluded_at=r[8],
                conclusion=r[9],
                outcome_label=r[10],
                parent_campaign_id=r[11],
                stopping_threshold=r[12],
                negative_check=r[13],
                claim_path=extra[0] if extra else None,
                claim_sha256=extra[1] if len(extra) > 1 else None,
                claim_mode=extra[2] if len(extra) > 2 else None,
            )
    cool = None
    if catalog_dir is not None:
        cool = next((c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None)
    return _merge_warm_cool(warm, cool)


def list_campaigns(
    db,
    project_slug: str | None = None,
    status: str | None = None,
    catalog_dir: Path | None = None,
) -> list[Campaign]:
    """List campaigns with optional filters, unioning cool JSON when catalog_dir is set."""
    by_id: dict[str, Campaign] = {}
    if db is not None:
        query = "SELECT id, project_slug, name, mode, question, hypothesis, status, started_at, concluded_at, conclusion, outcome_label, parent_campaign_id, stopping_threshold, negative_check, claim_path, claim_sha256, claim_mode FROM campaigns WHERE 1=1"
        params: list = []
        if project_slug:
            query += " AND project_slug = ?"
            params.append(project_slug)
        try:
            rows = db.execute(query, params).fetchall()
        except duckdb.CatalogException:
            # Fresh catalog DB before any campaign has been created/ingested has no `campaigns` table yet.
            rows = []
        except duckdb.Error:
            query = "SELECT id, project_slug, name, mode, question, hypothesis, status, started_at, concluded_at, conclusion, outcome_label, parent_campaign_id, stopping_threshold, negative_check FROM campaigns WHERE 1=1"
            if project_slug:
                query += " AND project_slug = ?"
            try:
                rows = db.execute(query, params).fetchall()
            except duckdb.CatalogException:
                rows = []
        for r in rows:
            extra = r[14:] if len(r) > 14 else (None, None, None)
            by_id[r[0]] = Campaign(
                id=r[0],
                project_slug=r[1],
                name=r[2],
                mode=r[3],
                question=r[4],
                hypothesis=r[5],
                status=r[6],
                started_at=r[7],
                concluded_at=r[8],
                conclusion=r[9],
                outcome_label=r[10],
                parent_campaign_id=r[11],
                stopping_threshold=r[12],
                negative_check=r[13],
                claim_path=extra[0] if extra else None,
                claim_sha256=extra[1] if len(extra) > 1 else None,
                claim_mode=extra[2] if len(extra) > 2 else None,
            )
    if catalog_dir is not None:
        for cool in read_cool_campaigns(catalog_dir):
            if project_slug and cool.project_slug != project_slug:
                continue
            merged = _merge_warm_cool(by_id.get(cool.id), cool)
            if merged is not None:
                by_id[cool.id] = merged
    campaigns = [c for c in by_id.values() if c is not None]
    if status:
        campaigns = [c for c in campaigns if c.status == status]
    return campaigns


def review_campaign(
    db, campaign_id: str, catalog_dir: Path | None = None, workspace_root: Path | None = None
) -> dict:
    """Generate campaign review: residual rate, bypass rate, outcome distribution, anomalies, and POPPER summary.

    With `workspace_root`, also lists the postmortem `[[amendments]]` of member runs (spec
    261026 D5); they never change a recorded outcome."""
    try:
        campaign_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
    except CampaignError as e:
        return {"error": str(e)}
    rows = []
    if db is not None:
        try:
            rows = db.execute(
                """
                SELECT r.id, r.sidecar_mode, r.outcome, r.outcome_is_residual
                FROM campaign_runs cr
                INNER JOIN runs r ON cr.run_id = r.id
                WHERE cr.campaign_id = ?
            """,
                [campaign_id],
            ).fetchall()
        except duckdb.Error:
            rows = []
    by_id = {r[0]: r for r in rows}
    if catalog_dir is not None and not _log_mode(catalog_dir):
        from bathos.catalog import read_runs

        for r in read_runs(catalog_dir):
            if r.campaign_id == campaign_id and r.id not in by_id:
                by_id[r.id] = (r.id, r.sidecar_mode, r.outcome, r.outcome_is_residual)
    elif catalog_dir is not None and db is not None:
        try:
            extra_rows = db.execute(
                "SELECT id, sidecar_mode, outcome, outcome_is_residual FROM runs "
                "WHERE campaign_id = ?",
                [campaign_id],
            ).fetchall()
        except duckdb.Error:
            extra_rows = []
        for r in extra_rows:
            if r[0] and r[0] not in by_id:
                by_id[r[0]] = r
    rows = list(by_id.values())

    if not rows:
        return {"error": f"Campaign {campaign_id} not found or has no runs"}

    total = len(rows)
    residual_count = sum(1 for r in rows if r[3])
    bypassed_count = sum(1 for r in rows if r[1] == "bypassed")
    unknown_count = sum(1 for r in rows if r[2] in ("unknown", ""))

    outcome_dist = {}
    for r in rows:
        outcome_dist[r[2] or "unknown"] = outcome_dist.get(r[2] or "unknown", 0) + 1

    anomalies = []
    residual_rate = residual_count / total
    bypass_rate = bypassed_count / total
    unknown_rate = unknown_count / total
    if residual_rate > 0.10:
        anomalies.append(f"High residual rate: {residual_rate:.1%} ({residual_count}/{total} runs)")
    if bypass_rate > 0.10:
        anomalies.append(f"High bypass rate: {bypass_rate:.1%} ({bypassed_count}/{total} runs)")
    if unknown_count > 0:
        anomalies.append(f"{unknown_count} runs with unknown outcome")

    # POPPER sequential test summary
    popper_data = None
    campaign_meta = None
    if db is not None:
        try:
            campaign_meta = db.execute(
                "SELECT mode, stopping_threshold FROM campaigns WHERE id = ?", [campaign_id]
            ).fetchone()
        except duckdb.Error:
            campaign_meta = None
    if campaign_meta is None and catalog_dir is not None:
        cool_c = next((c for c in read_cool_campaigns(catalog_dir) if c.id == campaign_id), None)
        if cool_c is not None:
            campaign_meta = (cool_c.mode, cool_c.stopping_threshold)
    if campaign_meta and campaign_meta[0] == "sequential":
        stopping_threshold = campaign_meta[1]
        script_rows = []
        if db is not None:
            excluded = ", ".join(
                f"'{lbl}'" for lbl in sorted({"error", "unknown", *EPISTEMIC_OUTCOME_LABELS})
            )
            try:
                script_rows = db.execute(
                    f"""
            SELECT
                COALESCE(NULLIF(r.script_sha256, ''), r.sidecar_path, '_ungrouped') AS script_key,
                COUNT(*) FILTER (WHERE r.outcome NOT IN ({excluded})
                    AND NOT list_contains($1, cr.run_id)) AS n_effective,
                COUNT(*) FILTER (WHERE r.outcome IN ({excluded})
                    OR list_contains($1, cr.run_id)) AS n_excluded,
                EXP(SUM(CASE WHEN list_contains($1, cr.run_id) THEN LEAST(LN({capped_evalue_sql()}), 0)
                    ELSE LN({capped_evalue_sql()}) END)
                    FILTER (WHERE r.outcome NOT IN ({excluded}))) AS evalue_product
            FROM campaign_runs cr
            INNER JOIN runs r ON cr.run_id = r.id
            WHERE cr.campaign_id = $2 AND cr.evalue IS NOT NULL
            GROUP BY script_key
            ORDER BY script_key
        """,
                    [_superseded_run_ids(db), campaign_id],
                ).fetchall()
            except duckdb.Error:
                script_rows = []

        scripts = []
        for sr in script_rows:
            ep = sr[3] if sr[3] is not None else 1.0
            met = stopping_threshold is not None and ep >= stopping_threshold
            scripts.append(
                {
                    "script_key": sr[0],
                    "n_effective": sr[1],
                    "n_excluded": sr[2],
                    "evalue_product": ep,
                    "threshold_met": met,
                }
            )

        threshold_met = (
            len(scripts) > 0
            and stopping_threshold is not None
            and all(s["threshold_met"] for s in scripts)
        )
        popper_data = {
            "mode": "sequential",
            "stopping_threshold": stopping_threshold,
            "threshold_met": threshold_met,
            "scripts": scripts,
        }
        if not scripts:
            popper_data["gap"] = "evalues_unavailable"

    # AC-12 slice (Phase 2a, #4552): informational, non-gating blast-radius status.
    # "clean" (the fold's own default for "no ledger record") is the correct value
    # both when nothing has ever been flagged AND when this campaign has no
    # registered claim at all -- propagate_to_claims only ever writes a claim-level
    # record when a claim IS registered and implicated, so no special-casing is
    # needed here for "does this campaign even have a claim".
    blast_radius_status = "clean"
    claim_blast_radius_status = "clean"
    if catalog_dir is not None:
        # `db` (when not None) is a connection this function does not own -- it may
        # be read-only (the real CLI/MCP `campaign review` path opens it that way).
        # DuckDB refuses a second connection to the same file with a different
        # config, so reuse `db` via the `_using_conn` variant rather than letting
        # fold_blast_radius_state() open its own (confirmed crash via direct
        # reproduction: duckdb.ConnectionException on any catalog with a compacted
        # bathos.db, i.e. the normal case).
        if db is not None:
            from bathos.blast_radius import fold_blast_radius_state_using_conn

            blast_radius_status = fold_blast_radius_state_using_conn(db, "campaign", campaign_id)
            claim_blast_radius_status = fold_blast_radius_state_using_conn(db, "claim", campaign_id)
        else:
            from bathos.blast_radius import fold_blast_radius_state

            blast_radius_status = fold_blast_radius_state(catalog_dir, "campaign", campaign_id)
            claim_blast_radius_status = fold_blast_radius_state(catalog_dir, "claim", campaign_id)

    validity_summary = {
        "counts_by_state": {},
        "hidden_runs": [],
        "estimand_epochs": {},
    }
    member_run_ids = [r[0] for r in rows]
    if member_run_ids:
        try:
            from bathos.validity import resolve_validity

            cat_path = Path(catalog_dir) if catalog_dir else None
            v_map = resolve_validity(
                member_run_ids, cat_path or Path.cwd(), db=db, workspace_root=workspace_root
            )
            for rid, v in v_map.items():
                validity_summary["counts_by_state"][v.state] = (
                    validity_summary["counts_by_state"].get(v.state, 0) + 1
                )
                if v.is_hidden:
                    validity_summary["hidden_runs"].append(
                        {"run_id": rid, "state": v.state, "reason": v.reason}
                    )
                if v.estimand_marker:
                    pkg = v.estimand_marker.split(":")[0]
                    validity_summary["estimand_epochs"].setdefault(pkg, set()).add(
                        v.estimand_marker
                    )
            validity_summary["estimand_epochs"] = {
                k: sorted(v) for k, v in validity_summary["estimand_epochs"].items()
            }
        except Exception as exc:
            logger.debug("Could not summarize campaign validity for %s: %s", campaign_id, exc)

    from bathos.coverage_gate import check_campaign_measure_and_estimand_gates
    from bathos.premises import summarize_campaign_premises

    scope_premises = summarize_campaign_premises(
        member_run_ids, db=db, catalog_dir=catalog_dir, workspace_root=workspace_root
    )
    me_audit = check_campaign_measure_and_estimand_gates(
        db,
        campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
    )

    verdict_workspace_root = workspace_root or _default_workspace_root()
    supersession_banners: list[dict[str, Any]] = []
    superseded_claims: list[str] = []
    verdict_summary: dict[str, Any] = {
        "verdict_count": 0,
        "superseded_count": 0,
        "superseded_claims": [],
        "closure_strengths": [],
        "failure_classes": [],
        "verdicts": [],
    }
    if verdict_workspace_root is not None:
        with suppress(Exception):
            from bathos.verdicts import (
                _collect_claims_from_banners,
                _id_or_path_matches,
                discover_verdicts,
                resolve_supersession_banners,
            )

            supersession_banners = resolve_supersession_banners(
                verdict_workspace_root,
                campaign_ids=[campaign_id],
                run_ids=member_run_ids,
            )
            superseded_claims = _collect_claims_from_banners(supersession_banners)
            all_verdicts = discover_verdicts(
                verdict_workspace_root,
                include_findings=True,
                include_docs=True,
                attach_banners=True,
            )
            linked_verdicts = [
                v
                for v in all_verdicts
                if any(_id_or_path_matches(campaign_id, cid) for cid in v.campaign_ids)
                or any(
                    _id_or_path_matches(rid, v_rid) for rid in member_run_ids for v_rid in v.run_ids
                )
            ]
            verdict_summary = {
                "verdict_count": len(linked_verdicts),
                "superseded_count": sum(1 for v in linked_verdicts if v.is_superseded),
                "superseded_claims": list(superseded_claims),
                "closure_strengths": sorted(
                    {v.closure_strength for v in linked_verdicts if v.closure_strength}
                ),
                "failure_classes": sorted(
                    {v.failure_class for v in linked_verdicts if v.failure_class}
                ),
                "verdicts": [v.to_dict() for v in linked_verdicts],
            }

    direction_data: dict[str, Any] = {}
    try:
        from bathos.direction import build_direction_context_for_campaign

        camp_obj = get_campaign(db, campaign_id, catalog_dir=catalog_dir)
        if camp_obj is not None:
            dir_ctx = build_direction_context_for_campaign(
                camp_obj,
                None,
                catalog_dir=catalog_dir,
                workspace_root=workspace_root,
                db=db,
            )
            direction_data = {
                "record": dir_ctx["record"],
                "headroom_status": dir_ctx["headroom"],
                "unrun_arms": dir_ctx["unrun_arms"],
                "stale_open_siblings": dir_ctx["stale_open_siblings"],
                "avenue_rollup": dir_ctx["avenue_rollup"],
            }
    except Exception:
        direction_data = {}

    ratchet_data: dict[str, Any] = {}
    try:
        from bathos.breakdown_gate import fetch_member_runs
        from bathos.ratchet import evaluate_campaign_ratchets

        rb_log_mode = _log_mode(catalog_dir)
        rb_fetched = (
            fetch_member_runs(
                db,
                member_run_ids,
                catalog_dir,
                cool_runs=[] if rb_log_mode else None,
                log_mode=rb_log_mode,
            )
            if member_run_ids
            else {}
        )
        rb_runs = [r for r in rb_fetched.values() if r is not None]
        ratchet_summary = evaluate_campaign_ratchets(
            rb_runs,
            catalog_dir=catalog_dir,
            workspace_root=verdict_workspace_root,
            db=db,
            log_mode=rb_log_mode,
        )
        ratchet_data = {
            "runs_evaluated": ratchet_summary["runs_evaluated"],
            "max_margin_burn": ratchet_summary["max_margin_burn"],
            "max_utilization": ratchet_summary["max_utilization"],
            "worst_run_id": ratchet_summary["worst_run_id"],
            "headroom_tradeoff_count": ratchet_summary["headroom_tradeoff_count"],
            "deferred_count": ratchet_summary["deferred_count"],
            "unattested_burn_runs": ratchet_summary["unattested_burn_runs"],
            "pareto_runs": ratchet_summary["pareto_runs"],
        }
    except Exception:
        ratchet_data = {}

    epistemic_blockers: dict[str, Any] = {
        "open_escalation_packets": [],
        "unresolved_undecidable_runs": [],
        "active_stopped_runs": [],
    }
    open_escalation_packets: list[dict[str, Any]] = []
    if verdict_workspace_root is not None:
        with suppress(Exception):
            from bathos.epistemic import discover_active_epistemic_blockers, scope_matches_target

            all_blk = discover_active_epistemic_blockers(
                verdict_workspace_root, catalog_dir=catalog_dir, db=db
            )
            open_escalation_packets = [
                {
                    "id": p["id"],
                    "decision_question": p.get("decision_question", ""),
                    "recommendation": p.get("recommendation", ""),
                    "blocked_scope": p["effective_blocked_scope"],
                }
                for p in all_blk["open_escalation_packets"]
                if scope_matches_target(
                    p["effective_blocked_scope"],
                    campaign_id=campaign_id,
                    run_ids=member_run_ids,
                )
            ]
            epistemic_blockers = {
                "open_escalation_packets": open_escalation_packets,
                "unresolved_undecidable_runs": [
                    {
                        "run_id": u["run"]["id"],
                        "epistemic_outcome": u["run"]
                        .get("metadata", {})
                        .get("epistemic_outcome", {}),
                    }
                    for u in all_blk["unresolved_undecidable_runs"]
                    if scope_matches_target(
                        u["blocked_scope"],
                        campaign_id=campaign_id,
                        run_ids=member_run_ids,
                    )
                ],
                "active_stopped_runs": [
                    {
                        "run_id": s["run"]["id"],
                        "epistemic_outcome": s["run"]
                        .get("metadata", {})
                        .get("epistemic_outcome", {}),
                    }
                    for s in all_blk["active_stopped_runs"]
                    if scope_matches_target(
                        s["blocked_scope"],
                        campaign_id=campaign_id,
                        run_ids=member_run_ids,
                    )
                ],
            }

    return {
        "total_runs": total,
        "residual_rate": residual_rate,
        "bypass_rate": bypass_rate,
        "unknown_rate": unknown_rate,
        "outcome_distribution": outcome_dist,
        "anomalies": anomalies,
        "popper": popper_data,
        "blast_radius_status": blast_radius_status,
        "claim_blast_radius_status": claim_blast_radius_status,
        "validity_summary": validity_summary,
        "amendments": _member_amendments(workspace_root, [r[0] for r in rows]),
        "waivers": _member_waivers(db, workspace_root, [r[0] for r in rows], catalog_dir),
        "scope_premises": scope_premises,
        "supersession_banners": supersession_banners,
        "superseded_claims": superseded_claims,
        "is_superseded": bool(supersession_banners),
        "verdict_summary": verdict_summary,
        "calibration_probes": me_audit.calibration_probes,
        "assumption_waivers": me_audit.assumption_waivers,
        "unverified_assumptions": me_audit.unverified_assumptions,
        "direction": direction_data,
        "ratchet": ratchet_data,
        "epistemic_blockers": epistemic_blockers,
        "open_escalation_packets": open_escalation_packets,
    }


def _default_workspace_root() -> Path | None:
    """Resolve the active workspace root, returning None outside a workspace."""
    with suppress(Exception):
        from bathos.workspace import resolve_workspace

        return resolve_workspace().fs_root
    return None


def _member_waivers(db, workspace_root, run_ids: list[str], catalog_dir) -> list[dict]:
    from bathos.breakdown_gate import member_waivers

    return member_waivers(db, run_ids, workspace_root, catalog_dir, _log_mode(catalog_dir))


def _member_amendments(workspace_root: Path | None, run_ids: list[str]) -> list[dict]:
    if workspace_root is None:
        return []
    from bathos.postmortem import amendments_by_run

    return amendments_by_run(workspace_root, run_ids)


def emit_campaign_report(
    db,
    catalog_dir: str,
    campaign_id: str,
    figure_manifest_ref: str | None = None,
    workspace_root: Path | None = None,
) -> None:
    """Emit a campaign report JSON sidecar at <catalog>/sidecars/<campaign_id>/campaign_report.json.

    This function generates a truth-only report capturing summary stats from the campaign,
    closing the recon gap where campaign_review renders stats to console and discards them.

    Args:
        db: DuckDB connection.
        catalog_dir: Path to the bathos catalog root (where sidecars/ lives).
        campaign_id: Campaign ID to generate the report for.
        figure_manifest_ref: Optional path reference to the figure manifest
            (e.g., "sidecars/<campaign_id>/figure_manifest.json").
        workspace_root: Optional workspace root for verdict/banner resolution
            (defaults to `resolve_workspace().fs_root`).

    Raises:
        CampaignError: If campaign not found or has no runs.
    """
    from pathlib import Path

    from bathos.campaign_report import CampaignReport, ScopePremisesReport

    cat = Path(catalog_dir)

    campaign_id = _resolve_campaign_id(db, campaign_id, catalog_dir=cat)
    campaign = get_campaign(db, campaign_id, catalog_dir=cat)
    if campaign is None:
        raise CampaignError(f"Campaign {campaign_id} not found")
    campaign_conclusion = campaign.conclusion

    member_ids = union_campaign_member_ids(db, campaign_id, cat)
    review_data: dict[str, Any]
    if not member_ids:
        empty_banners: list[dict[str, Any]] = []
        empty_verdicts: list[dict[str, Any]] = []
        verdict_workspace_root = workspace_root or _default_workspace_root()
        if verdict_workspace_root is not None:
            with suppress(Exception):
                from bathos.verdicts import (
                    _id_or_path_matches,
                    discover_verdicts,
                    resolve_supersession_banners,
                )

                empty_banners = resolve_supersession_banners(
                    verdict_workspace_root, campaign_ids=[campaign_id]
                )
                empty_verdicts = [
                    v.to_dict()
                    for v in discover_verdicts(
                        verdict_workspace_root,
                        include_findings=True,
                        include_docs=True,
                        attach_banners=True,
                    )
                    if any(_id_or_path_matches(campaign_id, cid) for cid in v.campaign_ids)
                ]
        review_data = {
            "total_runs": 0,
            "residual_rate": 0.0,
            "bypass_rate": 0.0,
            "unknown_rate": 0.0,
            "outcome_distribution": {},
            "anomalies": [],
            "popper": None,
            "supersession_banners": empty_banners,
            "verdict_summary": {"verdicts": empty_verdicts},
        }
        stage_breakdown = {}
    else:
        review_data = review_campaign(
            db, campaign_id, catalog_dir=cat, workspace_root=workspace_root
        )
        if "error" in review_data:
            raise CampaignError(review_data["error"])
        stage_breakdown = {}
        if db is not None:
            stage_rows = db.execute(
                """
            SELECT COALESCE(NULLIF(r.stage_name, ''), NULL) AS stage_key, COUNT(*) AS count
            FROM campaign_runs cr
            INNER JOIN runs r ON cr.run_id = r.id
            WHERE cr.campaign_id = ?
            GROUP BY stage_key
        """,
                [campaign_id],
            ).fetchall()
            for stage_key, count in stage_rows:
                stage_breakdown[stage_key] = count

    # Create the campaign report
    raw_scope_premises = review_data.get("scope_premises")
    scope_premises_model = (
        ScopePremisesReport.model_validate(raw_scope_premises)
        if isinstance(raw_scope_premises, dict) and raw_scope_premises.get("total_premises", 0) > 0
        else None
    )
    verdict_summary = review_data.get("verdict_summary") or {}
    report = CampaignReport(
        report_version="1.0",
        campaign_id=campaign_id,
        total_runs=review_data["total_runs"],
        residual_rate=review_data["residual_rate"],
        bypass_rate=review_data["bypass_rate"],
        unknown_rate=review_data["unknown_rate"],
        outcome_distribution=review_data["outcome_distribution"],
        anomalies=review_data["anomalies"],
        popper=review_data["popper"],
        conclude=campaign_conclusion,
        figure_manifest_ref=figure_manifest_ref,
        stage_breakdown=stage_breakdown,
        scope_premises=scope_premises_model,
        supersession_banners=list(review_data.get("supersession_banners") or []),
        verdict_metadata=list(verdict_summary.get("verdicts") or []),
        calibration_probes=review_data.get("calibration_probes") or None,
        assumption_waivers=review_data.get("assumption_waivers") or None,
        unverified_assumptions=review_data.get("unverified_assumptions") or None,
    )

    # Write the report to the sidecar path
    sidecar_dir = Path(catalog_dir) / "sidecars" / campaign_id
    report_path = sidecar_dir / "campaign_report.json"
    report.write_report(report_path)

    event("campaign.report.emit", campaign_id=campaign_id, report_path=str(report_path))


def emit_figure_manifest(db, catalog_dir: str, campaign_id: str) -> None:
    """Emit an empty figure manifest JSON sidecar at <catalog>/sidecars/<campaign_id>/figure_manifest.json.

    Deprecated:
        ``emit_figure_manifest()`` always writes an empty ``figures=[]`` stub
        and is deprecated (ecosystem OD-2(a)). :class:`bathos.figure_manifest.FigureManifest`
        is frozen for reader compatibility.

    Args:
        db: DuckDB connection.
        catalog_dir: Path to the bathos catalog root (where sidecars/ lives).
        campaign_id: Campaign ID to generate the manifest for.

    Raises:
        CampaignError: If campaign not found.
    """
    import warnings
    from pathlib import Path

    from bathos.figure_manifest import FigureManifest

    warnings.warn(
        "emit_figure_manifest() emits an empty figures=[] stub and is deprecated; "
        "FigureManifest is frozen for reader compatibility.",
        DeprecationWarning,
        stacklevel=2,
    )

    cat = Path(catalog_dir)
    campaign_id = _resolve_campaign_id(db, campaign_id, catalog_dir=cat)
    campaign = get_campaign(db, campaign_id, catalog_dir=cat)
    if campaign is None:
        raise CampaignError(f"Campaign {campaign_id} not found")

    # Create an empty figure manifest (bathos truth-only: no rendering)
    manifest = FigureManifest(
        manifest_version="1.0",
        campaign_id=campaign_id,
        figures=[],  # Empty: all rendering delegated to maraxiom
    )

    # Write the manifest to the sidecar path
    sidecar_dir = Path(catalog_dir) / "sidecars" / campaign_id
    manifest_path = sidecar_dir / "figure_manifest.json"
    manifest.write_manifest(manifest_path)

    event("campaign.manifest.emit", campaign_id=campaign_id, manifest_path=str(manifest_path))


def emit_claim_coverage_report(
    db,  # noqa: ARG001 - kept for signature compatibility
    catalog_dir: str | Path,
    campaign_id: str,
    verdict: str,
    uncovered_clauses: list[str],
    claim,
    bypass_reason: str | None = None,
    *,
    contradicted_clauses: list[str] | None = None,
    clause_verdicts: dict[str, str] | None = None,
    exploratory_excluded_runs: list[str] | None = None,
    laundering_tripwires: list[dict] | None = None,
    not_counted_runs: list[dict] | None = None,
    contradicting_runs: list[dict] | None = None,
) -> None:
    """Emit a claim-coverage JSON report to the catalog sidecar directory.

    AC-12 implementation: Creates a JSON report documenting union gate clause coverage.

    Args:
        db: DuckDB connection (not used in this implementation, kept for signature compatibility)
        catalog_dir: Path to the bathos catalog root (where sidecars/ lives)
        campaign_id: Campaign ID
        verdict: Result of union gate check ('covered' or 'confounded')
        uncovered_clauses: List of clause IDs that were not covered by any run
        claim: ClaimFile object parsed from claim.bth.toml
        bypass_reason: Optional reason if verdict was bypassed (e.g., "force_verdict flag")

    Raises:
        None (errors are raised for directory creation failures)
    """
    import json
    from pathlib import Path

    # Compute coverage fraction
    total_clauses = len(claim.union_gate_clauses)
    covered_clauses = [
        c["id"] for c in claim.union_gate_clauses if c["id"] not in uncovered_clauses
    ]
    coverage_fraction = len(covered_clauses) / total_clauses if total_clauses > 0 else 1.0

    # Determine if verdict was blocked (confounded with no bypass)
    verdict_blocked = verdict == "confounded" and bypass_reason is None

    # Build JSON payload
    from bathos.claim import format_clause_ref

    clause_labels = {
        clause.get("id"): format_clause_ref(clause)
        for clause in claim.union_gate_clauses
        if clause.get("id")
    }

    payload = {
        "coverage_fraction": coverage_fraction,
        "covered_clauses": covered_clauses,
        "uncovered_clauses": uncovered_clauses,
        "clause_labels": clause_labels,
        "contradicted_clauses": list(contradicted_clauses or []),
        "verdict_blocked": verdict_blocked,
        "bypass_reason": bypass_reason,
    }
    if clause_verdicts is not None:
        payload["clause_verdicts"] = dict(clause_verdicts)
    if exploratory_excluded_runs is not None:
        payload["exploratory_excluded_runs"] = list(exploratory_excluded_runs)
    if laundering_tripwires is not None:
        payload["laundering_tripwires"] = list(laundering_tripwires)
    if not_counted_runs:
        payload["not_counted_runs"] = list(not_counted_runs)
    if contradicting_runs:
        payload["contradicting_runs"] = list(contradicting_runs)

    # Write to sidecar directory with atomic write-then-rename
    catalog_path = Path(catalog_dir)
    sidecar_dir = catalog_path / "sidecars" / campaign_id
    sidecar_dir.mkdir(parents=True, exist_ok=True)

    filename = f"claim_coverage_{campaign_id}.json"
    tmp_path = sidecar_dir / (filename + ".tmp")
    final_path = sidecar_dir / filename

    # Atomic write
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
    tmp_path.rename(final_path)

    event("claim.coverage_report.emit", campaign_id=campaign_id, report_path=str(final_path))
