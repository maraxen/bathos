"""Cross-project audit of recent runs and campaigns."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bathos.campaigns import ensure_base_tables
from bathos.index import catalog_readable, connect_read
from bathos.runlog.mode import is_log_mode
from bathos.schema import CURRENT_SCHEMA_VERSION

logger = logging.getLogger(__name__)


@dataclass
class SignalResult:
    """Result of a single sprint-audit signal computation.

    Attributes:
        signal: Signal name (e.g., 'control_arm_rate').
        value: Numeric value (float or None if unavailable).
        level: Severity level ('INFO', 'OK', or 'WARNING').
        message: Human-readable message describing the result.
    """

    signal: str
    value: float | None
    level: str
    message: str


def _compute_outcome_entropy(outcomes: list[str]) -> float:
    """Compute Shannon entropy (in nats) of outcome label distribution.

    Args:
        outcomes: List of outcome labels.

    Returns:
        Shannon entropy H = -Σ p_i * ln(p_i) in nats (natural log).
        Returns 0.0 if list is empty or has only one unique label.
    """
    if not outcomes:
        return 0.0

    outcome_counts: dict[str, int] = {}
    for outcome in outcomes:
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1

    if len(outcome_counts) == 1:
        return 0.0

    total = len(outcomes)
    entropy = 0.0
    for count in outcome_counts.values():
        if count > 0:
            p = count / total
            entropy -= p * math.log(p)

    return entropy


def _load_sidecar_outcomes(sidecar_path: str) -> set[str]:
    """Load outcome labels declared in a sidecar file.

    Args:
        sidecar_path: Path to .bth.toml file.

    Returns:
        Set of declared outcome labels, or empty set if unable to load.
    """
    try:
        import tomllib

        path = Path(sidecar_path)
        if not path.exists():
            return set()
        data = tomllib.loads(path.read_text())

        # Extract outcomes from [outcomes.*] sections
        outcomes = set()
        for key in data:
            if key == "outcomes" and isinstance(data[key], dict):
                outcomes.update(data[key].keys())
        return outcomes
    except Exception:
        return set()


def _load_sidecar_schema_keys(sidecar_path: str) -> set[str] | None:
    """Load result_schema field names declared in a sidecar file.

    Args:
        sidecar_path: Path to .bth.toml file.

    Returns:
        Set of declared result_schema field names, or None if the sidecar
        could not be read or parsed (caller should exclude this run from the
        schema_overflow_rate denominator rather than counting it as clean).
    """
    try:
        import tomllib

        path = Path(sidecar_path)
        if not path.exists():
            return set()
        data = tomllib.loads(path.read_text())
        return set(data.get("result_schema", {}).keys())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    except Exception:
        return None


def signal_control_arm_rate(project_slug: str, db_path: Path) -> SignalResult:
    """Signal 9: control_arm_rate — fraction of runs with ctrl_* outcome labels.

    Args:
        project_slug: Project identifier.
        db_path: Path to warm DB (bathos.db).

    Returns:
        SignalResult with value (control_arm_rate as float or None),
        level ('INFO', 'OK', or 'WARNING'), and message.

    Semantics:
        - If warm DB does not exist: value=None, level='INFO'
        - If no runs exist: value=0.0, level='INFO'
        - If control_arm_rate > 0.0: level='OK'
        - If control_arm_rate == 0.0 AND validation/production runs exist: level='WARNING'
          (no control arm found in validation/production campaigns)
    """
    if not catalog_readable(db_path.parent):
        return SignalResult(
            signal="control_arm_rate",
            value=None,
            level="INFO",
            message="warm DB not available",
        )

    try:
        with connect_read(db_path.parent, read_only=True) as conn:
            # Count total runs
            total_row = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE project_slug = ?", [project_slug]
            ).fetchone()
            total = total_row[0] if total_row is not None else 0

            if total == 0:
                return SignalResult(
                    signal="control_arm_rate",
                    value=0.0,
                    level="INFO",
                    message="no runs in project",
                )

            # Count control arm runs (outcome LIKE 'ctrl_%')
            ctrl_row = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE project_slug = ? AND outcome LIKE 'ctrl_%'",
                [project_slug],
            ).fetchone()
            ctrl_count = ctrl_row[0] if ctrl_row is not None else 0

            rate = ctrl_count / total

            # Check if any validation/production campaign runs exist
            has_val_prod = conn.execute(
                "SELECT 1 FROM runs WHERE project_slug = ? AND stage_name IN ('validation','production') LIMIT 1",
                [project_slug],
            ).fetchone()

            level = "OK"
            message = (
                f"control_arm_rate={rate:.2%} ({ctrl_count}/{total} runs with ctrl_* outcomes)"
            )

            if rate == 0.0 and has_val_prod:
                level = "WARNING"
                message += " — no control arm runs found in validation/production campaigns"

            return SignalResult(
                signal="control_arm_rate",
                value=rate,
                level=level,
                message=message,
            )
    except Exception as e:
        return SignalResult(
            signal="control_arm_rate",
            value=None,
            level="INFO",
            message=f"error computing control_arm_rate: {e}",
        )


def _load_submitted_job_ids_from_index(conn: Any, project_slug: str) -> set[str]:
    """Query `index.db`'s folded `submits` table for submitted job IDs."""
    submit_rows = conn.execute(
        "SELECT myxcel_job_id, slurm_job_id FROM submits WHERE project_slug = ?",
        [project_slug],
    ).fetchall()
    submitted_job_ids: set[str] = set()
    for myxcel_jid, slurm_jid in submit_rows:
        if myxcel_jid:
            submitted_job_ids.add(str(myxcel_jid))
        if slurm_jid:
            submitted_job_ids.add(str(slurm_jid))
    return submitted_job_ids


def _load_submitted_job_ids_from_parquet(catalog_dir: Path, project_slug: str) -> set[str]:
    """Legacy fallback: read submit-provenance Parquet fragments from `submits/<slug>/`."""
    import pyarrow.parquet as pq_lib

    from bathos.schema import concat_tables_normalized

    provenance_dir = catalog_dir / "submits" / project_slug
    if not provenance_dir.exists():
        return set()

    provenance_files = [
        f
        for f in provenance_dir.glob("**/*.parquet")
        if not f.name.endswith(".tmp") and not f.name.endswith(".tmp.parquet")
    ]
    if not provenance_files:
        return set()

    submitted_job_ids: set[str] = set()
    try:
        tables = [pq_lib.read_table(str(f)) for f in provenance_files]
        if tables:
            combined = concat_tables_normalized(
                tables, timestamp_columns=("submitted_at",), promote_options="permissive"
            )
            for col in ("myxcel_job_id", "slurm_job_id"):
                if col in combined.column_names:
                    for jid in combined.column(col).to_pylist():
                        if jid:
                            submitted_job_ids.add(str(jid))
    except Exception as exc:
        logger.debug("Could not read submit provenance files: %s", exc)
    return submitted_job_ids


def signal_submit_bypass_rate(
    project_slug: str, db_path: Path, catalog_dir: Path  # noqa: ARG001 -- kept for API stability
) -> SignalResult:
    """Signal 10: submit_bypass_rate — fraction of validation/production runs not submitted via bth submit.

    Args:
        project_slug: Project identifier.
        db_path: Path to warm DB (bathos.db). No longer read directly (AC-18
            review finding 2): the readability guard and the actual read now
            go through `catalog_readable(catalog_dir)`/`connect_read(catalog_dir,
            ...)` so this signal also sees the folded index post-cutover.
            Kept in the signature for call-site stability (this is also
            `signal_control_arm_rate`'s shape, and both are exercised
            positionally by tests/test_sprint_audit_signals.py).
        catalog_dir: Path to catalog directory (~/.bth/catalog).

    Returns:
        SignalResult with value (submit_bypass_rate as float or None),
        level ('INFO', 'OK', or 'WARNING'), and message.

    Semantics:
        - In log mode (`is_log_mode(catalog_dir)`), queries `index.db`'s folded
          `submits` table directly without globbing `submits/` Parquet files.
        - In legacy mode, falls back to reading submit-provenance Parquet records
          from `~/.bth/catalog/submits/<project_slug>/**/*.parquet`.
        - For each validation/production run with slurm_job_id populated, checks if matching
          submit-provenance exists (joined on runs.slurm_job_id = submits.myxcel_job_id / slurm_job_id).
        - If match found: run was submitted via bth submit.
        - If no match: run bypassed bth submit (e.g., direct sbatch call).
        - value = (bypassed runs) / (total validation/production runs with slurm_job_id).
        - WARNING if rate > 5% (threshold: submit_bypass_rate > 0.05).
        - OK if rate <= 5%.
        - INFO if no runs or no provenance records found yet.
    """
    # Query warm DB / index for validation/production runs with slurm_job_id
    if not catalog_readable(catalog_dir):
        return SignalResult(
            signal="submit_bypass_rate",
            value=None,
            level="INFO",
            message="warm DB not available",
        )

    try:
        with connect_read(catalog_dir, read_only=True) as conn:
            rows = conn.execute(
                "SELECT slurm_job_id FROM runs"
                " WHERE project_slug = ?"
                " AND stage_name IN ('validation', 'production')"
                " AND slurm_job_id IS NOT NULL AND slurm_job_id != ''",
                [project_slug],
            ).fetchall()

            if not rows:
                return SignalResult(
                    signal="submit_bypass_rate",
                    value=0.0,
                    level="INFO",
                    message="no validation/production cluster runs found",
                )

            if is_log_mode(catalog_dir):
                submitted_job_ids = _load_submitted_job_ids_from_index(conn, project_slug)
            else:
                submitted_job_ids = _load_submitted_job_ids_from_parquet(catalog_dir, project_slug)

            total = len(rows)
            bypassed = sum(1 for (jid,) in rows if jid not in submitted_job_ids)
            rate = bypassed / total

            level = "WARNING" if rate > 0.05 else "OK"
            message = (
                f"submit_bypass_rate={rate:.2%} ({bypassed}/{total} "
                f"validation/production runs bypassed bth submit)"
            )

            return SignalResult(
                signal="submit_bypass_rate",
                value=rate,
                level=level,
                message=message,
            )
    except Exception as e:
        return SignalResult(
            signal="submit_bypass_rate",
            value=None,
            level="INFO",
            message=f"error computing submit_bypass_rate: {e}",
        )


def signal_unarchived_stale_scripts(
    project_root: Path, catalog_dir: Path, project_slug: str | None = None
) -> SignalResult:
    """Signal 14: unarchived_stale_scripts_count -- sidecars with [status] stale=true that
    have no covering archived_items record (bathos.linter.check_archival_candidates).

    Unlike most other signals here, this is a count, not a rate -- there is no natural
    denominator (a project may have zero or a hundred experiment scripts), so unlike
    error_rate/bypass_explicit/etc. there is no proposed threshold here either; the count
    itself, surfaced every audit, is the signal. WARNING whenever count > 0 -- a stale,
    unarchived script is a live "wrong default" landmine (see prereg.gate_check
    SCRIPT_STALE) sitting in working-tree visibility, not merely a hygiene nit.

    project_slug scopes the archived_items lookup so a same-relative-path archived record
    in one project (catalog_dir is commonly shared across all of a researcher's projects)
    doesn't silently suppress this signal for a different project's same-path script.
    """
    try:
        from bathos.linter import check_archival_candidates

        issues = check_archival_candidates(project_root, catalog_dir, project_slug=project_slug)
        count = len(issues)
        level = "WARNING" if count > 0 else "OK"
        return SignalResult(
            signal="unarchived_stale_scripts_count",
            value=float(count),
            level=level,
            message=f"unarchived_stale_scripts_count={count}",
        )
    except Exception as e:
        return SignalResult(
            signal="unarchived_stale_scripts_count",
            value=None,
            level="INFO",
            message=f"error computing unarchived_stale_scripts_count: {e}",
        )


def _count_telemetry_catalog_reads(catalog_dir: Path | None, t0: datetime, t1: datetime) -> int:
    if catalog_dir is None:
        return 0
    logs_dir = catalog_dir / "logs"
    if not logs_dir.exists():
        return 0
    reads = 0
    for log_file in logs_dir.glob("events.*.jsonl"):
        try:
            for line in log_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                evt = json.loads(line)
                name = str(evt.get("name") or evt.get("event") or evt.get("tool") or "")
                if any(k in name.lower() for k in ("read", "query", "list", "get", "status")):
                    evt_time_str = evt.get("ts") or evt.get("timestamp") or evt.get("time") or evt.get("created_at")
                    if evt_time_str:
                        evt_time = datetime.fromisoformat(str(evt_time_str).replace("Z", "+00:00"))
                        if t0 <= evt_time <= t1:
                            reads += 1
        except Exception:
            continue
    return reads


def signal_stepback_unvarying_verdicts(
    project_slug: str, db_path: Path, catalog_dir: Path | None = None  # noqa: ARG001 -- kept for API stability
) -> SignalResult:
    """Signal 15: stepback_unvarying_verdicts (spec 261027 Section 6.1).

    Detects low score variance (sigma_S^2 < 0.005) or recommendation uniformity (U_rec == 1.0)
    across N >= 4 reviews in the project.
    """
    try:
        from bathos.stepback.catalog import list_reviews

        reviews = list_reviews(catalog_dir=catalog_dir)
        proj_reviews = [r for r in reviews if not r.project_slug or r.project_slug == project_slug]
        n_reviews = len(proj_reviews)
        if n_reviews < 4:
            return SignalResult(
                signal="stepback_unvarying_verdicts",
                value=None,
                level="INFO",
                message=f"Project {project_slug}: insufficient step-back reviews ({n_reviews} < 4)",
            )

        scored = [r.composite_score for r in proj_reviews if r.composite_score is not None]
        var = 0.0
        if len(scored) >= 2:
            mean_s = sum(scored) / len(scored)
            var = sum((s - mean_s) ** 2 for s in scored) / (len(scored) - 1)

        rec_counts: dict[str, int] = {}
        for r in proj_reviews:
            rec_counts[r.recommendation] = rec_counts.get(r.recommendation, 0) + 1
        max_rec_count = max(rec_counts.values()) if rec_counts else 0
        uniformity = max_rec_count / n_reviews

        if (len(scored) >= 2 and var < 0.005) or uniformity >= 1.0:
            val = var if (len(scored) >= 2 and var < 0.005) else uniformity
            return SignalResult(
                signal="stepback_unvarying_verdicts",
                value=val,
                level="WARNING",
                message=(
                    f"Project {project_slug}: stepback_unvarying_verdicts detected — "
                    f"score variance {var:.4f} < 0.005 or uniformity {uniformity:.1%} == 100% "
                    f"across {n_reviews} reviews"
                ),
            )
        return SignalResult(
            signal="stepback_unvarying_verdicts",
            value=var,
            level="OK",
            message=f"Project {project_slug}: stepback_unvarying_verdicts nominal (var={var:.4f}, uniformity={uniformity:.1%})",
        )
    except Exception as e:
        return SignalResult(
            signal="stepback_unvarying_verdicts",
            value=None,
            level="INFO",
            message=f"error computing stepback_unvarying_verdicts: {e}",
        )


class _CampaignEvidenceResolver:
    """Resolve a review's citations against its campaign's live member runs.

    Opens the catalog once (warm tier or folded index, with cool-tier fallbacks inside the
    campaign helpers) and caches each campaign's membership. A campaign that cannot be found, or
    that has no member runs left to resolve against, is *unverifiable* -- it falls back to the
    ``parse_citation`` syntax check and is never charged as rot.
    """

    def __init__(self, catalog_dir: Path | None) -> None:
        self._cat = catalog_dir
        self._con: Any = None
        self._opened = False
        self._cache: dict[str, tuple[Any, list[Any]] | None] = {}

    def _connection(self) -> Any:
        if not self._opened:
            self._opened = True
            if self._cat is not None and catalog_readable(self._cat):
                try:
                    self._con = connect_read(self._cat, read_only=True)
                except Exception:
                    logger.warning("citation resolution: warm tier unreadable", exc_info=True)
        return self._con

    def close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            finally:
                self._con = None

    def campaign(self, campaign_id: str) -> tuple[Any, list[Any]] | None:
        """(campaign, member_runs) or None when the campaign cannot be resolved."""
        if campaign_id in self._cache:
            return self._cache[campaign_id]
        resolved: tuple[Any, list[Any]] | None = None
        if self._cat is not None:
            try:
                from bathos.breakdown_gate import fetch_member_runs
                from bathos.campaigns import get_campaign, union_campaign_member_ids

                con = self._connection()
                camp = get_campaign(con, campaign_id, catalog_dir=self._cat)
                if camp is not None:
                    members = union_campaign_member_ids(con, camp.id, self._cat)
                    found = fetch_member_runs(con, members, self._cat, log_mode=is_log_mode(self._cat))
                    runs = [r for r in found.values() if r is not None] if members else []
                    if runs:
                        resolved = (camp, runs)
            except Exception as exc:
                logger.debug("Could not resolve campaign %s for citation check: %s", campaign_id, exc)
        self._cache[campaign_id] = resolved
        return resolved


def _syntactically_valid_citations(cited: list[str]) -> list[str]:
    from bathos.stepback.analysis import parse_citation

    out: list[str] = []
    for c in cited:
        try:
            kind, ref = parse_citation(c)
        except Exception as exc:
            logger.debug("Could not parse citation %r: %s", c, exc)
            continue
        if kind != "unknown" and bool(ref.strip()):
            out.append(c)
    return out


def _resolved_citation_counts(review: Any, resolver: _CampaignEvidenceResolver) -> tuple[int, int, bool]:
    """(distinct resolved citations, syntactically valid citations, verified-live?) for a review."""
    syntactic = _syntactically_valid_citations(list(review.cited_evidence))
    distinct_syntactic = list(dict.fromkeys(c.strip() for c in syntactic))
    ctx = resolver.campaign(review.campaign_id)
    if ctx is None:
        return len(distinct_syntactic), len(distinct_syntactic), False
    camp, runs = ctx
    try:
        from bathos.stepback.analysis import validate_campaign_evidence

        valid, _invalid = validate_campaign_evidence(
            distinct_syntactic, camp, runs, min_citations=0, raise_on_invalid=False
        )
    except Exception as exc:
        logger.debug("Live citation check failed for review %s: %s", review.review_id, exc)
        return len(distinct_syntactic), len(distinct_syntactic), False
    return len(set(valid)), len(distinct_syntactic), True


def signal_stepback_low_evidence_rate(
    project_slug: str, db_path: Path, catalog_dir: Path | None = None
) -> SignalResult:
    """Signal 16: stepback_low_evidence_rate (spec 261027 Section 6.2).

    Flags if > 15% of reviews lack >= 2 valid primary citations when total reviews >= 3.
    Citations are resolved *live* against the review's campaign (member runs, sidecars, claim
    clause, git commits) rather than only parsed, so a citation that no longer resolves
    (citation rot: hidden/deleted runs, a re-pointed claim) counts as missing evidence and is
    reported separately as ``rot``. A review whose campaign cannot be resolved is judged on
    citation syntax alone.
    """
    resolver: _CampaignEvidenceResolver | None = None
    try:
        from bathos.stepback.catalog import list_reviews

        reviews = list_reviews(catalog_dir=catalog_dir)
        proj_reviews = [r for r in reviews if not r.project_slug or r.project_slug == project_slug]
        n_reviews = len(proj_reviews)
        if n_reviews < 3:
            return SignalResult(
                signal="stepback_low_evidence_rate",
                value=0.0,
                level="INFO",
                message=f"Project {project_slug}: insufficient step-back reviews ({n_reviews} < 3)",
            )

        resolver = _CampaignEvidenceResolver(catalog_dir or db_path.parent)
        low_ev_count = 0
        rot_reviews = 0
        rot_citations = 0
        for r in proj_reviews:
            resolved, syntactic, live = _resolved_citation_counts(r, resolver)
            if live and resolved < syntactic:
                rot_reviews += 1
                rot_citations += syntactic - resolved
            if resolved < 2:
                low_ev_count += 1

        rate = low_ev_count / n_reviews
        rot_note = (
            f"; citation rot: {rot_citations} citation(s) in {rot_reviews}/{n_reviews} review(s) "
            "no longer resolve against their campaign"
            if rot_reviews
            else ""
        )
        if rate > 0.15:
            return SignalResult(
                signal="stepback_low_evidence_rate",
                value=rate,
                level="WARNING",
                message=(
                    f"Project {project_slug}: stepback_low_evidence_rate {rate:.1%} > 15% "
                    f"({low_ev_count}/{n_reviews} reviews lack >= 2 valid citations){rot_note}"
                ),
            )
        if rot_reviews:
            return SignalResult(
                signal="stepback_low_evidence_rate",
                value=rate,
                level="WARNING",
                message=(
                    f"Project {project_slug}: stepback citation rot detected — "
                    f"{rot_citations} citation(s) in {rot_reviews}/{n_reviews} review(s) "
                    "no longer resolve against their campaign"
                ),
            )
        return SignalResult(
            signal="stepback_low_evidence_rate",
            value=rate,
            level="OK",
            message=f"Project {project_slug}: stepback_low_evidence_rate nominal ({rate:.1%})",
        )
    except Exception as e:
        return SignalResult(
            signal="stepback_low_evidence_rate",
            value=None,
            level="INFO",
            message=f"error computing stepback_low_evidence_rate: {e}",
        )
    finally:
        if resolver is not None:
            resolver.close()


def _parse_run_time(ts: Any) -> datetime | None:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    if isinstance(ts, str) and ts.strip():
        try:
            parsed = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _runs_since(con: Any, catalog_dir: Path, campaign_id: str, since: datetime) -> int:
    """Count a campaign's member runs recorded after ``since``, warm *and* uncompacted cool tier."""
    try:
        from bathos.campaigns import get_campaign, union_campaign_member_ids

        full_id = campaign_id
        try:
            camp = get_campaign(con, campaign_id, catalog_dir=catalog_dir)
            if camp is not None:
                full_id = camp.id
        except Exception as exc:
            logger.debug("Could not resolve campaign %s prefix: %s", campaign_id, exc)
        members = list(dict.fromkeys(union_campaign_member_ids(con, full_id, catalog_dir)))
        if not members:
            return 0

        stamps: dict[str, datetime] = {}
        if con is not None:
            marks = ", ".join("?" for _ in members)
            for column in ("timestamp", "started_at"):
                try:
                    rows = con.execute(
                        f"SELECT id, {column} FROM runs WHERE id IN ({marks})",  # noqa: S608
                        members,
                    ).fetchall()
                except Exception:
                    continue
                for rid, ts in rows:
                    parsed = _parse_run_time(ts)
                    if parsed is not None:
                        stamps[str(rid)] = parsed
                break
        missing = {rid for rid in members if rid not in stamps}
        if missing:
            from bathos.catalog import read_runs

            for run in read_runs(catalog_dir):
                if run.id in missing:
                    parsed = _parse_run_time(getattr(run, "timestamp", None))
                    if parsed is not None:
                        stamps[run.id] = parsed
        return sum(1 for ts in stamps.values() if ts > since)
    except Exception as exc:
        logger.warning("Failed to count subsequent runs for campaign %s: %s", campaign_id, exc)
        return 0


def signal_stepback_ignored_escalations(
    project_slug: str, db_path: Path, catalog_dir: Path | None = None
) -> SignalResult:
    """Signal 17: stepback_ignored_escalations (spec 261027 Section 6.3).

    Flags if any active Level 2/3 escalation remains open > 7 days or has >= 3 subsequent runs.
    """
    try:
        from bathos.stepback.catalog import list_escalations

        escalations = list_escalations(catalog_dir=catalog_dir)
        # Snoozes do not change a campaign's level; the latest other record per campaign
        # is the one that is open or resolved.
        latest_by_campaign: dict[str, Any] = {}
        for e in sorted((e for e in escalations if e.status != "snoozed"), key=lambda e: e.opened_at or ""):
            latest_by_campaign[e.campaign_id] = e
        # A record with no project_slug is attributed through its campaign's project.
        campaign_projects: dict[str, str] = {}
        target_cat = catalog_dir or db_path.parent
        # Only an open hold can be charged to a project, so only those need the lookup.
        needs_lookup = any(
            not e.project_slug and e.level >= 2 and e.status == "active" for e in latest_by_campaign.values()
        )
        if needs_lookup:
            # list_campaigns unions the warm table with cool JSON, so an uncompacted campaign
            # is still attributed. If the warm tier cannot be opened, the cool tier alone is used.
            from bathos.campaigns import list_campaigns

            lookup = None
            if catalog_readable(target_cat):
                try:
                    lookup = connect_read(target_cat, read_only=True)
                except Exception:
                    logging.getLogger(__name__).warning("campaign lookup: warm tier unreadable", exc_info=True)
            try:
                try:
                    listed = list_campaigns(lookup, catalog_dir=target_cat)
                except Exception:
                    # A warm table that is missing or unreadable must not hide open holds.
                    logging.getLogger(__name__).warning("campaign lookup: warm query failed; cool tier only", exc_info=True)
                    listed = list_campaigns(None, catalog_dir=target_cat)
                campaign_projects = {c.id: c.project_slug or "" for c in listed}
            finally:
                if lookup is not None:
                    lookup.close()
        proj_escs = [
            e
            for e in latest_by_campaign.values()
            if (e.project_slug or campaign_projects.get(e.campaign_id, "")) == project_slug
            and e.level >= 2
            and e.status == "active"
        ]

        if not proj_escs:
            return SignalResult(
                signal="stepback_ignored_escalations",
                value=0.0,
                level="OK",
                message=f"Project {project_slug}: no active Level 2/3 escalations",
            )

        now = datetime.now(UTC)
        ignored_count = 0

        con = None
        target_cat = catalog_dir or db_path.parent
        if catalog_readable(target_cat):
            try:
                con = connect_read(target_cat, read_only=True)
            except Exception:
                con = None

        try:
            for esc in proj_escs:
                opened_dt = datetime.fromisoformat(esc.opened_at.replace("Z", "+00:00"))
                if opened_dt.tzinfo is None:
                    opened_dt = opened_dt.replace(tzinfo=UTC)
                age_days = (now - opened_dt).total_seconds() / 86400.0

                # Warm campaign_runs unioned with uncompacted cool-tier runs: a campaign that
                # has not been compacted must not look like it ignored nothing.
                subsequent_runs = _runs_since(con, target_cat, esc.campaign_id, opened_dt)

                if age_days > 7.0 or subsequent_runs >= 3:
                    ignored_count += 1
        finally:
            if con is not None:
                con.close()

        if ignored_count > 0:
            return SignalResult(
                signal="stepback_ignored_escalations",
                value=float(ignored_count),
                level="WARNING",
                message=(
                    f"Project {project_slug}: stepback_ignored_escalations detected — "
                    f"{ignored_count} active Level 2/3 escalation(s) open > 7d or >= 3 subsequent runs"
                ),
            )
        return SignalResult(
            signal="stepback_ignored_escalations",
            value=0.0,
            level="OK",
            message=f"Project {project_slug}: active escalations within nominal response window",
        )
    except Exception as e:
        return SignalResult(
            signal="stepback_ignored_escalations",
            value=None,
            level="INFO",
            message=f"error computing stepback_ignored_escalations: {e}",
        )


def signal_stepback_turnaround_anomalies(
    project_slug: str, db_path: Path, catalog_dir: Path | None = None  # noqa: ARG001 -- kept for API stability
) -> SignalResult:
    """Signal 18: stepback_turnaround_anomalies (spec 261027 Section 6.4).

    Flags automated agent reviews completed in < 2.0s or with > 500 words and 0 telemetry catalog reads.
    An agent review with no ``dispatched_at`` has no server-minted dispatch ticket (it bypassed
    ``stepback_run``, so its turnaround is unverifiable): it is flagged, never skipped.
    """
    try:
        if os.environ.get("BTH_NO_TELEMETRY") == "1":
            return SignalResult(
                signal="stepback_turnaround_anomalies",
                value=0.0,
                level="INFO",
                message=f"Project {project_slug}: telemetry disabled via BTH_NO_TELEMETRY=1",
            )

        from bathos.stepback.analysis import parse_citation
        from bathos.stepback.catalog import list_reviews

        reviews = list_reviews(catalog_dir=catalog_dir)
        all_agent_reviews = [
            r
            for r in reviews
            if (not r.project_slug or r.project_slug == project_slug) and r.reviewer_kind == "agent"
        ]
        unminted = [r for r in all_agent_reviews if r.dispatched_at is None]
        agent_reviews = [r for r in all_agent_reviews if r.dispatched_at is not None]

        if not all_agent_reviews:
            return SignalResult(
                signal="stepback_turnaround_anomalies",
                value=0.0,
                level="OK",
                message=f"Project {project_slug}: no agent reviews with dispatch timestamps",
            )

        anomaly_count = len(unminted)
        for r in agent_reviews:
            if not r.dispatched_at:
                continue
            t_disp = datetime.fromisoformat(r.dispatched_at.replace("Z", "+00:00"))
            t_creat = datetime.fromisoformat(r.created_at.replace("Z", "+00:00"))
            duration_s = (t_creat - t_disp).total_seconds()

            if duration_s < 2.0:
                anomaly_count += 1
                continue

            word_count = 0
            if r.open_analysis and r.open_analysis.sections:
                word_count = sum(len(text.split()) for text in r.open_analysis.sections.values())
            if word_count > 500:
                valid_cit = 0
                for c in r.cited_evidence:
                    try:
                        kind, ref = parse_citation(c)
                        if kind != "unknown" and bool(ref.strip()):
                            valid_cit += 1
                    except Exception as exc:
                        logger.debug("Could not parse citation %r in turnaround check: %s", c, exc)
                if valid_cit < 2:
                    reads = _count_telemetry_catalog_reads(catalog_dir, t_disp, t_creat)
                    if reads == 0:
                        anomaly_count += 1

        if anomaly_count > 0:
            unminted_note = (
                f"; {len(unminted)} agent review(s) have no server-minted dispatched_at "
                "(unticketed, turnaround unverifiable)"
                if unminted
                else ""
            )
            return SignalResult(
                signal="stepback_turnaround_anomalies",
                value=float(anomaly_count),
                level="WARNING",
                message=(
                    f"Project {project_slug}: stepback_turnaround_anomalies detected — "
                    f"{anomaly_count} automated review(s) completed in < 2.0s or with > 500 words and 0 catalog reads"
                    f"{unminted_note}"
                ),
            )
        return SignalResult(
            signal="stepback_turnaround_anomalies",
            value=0.0,
            level="OK",
            message=f"Project {project_slug}: stepback review turnaround nominal",
        )
    except Exception as e:
        return SignalResult(
            signal="stepback_turnaround_anomalies",
            value=None,
            level="INFO",
            message=f"error computing stepback_turnaround_anomalies: {e}",
        )


def sprint_audit(hours: int = 24) -> dict:
    """Cross-project audit of recent runs and campaigns.

    Queries each registered project's warm DB (read-only, ATTACH).
    Skips projects with incompatible schema versions with a warning.

    Args:
        hours: Lookback window in hours (default 24).

    Returns:
        Dict with 'audit_results' (by project) and 'warnings' list.
    """
    from bathos.config import list_registered_projects

    projects = list_registered_projects()
    parity_replays: dict[tuple[str, ...], str] = {}  # one replay per record in this audit
    audit_results: dict = {}
    warnings: list[str] = []

    for project in projects:
        catalog_dir = Path(project["catalog_dir"])
        db_path = catalog_dir / "bathos.db"

        if not catalog_readable(catalog_dir):
            warnings.append(
                f"Project {project['slug']}: no warm DB found (run bth compact first). Skipping."
            )
            continue

        # Check schema version before querying -- legacy warm tier only. The
        # folded index has no `_schema_meta` table (that's a bathos.db-only
        # concern); once the flag is on, bathos.index's own schema is what's
        # being read, not a per-project drift risk this check exists for.
        if not is_log_mode(catalog_dir):
            try:
                with contextlib.suppress(Exception):  # the read below reports what is wrong
                    ensure_base_tables(catalog_dir)  # parity alone may have created bathos.db
                db_check = connect_read(catalog_dir, read_only=True)
                version_rows = db_check.execute(
                    "SELECT value FROM _schema_meta WHERE key = 'warm_version'"
                ).fetchall()
                db_check.close()

                if version_rows:
                    version = version_rows[0][0]
                    if version != CURRENT_SCHEMA_VERSION:
                        warnings.append(
                            f"Project {project['slug']}: schema version mismatch "
                            f"(has {version!r}, need {CURRENT_SCHEMA_VERSION!r}) — "
                            f"run bth compact first. Skipping."
                        )
                        continue
            except Exception as e:
                warnings.append(f"Project {project['slug']}: failed schema check — {e}. Skipping.")
                continue

        # Safe to query
        try:
            db = connect_read(catalog_dir, read_only=True)
            db.execute("SET TimeZone='UTC'")
            cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()

            rows = db.execute(
                """
                SELECT id, campaign_id, sidecar_mode, outcome, outcome_is_residual, timestamp,
                       agent_mode, metadata, sidecar_path, stage_name
                FROM runs
                WHERE timestamp > ?
                ORDER BY timestamp ASC
            """,
                [cutoff],
            ).fetchall()

            # Group by campaign
            by_campaign: dict[str, list] = {}
            for (
                run_id,
                campaign_id,
                sidecar_mode,
                outcome,
                is_residual,
                ts,
                agent_mode,
                metadata,
                sidecar_path,
                stage_name,
            ) in rows:
                key = campaign_id or "_uncampaigned"
                if key not in by_campaign:
                    by_campaign[key] = []
                by_campaign[key].append(
                    {
                        "run_id": run_id,
                        "sidecar_mode": sidecar_mode,
                        "outcome": outcome,
                        "is_residual": bool(is_residual),
                        "agent_mode": agent_mode or "",
                        "metadata": metadata or "{}",
                        "sidecar_path": sidecar_path or "",
                        "stage_name": stage_name or "",
                    }
                )

            # Compute anomalies and signals
            anomalies: list[str] = []
            signals: dict[str, float | bool] = {}

            # Global signals across all campaigns
            all_outcomes = [r["outcome"] for r in sum(by_campaign.values(), [])]
            all_runs_flat = sum(by_campaign.values(), [])
            total_all = len(all_runs_flat)

            # Signal 1: error_rate
            if total_all > 0:
                error_count = sum(1 for r in all_runs_flat if r["outcome"] == "error")
                signals["error_rate"] = error_count / total_all
            else:
                signals["error_rate"] = 0.0

            # Signal 2 & 3: bypass_explicit and bypass_in_agent_mode
            if total_all > 0:
                # bypass_explicit: sidecar_mode="bypassed" AND agent_mode="" (empty/falsy)
                bypass_explicit_count = sum(
                    1
                    for r in all_runs_flat
                    if r["sidecar_mode"] == "bypassed" and not r.get("agent_mode")
                )
                signals["bypass_explicit"] = bypass_explicit_count / total_all

                # bypass_in_agent_mode: sidecar_mode="bypassed" AND agent_mode non-empty
                agent_mode_runs = [r for r in all_runs_flat if r.get("agent_mode")]
                if agent_mode_runs:
                    bypass_in_agent_count = sum(
                        1 for r in agent_mode_runs if r["sidecar_mode"] == "bypassed"
                    )
                    signals["bypass_in_agent_mode"] = bypass_in_agent_count / len(agent_mode_runs)
                else:
                    signals["bypass_in_agent_mode"] = 0.0
            else:
                signals["bypass_explicit"] = 0.0
                signals["bypass_in_agent_mode"] = 0.0

            # Signal 4: outcome_entropy
            signals["outcome_entropy"] = _compute_outcome_entropy(all_outcomes)

            # Signal 5: unfired_branches
            # Collect all declared outcome labels from available sidecars
            all_declared_outcomes = set()
            for run in all_runs_flat:
                if run.get("sidecar_path"):
                    declared = _load_sidecar_outcomes(run["sidecar_path"])
                    all_declared_outcomes.update(declared)

            if all_declared_outcomes:
                actual_outcomes = set(o for o in all_outcomes if o)
                never_fired = len(all_declared_outcomes - actual_outcomes)
                signals["unfired_branches"] = never_fired / len(all_declared_outcomes)
            else:
                signals["unfired_branches"] = 0.0

            # Signal 6: schema_overflow_rate
            # Counts runs where metadata contains keys NOT declared in result_schema.
            # metadata is the script's primary output channel (runner.py:_read_result_emission);
            # result_schema in the sidecar declares which keys are expected.
            # Any metadata key NOT in result_schema = genuine schema overflow
            # (possible metric substitution — arXiv 2510.21652 AstaBench).
            # Runs without sidecar_path are skipped (no schema to compare against);
            # those are already tracked by bypass_explicit / bypass_in_agent_mode.
            # Denominator is runs_with_sidecar, not total_all.
            if total_all > 0:
                overflow_count = 0
                runs_with_sidecar = 0
                for run in all_runs_flat:
                    sidecar_path_run = run.get("sidecar_path", "")
                    if not sidecar_path_run:
                        continue
                    declared_keys = _load_sidecar_schema_keys(sidecar_path_run)
                    if declared_keys is None:
                        # Sidecar exists but could not be parsed; exclude from denominator
                        # rather than inflating overflow_rate by treating all keys as undeclared.
                        continue
                    runs_with_sidecar += 1
                    try:
                        meta = json.loads(run.get("metadata", "{}") or "{}")
                        undeclared_keys = set(meta.keys()) - declared_keys
                        if undeclared_keys:
                            overflow_count += 1
                    except (json.JSONDecodeError, TypeError):
                        pass
                if runs_with_sidecar > 0:
                    signals["schema_overflow_rate"] = overflow_count / runs_with_sidecar
                else:
                    signals["schema_overflow_rate"] = 0.0
            else:
                signals["schema_overflow_rate"] = 0.0

            # Signal 7: post_hoc_bias_flag
            # Check if worst-outcome label (e.g., "fail" or "error") appears > 10% in first third
            worst_outcome_labels = {"fail", "error"}
            outcomes_present = set(o for o in all_outcomes if o)
            worst_present = worst_outcome_labels & outcomes_present

            signals["post_hoc_bias_flag"] = False
            if worst_present and len(all_outcomes) >= 3:
                worst_label = list(worst_present)[0]
                third = max(1, len(all_outcomes) // 3)
                early_worst_count = sum(1 for i in range(third) if all_outcomes[i] == worst_label)
                if early_worst_count > 0.1 * len(all_outcomes):
                    signals["post_hoc_bias_flag"] = True

            # Signal 8: premature_stopping_rate
            # Fraction of concluded sequential campaigns where final E_n < stopping_threshold.
            # Domain rationale: POPPER (arXiv 2502.09858) — sequential stopping below pre-specified
            # threshold invalidates the anytime-valid guarantee.
            # Calibration-target warning, consistent with threshold ADR
            # (260601_sprint-audit-threshold-rationale.md).
            n_sequential_concluded = 0
            n_premature = 0
            try:
                seq_rows = db.execute(
                    "SELECT id, stopping_threshold FROM campaigns WHERE mode='sequential' AND status='concluded' AND stopping_threshold IS NOT NULL"
                ).fetchall()
                n_sequential_concluded = len(seq_rows)
                from bathos.campaigns import _campaign_threshold_met

                for camp_id, camp_threshold in seq_rows:
                    if not _campaign_threshold_met(db, camp_id, camp_threshold):
                        n_premature += 1
            except Exception as exc:
                logger.debug("Could not compute premature_stopping_rate: %s", exc)
            signals["premature_stopping_rate"] = (
                n_premature / max(n_sequential_concluded, 1) if n_sequential_concluded > 0 else 0.0
            )

            # Signal 9: control_arm_rate
            # Compute via standalone function for atomic SignalResult + testability.
            signal_result = signal_control_arm_rate(project["slug"], db_path)
            signals["control_arm_rate"] = (
                signal_result.value if signal_result.value is not None else 0.0
            )

            # Signal 10: submit_bypass_rate
            # Compute via standalone function for atomic SignalResult + testability.
            signal_result_submit_bypass = signal_submit_bypass_rate(
                project["slug"], db_path, catalog_dir
            )
            signals["submit_bypass_rate"] = (
                signal_result_submit_bypass.value
                if signal_result_submit_bypass.value is not None
                else 0.0
            )

            # Signal 11: differential-staleness — positive_control union_gate clauses reported
            # uncontrolled by differential_confound_check (instrument-sensitivity proof missing,
            # invalid_measurement outcome on the covering run, or dependency-lock drift since
            # the differential ran) on confirmation campaigns (debt #1071). Mirrors Signal 13's
            # confirmation-only scope and try/except-wrapped, non-fatal-on-error shape.
            differential_staleness_count = 0
            project_root = Path(project.get("root", "."))
            try:
                confirmation_with_claims = db.execute(
                    "SELECT name, id, claim_path FROM campaigns "
                    "WHERE mode='confirmation' "
                    "AND claim_path IS NOT NULL AND claim_path != '' "
                    "AND status NOT IN ('abandoned','open')"
                ).fetchall()
                from bathos.claim import differential_confound_check
                from bathos.claim import parse_claim as _parse_claim_s11

                for cname, cid, claim_path_rel in confirmation_with_claims:
                    abs_claim_path = project_root / claim_path_rel
                    if not abs_claim_path.exists():
                        continue  # Signal 13 already flags a missing claim file
                    try:
                        claim = _parse_claim_s11(abs_claim_path)
                    except (FileNotFoundError, ValueError):
                        continue  # Signal 13 already flags an unreadable claim file

                    has_positive_control = any(
                        clause.get("positive_control") is True
                        for clause in claim.union_gate_clauses
                    )
                    if not has_positive_control:
                        continue

                    pc_result = differential_confound_check(db, cid, claim, project_root)
                    uncontrolled = [
                        c for c in pc_result.get("clauses", []) if c.get("status") == "uncontrolled"
                    ]
                    for clause in uncontrolled:
                        differential_staleness_count += 1
                        anomalies.append(
                            f"Confirmation campaign '{cname}' ({cid[:8]}) positive-control "
                            f"clause '{clause.get('label', clause.get('id', '?'))}' is "
                            "uncontrolled — instrument-sensitivity proof missing, invalidated "
                            "by dependency drift, or covering run failed invalid_measurement "
                            "(debt #1071)."
                        )
            except Exception as e:
                warnings.append(f"Project {project['slug']}: Signal 11 check failed — {e}")
            signals["differential_staleness_count"] = differential_staleness_count

            # Signal 12: unregistered claims on confirmation campaigns
            # AC-10: Flag confirmation campaigns without a registered claim
            try:
                unregistered = db.execute(
                    "SELECT name, id FROM campaigns "
                    "WHERE mode='confirmation' AND (claim_path IS NULL OR claim_path='') "
                    "AND status NOT IN ('abandoned','open')"
                ).fetchall()
                for cname, cid in unregistered:
                    anomalies.append(
                        f"Confirmation campaign '{cname}' ({cid[:8]}) has no registered claim — "
                        "Union Gate will not fire at conclude."
                    )
            except Exception:
                # claim_path column absent on pre-v8 catalogs
                logger.debug("Could not query confirmation campaigns claim_path", exc_info=True)

            # Signal 13: uncontrolled reference_parity on confirmation campaigns
            # AC-14: flag confirmation campaigns with a published-method baseline
            # that lacks a controlled literature-parity attestation.
            # (project_root already resolved above, by Signal 11)
            try:
                confirmation_with_claims = db.execute(
                    "SELECT name, id, claim_path FROM campaigns "
                    "WHERE mode='confirmation' "
                    "AND claim_path IS NOT NULL AND claim_path != '' "
                    "AND status NOT IN ('abandoned','open')"
                ).fetchall()
                from bathos.claim import parity_confound_check, parse_claim
                from bathos.parity.cleanroom_claim import claims_independence

                for cname, cid, claim_path_rel in confirmation_with_claims:
                    abs_claim_path = project_root / claim_path_rel
                    if not abs_claim_path.exists():
                        anomalies.append(
                            f"Confirmation campaign '{cname}' ({cid[:8]}) claim file "
                            f"missing at {claim_path_rel} — reference_parity cannot be verified."
                        )
                        continue

                    try:
                        claim = parse_claim(abs_claim_path)
                    except (FileNotFoundError, ValueError) as e:
                        anomalies.append(
                            f"Confirmation campaign '{cname}' ({cid[:8]}) claim file "
                            f"unreadable: {e}"
                        )
                        continue

                    has_reference_parity = any(
                        "reference_parity" in c or claims_independence(c) for c in claim.confounds
                    )
                    if not has_reference_parity:
                        continue

                    parity_result = parity_confound_check(
                        abs_claim_path,
                        db,
                        campaign_id=cid,
                        catalog_dir=catalog_dir,
                        replays=parity_replays,
                    )
                    uncontrolled = [
                        c
                        for c in parity_result.get("confounds", [])
                        if c.get("status") == "uncontrolled"
                    ]
                    for confound in uncontrolled:
                        regime_status = confound.get("regime_status", "")
                        mismatches = confound.get("regime_mismatches") or []
                        regime_detail = ""
                        if regime_status == "scope-differs" and mismatches:
                            regime_detail = f" [regime scope-differs: {'; '.join(mismatches)}]"
                        elif mismatches:
                            regime_detail = f" [{'; '.join(mismatches)}]"
                        elif confound.get("flag_reasons"):
                            regime_detail = f" [{'; '.join(map(str, confound['flag_reasons']))}]"
                        anomalies.append(
                            f"Confirmation campaign '{cname}' ({cid[:8]}) has "
                            f"uncontrolled reference_parity confound "
                            f"'{confound.get('label', confound.get('id', '?'))}'{regime_detail} — "
                            "run `bth campaign attest-parity` or conclude will downgrade."
                        )
            except Exception as e:
                warnings.append(f"Project {project['slug']}: Signal 13 check failed — {e}")

            # Signal 14: unarchived_stale_scripts_count -- sidecars marked stale (prereg's
            # SCRIPT_STALE gate) with no covering archived_items record.
            signal_result_unarchived = signal_unarchived_stale_scripts(
                project_root, catalog_dir, project_slug=project["slug"]
            )
            signals["unarchived_stale_scripts_count"] = (
                signal_result_unarchived.value
                if signal_result_unarchived.value is not None
                else 0.0
            )
            if signal_result_unarchived.level == "WARNING":
                anomalies.append(signal_result_unarchived.message)

            # Signal 15: stepback_unvarying_verdicts
            sig15 = signal_stepback_unvarying_verdicts(project["slug"], db_path, catalog_dir)
            signals["stepback_unvarying_verdicts"] = (
                sig15.value if sig15.value is not None else 0.0
            )
            if sig15.level == "WARNING":
                anomalies.append(sig15.message)

            # Signal 16: stepback_low_evidence_rate
            sig16 = signal_stepback_low_evidence_rate(project["slug"], db_path, catalog_dir)
            signals["stepback_low_evidence_rate"] = (
                sig16.value if sig16.value is not None else 0.0
            )
            if sig16.level == "WARNING":
                anomalies.append(sig16.message)

            # Signal 17: stepback_ignored_escalations
            sig17 = signal_stepback_ignored_escalations(project["slug"], db_path, catalog_dir)
            signals["stepback_ignored_escalations"] = (
                sig17.value if sig17.value is not None else 0.0
            )
            if sig17.level == "WARNING":
                anomalies.append(sig17.message)

            # Signal 18: stepback_turnaround_anomalies
            sig18 = signal_stepback_turnaround_anomalies(project["slug"], db_path, catalog_dir)
            signals["stepback_turnaround_anomalies"] = (
                sig18.value if sig18.value is not None else 0.0
            )
            if sig18.level == "WARNING":
                anomalies.append(sig18.message)

            # Check signal thresholds and add anomalies.
            # All thresholds are CALIBRATION TARGETS (v0.6), not hard gates.
            # See ADR .praxia/docs/decisions/260601_sprint-audit-threshold-rationale.md
            # error_rate > 0.10: >10% error outcomes indicates infrastructure/env problems;
            #   uncalibrated — domain reasoning, no empirical study (spec Item 5)
            if signals["error_rate"] > 0.10:
                anomalies.append(f"Project: error_rate {signals['error_rate']:.1%} > 10%")
            # bypass_explicit > 0.30: arXiv 2509.08713 constraint violation rates (1.3–71.4%);
            #   0.30 is midpoint heuristic, not derived from bypass-rate empirical data
            if signals["bypass_explicit"] > 0.30:
                anomalies.append(f"Project: bypass_explicit {signals['bypass_explicit']:.1%} > 30%")
            # bypass_in_agent_mode > 0.05: tighter than bypass_explicit; agents have zero
            #   incremental cost to include a sidecar, so agent-mode bypass is harder to justify
            #   (ADR 260526_bypass-rate-split, spec D4)
            if signals["bypass_in_agent_mode"] > 0.05:
                anomalies.append(
                    f"Project: bypass_in_agent_mode {signals['bypass_in_agent_mode']:.1%} > 5%"
                )
            # outcome_entropy < 0.5 nats: arXiv 2501.10421 hivemind experiment;
            #   0.5 nats < ln(2)=0.693 nats (balanced 2-outcome); flags label compression
            if signals["outcome_entropy"] < 0.5:
                anomalies.append(
                    f"Project: outcome_entropy {signals['outcome_entropy']:.2f} nats < 0.5"
                )
            # unfired_branches > 0.40: arXiv 2509.08713 revision-agent unfired branches;
            #   >40% unfired suggests hypothesis space not fully tested
            if signals["unfired_branches"] > 0.40:
                anomalies.append(
                    f"Project: unfired_branches {signals['unfired_branches']:.1%} > 40%"
                )
            # schema_overflow_rate > 0.20: arXiv 2510.21652 AstaBench metric misuse;
            #   counts runs where metadata has keys NOT in result_schema (see ADR 260601 bug fix)
            if signals["schema_overflow_rate"] > 0.20:
                anomalies.append(
                    f"Project: schema_overflow_rate {signals['schema_overflow_rate']:.1%} > 20%"
                )
            # post_hoc_bias_flag: arXiv 2510.21652 AstaBench chi2(4,200)=61.99, p<1e-10;
            #   worst-label count in first third > 10% of total flags post-hoc experiment culling
            if signals["post_hoc_bias_flag"]:
                anomalies.append("Project: post_hoc_bias_flag detected")
            # premature_stopping_rate: arXiv 2502.09858 POPPER;
            #   any concluded sequential campaign below threshold invalidates anytime-valid guarantee
            if signals["premature_stopping_rate"] > 0.0:
                anomalies.append(
                    f"Project: premature_stopping_rate {signals['premature_stopping_rate']:.1%} — "
                    f"{n_premature} sequential campaign(s) concluded before reaching stopping_threshold "
                    f"(sequential test validity compromised)"
                )
            # control_arm_rate: AC-5 experimental controls discipline
            #   WARNING when rate==0.0 and validation/production campaigns exist
            if signal_result.level == "WARNING":
                anomalies.append(signal_result.message)

            # submit_bypass_rate: AC-9 submit provenance discipline
            #   WARNING when rate > 5% in validation/production stage
            if signal_result_submit_bypass.level == "WARNING":
                anomalies.append(signal_result_submit_bypass.message)

            # Legacy anomalies per campaign (kept for backward compatibility)
            for campaign_id, runs in by_campaign.items():
                total = len(runs)
                unknown_count = sum(1 for r in runs if r["outcome"] in ("unknown", "", None))
                bypassed_count = sum(1 for r in runs if r["sidecar_mode"] == "bypassed")
                residual_count = sum(1 for r in runs if r["is_residual"])

                if unknown_count > 0:
                    anomalies.append(
                        f"Campaign {campaign_id}: {unknown_count} runs with unknown outcome"
                    )
                if total > 0 and bypassed_count / total > 0.1:
                    anomalies.append(
                        f"Campaign {campaign_id}: {bypassed_count}/{total} bypassed (>{10:.0f}%)"
                    )
                if total > 0 and residual_count / total > 0.1:
                    anomalies.append(
                        f"Campaign {campaign_id}: residual rate {residual_count / total:.1%} > 10%"
                    )

            audit_results[project["slug"]] = {
                "runs": len(rows),
                "campaigns": len(by_campaign),
                "signals": signals,
                "anomalies": anomalies,
            }
            db.close()
        except Exception as e:
            warnings.append(f"Project {project['slug']}: query failed — {e}. Skipping.")

    return {"audit_results": audit_results, "warnings": warnings}
