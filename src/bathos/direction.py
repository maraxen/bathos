"""Direction checks engine: headroom-gate-before-screen, unrun arms, stale campaigns, and avenue circling (#3353).

Provides:
- Atomic cool-tier campaign direction bindings (`<catalog_dir>/stepback/direction/<campaign_id>.json`)
- Intermediate-vs-end-metric headroom verification & N-campaign gate (`check_headroom_before_screen`)
- Deterministic built-but-unrun-arm and stale-open-campaign detection (`scan_unrun_arms_and_stale_campaigns`)
- Avenue closure readiness hook (`check_avenue_closure_readiness`) for `.bth/closures.toml`
- Per-avenue chronological circling rollup (`build_avenue_rollup`, `list_avenue_rollups`)
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import os
import re
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.config import DirectionConfig, default_catalog_dir, load_direction_config
from bathos.errors import (
    DirectionCirclingError,
    DirectionHeadroomGateError,
    DirectionHeadroomInvalidError,
    DirectionHeadroomMissingError,
    DirectionUnresolvedWorkError,
)
from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS
from bathos.telemetry import event

logger = logging.getLogger(__name__)

AVENUE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
_UNBOUNDED_SCAN_LIMIT = 100_000

NON_OUTCOME_BEARING_OUTCOMES: frozenset[str] = (
    frozenset({"", "unknown", "error", "invalid_measurement", "invariant_fail"})
    | EPISTEMIC_OUTCOME_LABELS
)
CLOSED_OR_VOID_AVENUE_STATUSES: frozenset[str] = frozenset(
    {"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}
)
CLOSURE_STRICT_STATUSES: frozenset[str] = frozenset({"CLOSED-MECHANISM", "CLOSED-SCOPED"})

_COMMON_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "tbd", "todo", "none", "n/a", "na", "null", "nil", "unknown", "placeholder", "pending"}
)
_OWNER_PLACEHOLDERS: frozenset[str] = _COMMON_PLACEHOLDERS | frozenset(
    {"agent", "assistant", "llm", "bot", "ai", "claude", "gpt"}
)
_SCOPE_CHANGE_PLACEHOLDERS: frozenset[str] = _COMMON_PLACEHOLDERS | frozenset(
    {"retrying", "retry", "same", "unchanged", "re-run", "rerun"}
)


def is_placeholder_waiver(value: str) -> bool:
    cleaned = " ".join((value or "").strip().lower().split())
    return not cleaned or "${" in value or cleaned in _COMMON_PLACEHOLDERS


def is_placeholder_owner(value: str) -> bool:
    cleaned = " ".join((value or "").strip().lower().split())
    return not cleaned or "${" in value or cleaned in _OWNER_PLACEHOLDERS


def is_placeholder_scope_change(value: str) -> bool:
    cleaned = " ".join((value or "").strip().lower().split())
    return not cleaned or "${" in value or cleaned in _SCOPE_CHANGE_PLACEHOLDERS


def is_placeholder_ack(value: str) -> bool:
    cleaned = " ".join((value or "").strip().lower().split())
    return not cleaned or "${" in value or cleaned in _COMMON_PLACEHOLDERS


def normalize_metric(name: str) -> str:
    return " ".join((name or "").strip().split()).lower()


def normalize_scope_token(val: int | str | None) -> str:
    if val is None:
        return ""
    text = str(val).strip().lower()
    if not text:
        return ""
    text = re.sub(r"[-_\s]+", " ", text)
    return text.strip()


def compute_scope_signature(
    scope_n: int | str | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    target_metric: str = "",
) -> tuple[str, str, str, str]:
    """Return canonical normalized 4-tuple `(n, model, regime, target_metric)`."""
    return (
        normalize_scope_token(scope_n),
        normalize_scope_token(scope_model),
        normalize_scope_token(scope_regime),
        normalize_metric(target_metric),
    )


def _attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=UTC)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            return None
    return None


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def is_outcome_bearing_run(run: Any) -> bool:
    """Return True iff `run` completed cleanly with a real non-error/non-invalid outcome."""
    status = str(_attr_or_key(run, "status", "") or "").lower().strip()
    exit_code = _attr_or_key(run, "exit_code", None)
    outcome = str(_attr_or_key(run, "outcome", "") or "").lower().strip()
    return (
        status == "completed"
        and exit_code == 0
        and outcome not in NON_OUTCOME_BEARING_OUTCOMES
    )


def _resolve_root(workspace_root: Path | str | None = None) -> Path | None:
    if workspace_root is not None and str(workspace_root).strip():
        return Path(workspace_root).expanduser().resolve()
    try:
        from bathos.workspace import resolve_workspace

        return resolve_workspace().fs_root
    except Exception:
        return Path.cwd().resolve()


def _resolve_project_slug(workspace_root: Path | None) -> str:
    if workspace_root is None:
        return ""
    cfg_path = workspace_root / ".bth.toml"
    if not cfg_path.is_file():
        return ""
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    proj = data.get("project")
    if isinstance(proj, dict) and isinstance(proj.get("slug"), str):
        return proj["slug"].strip()
    return ""


def _has_catalog_content(catalog_dir: Path | None) -> bool:
    if catalog_dir is None:
        return False
    cat = Path(catalog_dir)
    if not cat.is_dir():
        return False
    from bathos.index import catalog_readable

    return (
        catalog_readable(cat)
        or (cat / "runs").is_dir()
        or (cat / "campaigns").is_dir()
        or (cat / "stepback" / "direction").is_dir()
        or (cat / "bathos.db").is_file()
    )


# ── Atomic Cool Storage ──────────────────────────────────────────────────────


@dataclass
class DirectionCampaignRecord:
    """Campaign-level direction binding stored at `<catalog_dir>/stepback/direction/<campaign_id>.json`."""

    campaign_id: str
    project_slug: str = ""
    avenue_id: str = ""
    target_metric: str = ""
    metric_role: str = ""
    end_metric: str = ""
    headroom_run_id: str = ""
    headroom_waiver: str = ""
    headroom_waiver_owner: str = ""
    scope: dict[str, Any] = field(default_factory=dict)
    scope_change: str = ""
    is_headroom_campaign: bool = False
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DirectionCampaignRecord:
        raw_scope = data.get("scope")
        scope = dict(raw_scope) if isinstance(raw_scope, dict) else {}
        return cls(
            campaign_id=str(data.get("campaign_id", "")),
            project_slug=str(data.get("project_slug", "")),
            avenue_id=str(data.get("avenue_id", "")),
            target_metric=str(data.get("target_metric", "")),
            metric_role=str(data.get("metric_role", "")),
            end_metric=str(data.get("end_metric", "")),
            headroom_run_id=str(data.get("headroom_run_id", "")),
            headroom_waiver=str(data.get("headroom_waiver", "")),
            headroom_waiver_owner=str(data.get("headroom_waiver_owner", "")),
            scope=scope,
            scope_change=str(data.get("scope_change", "")),
            is_headroom_campaign=bool(data.get("is_headroom_campaign", False)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


def direction_records_dir(catalog_dir: Path | str) -> Path:
    return Path(catalog_dir) / "stepback" / "direction"


def save_direction_record(record: DirectionCampaignRecord, catalog_dir: Path | str) -> Path:
    """Atomically persist a `DirectionCampaignRecord` JSON sidecar."""
    target_dir = direction_records_dir(catalog_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{record.campaign_id}.json"
    now_iso = datetime.now(UTC).isoformat()
    if not record.created_at:
        record.created_at = now_iso
    record.updated_at = now_iso
    payload = json.dumps(record.to_dict(), indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".tmp_dir_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return target


def load_direction_record(
    campaign_id: str, catalog_dir: Path | str | None
) -> DirectionCampaignRecord | None:
    if catalog_dir is None:
        return None
    target = direction_records_dir(catalog_dir) / f"{campaign_id}.json"
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("campaign_id"):
            return DirectionCampaignRecord.from_dict(data)
    except (OSError, json.JSONDecodeError):
        return None
    return None


def list_direction_records(catalog_dir: Path | str | None) -> list[DirectionCampaignRecord]:
    if catalog_dir is None:
        return []
    target_dir = direction_records_dir(catalog_dir)
    if not target_dir.is_dir():
        return []
    out: list[DirectionCampaignRecord] = []
    for path in sorted(target_dir.glob("*.json")):
        if path.name.startswith(".tmp_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("campaign_id"):
                out.append(DirectionCampaignRecord.from_dict(data))
        except (OSError, json.JSONDecodeError):
            continue
    return out


# ── Run Result / Sidecar Inspection & Headroom Verification ──────────────────


def _extract_run_results_dict(run: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for attr in ("output_metadata", "metadata", "results"):
        raw = _attr_or_key(run, attr)
        parsed = _parse_json_dict(raw)
        if parsed:
            merged.update(parsed)
    return merged


def _metric_present_in_results(results: dict[str, Any], metric: str) -> bool:
    """Return True iff `metric` is recorded in parsed results/metadata with a non-None value."""
    norm_target = normalize_metric(metric)
    if not norm_target or not results:
        return False

    def _lookup_dict(d: dict[str, Any], key: str) -> bool:
        if key in d and d[key] is not None:
            return True
        norm_k = normalize_metric(key)
        return any(normalize_metric(str(k)) == norm_k and v is not None for k, v in d.items())

    if _lookup_dict(results, metric):
        return True
    for nested_key in ("metrics", "results", "summary", "eval"):
        sub = results.get(nested_key)
        if isinstance(sub, dict) and _lookup_dict(sub, metric):
            return True
    if "." in metric:
        cur: Any = results
        parts = metric.split(".")
        ok = True
        for part in parts:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur is not None:
            return True
    return False


def _resolve_sidecar_for_run(
    run: Any,
    workspace_root: Path | None = None,
    *,
    db: Any | None = None,
    catalog_dir: Path | None = None,
) -> Any | None:
    """Resolve frozen or live sidecar for a run without raising."""
    from bathos.breakdown_gate import Unresolvable, resolve_run_sidecar
    from bathos.sidecar import Sidecar, SidecarError, parse_sidecar

    if isinstance(run, dict) and isinstance(run.get("sidecar_declaration"), dict):
        with contextlib.suppress(SidecarError):
            return Sidecar.from_declaration(run["sidecar_declaration"])

    ws = workspace_root or Path.cwd()
    log_mode = False
    if catalog_dir is not None:
        with contextlib.suppress(Exception):
            from bathos.runlog.mode import is_log_mode

            log_mode = is_log_mode(catalog_dir)

    with contextlib.suppress(Exception):
        resolved = resolve_run_sidecar(run, ws, db=db, log_mode=log_mode)
        if resolved is not None and not isinstance(resolved, Unresolvable):
            return resolved

    sc_path_raw = str(_attr_or_key(run, "sidecar_path", "") or "").strip()
    if sc_path_raw:
        p = Path(sc_path_raw)
        if not p.is_absolute():
            p = ws / p
        if p.is_file():
            with contextlib.suppress(OSError, SidecarError):
                return parse_sidecar(p)
    return None


def _has_oracle_baseline_provenance(results: dict[str, Any], sidecar: Any | None) -> bool:
    """Check non-trivial oracle-vs-baseline headroom provenance (never `is_headroom_run` alone)."""
    direction = getattr(sidecar, "direction", None) if sidecar is not None else None
    if direction is not None:
        oracle_arm = str(getattr(direction, "headroom_oracle_arm", "") or "").strip()
        base_arm = str(getattr(direction, "headroom_baseline_arm", "") or "").strip()
        if oracle_arm and base_arm and oracle_arm.lower() != base_arm.lower():
            return True

    # Metadata / results provenance checks
    for o_key, b_key in (
        ("headroom_oracle_arm", "headroom_baseline_arm"),
        ("oracle_arm", "baseline_arm"),
    ):
        o_val = str(results.get(o_key, "") or "").strip()
        b_val = str(results.get(b_key, "") or "").strip()
        if o_val and b_val and o_val.lower() != b_val.lower():
            return True

    oracle_keys = ("oracle", "oracle_value", "oracle_score", "oracle_metric")
    baseline_keys = ("baseline", "baseline_value", "baseline_score", "baseline_metric")
    has_oracle_val = any(results.get(k) is not None and not isinstance(results.get(k), bool) for k in oracle_keys)
    has_base_val = any(results.get(k) is not None and not isinstance(results.get(k), bool) for k in baseline_keys)
    if has_oracle_val and has_base_val:
        return True

    for cmp_key in ("oracle_vs_baseline", "headroom_gap", "headroom"):
        val = results.get(cmp_key)
        if val is not None and not isinstance(val, bool):
            if isinstance(val, dict):
                if (val.get("oracle") is not None and val.get("baseline") is not None) or len(val) >= 2:
                    return True
            elif isinstance(val, (int, float)):
                return True

    arms = results.get("arms")
    if isinstance(arms, dict) and len(arms) >= 2:
        norm_keys = {str(k).lower() for k in arms}
        if any("oracle" in k for k in norm_keys) and any("base" in k for k in norm_keys):
            return True

    return False


def verify_headroom_run(
    headroom_run_id: str,
    end_metric: str,
    catalog_dir: Path | str,
    *,
    workspace_root: Path | None = None,
    cool_runs: list[Any] | None = None,
    db: Any | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify a linked headroom run is completed, non-hidden, records `end_metric`, and has oracle-vs-baseline provenance."""
    from bathos.query import AmbiguousRunId, lookup_run
    from bathos.validity import resolve_validity

    rid_raw = (headroom_run_id or "").strip()
    if len(rid_raw) < 8:
        return (
            False,
            f"headroom_run_id {rid_raw!r} must be at least 8 characters (unambiguous run prefix or full UUID)",
            {},
        )

    cat_path = Path(catalog_dir)
    run: Any | None = None
    if db is not None:
        try:
            from bathos.catalog import read_runs
            from bathos.query import AmbiguousRunId, _escape_like, _row_to_run

            rows_by_id: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                cur = db.execute(
                    "SELECT * FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'",
                    [_escape_like(rid_raw)],
                )
                cols = [d[0] for d in cur.description]
                for row in cur.fetchall():
                    r_obj = _row_to_run(row, cols)
                    if r_obj is not None:
                        rows_by_id[r_obj.id] = r_obj
            pool = cool_runs if cool_runs is not None else read_runs(cat_path)
            for cr in pool:
                if cr.id.startswith(rid_raw) and cr.id not in rows_by_id:
                    rows_by_id[cr.id] = cr
            if len(rows_by_id) > 1:
                raise AmbiguousRunId(rid_raw, sorted(rows_by_id))
            if len(rows_by_id) == 1:
                run = next(iter(rows_by_id.values()))
        except AmbiguousRunId as exc:
            return False, str(exc), {}
        except Exception as exc:
            return False, f"failed to resolve headroom_run_id {rid_raw!r}: {exc}", {}
    else:
        try:
            run = lookup_run(rid_raw, cat_path, cool_runs=cool_runs)
        except AmbiguousRunId as exc:
            return False, str(exc), {}
        except Exception as exc:
            return False, f"failed to resolve headroom_run_id {rid_raw!r}: {exc}", {}

    if run is None:
        return False, f"headroom_run_id {rid_raw!r} was not found in catalog {cat_path}", {}

    status = str(getattr(run, "status", "") or "").lower().strip()
    exit_code = getattr(run, "exit_code", None)
    outcome = str(getattr(run, "outcome", "") or "").lower().strip()
    if status != "completed" or exit_code != 0 or outcome in NON_OUTCOME_BEARING_OUTCOMES:
        return (
            False,
            f"headroom_run_id {run.id[:8]} is not a clean completed outcome-bearing run "
            f"(status={status!r}, exit_code={exit_code!r}, outcome={outcome!r})",
            {},
        )

    try:
        v_map = resolve_validity([run.id], cat_path, db=db, workspace_root=workspace_root)
        v = v_map.get(run.id)
        if v is not None and v.is_hidden:
            return (
                False,
                f"headroom_run_id {run.id[:8]} is hidden ({v.state}: {v.reason})",
                {},
            )
    except Exception as exc:
        logger.debug("Could not resolve validity for headroom_run_id %s: %s", run.id, exc)

    results = _extract_run_results_dict(run)
    if not _metric_present_in_results(results, end_metric):
        return (
            False,
            f"headroom_run_id {run.id[:8]} does not record end_metric {end_metric!r} in parsed results/metadata",
            {},
        )

    sidecar = _resolve_sidecar_for_run(
        run, workspace_root=workspace_root, db=db, catalog_dir=cat_path
    )
    if not _has_oracle_baseline_provenance(results, sidecar):
        return (
            False,
            f"headroom_run_id {run.id[:8]} lacks oracle-vs-baseline headroom provenance "
            "(declare headroom_oracle_arm + headroom_baseline_arm or oracle/baseline comparison fields)",
            {},
        )

    return True, "", {"run_id": run.id, "outcome": run.outcome, "end_metric": end_metric}


# ── Campaign Direction Inference & Headroom Gate ─────────────────────────────


def _load_all_project_campaigns(
    project_slug: str,
    catalog_dir: Path | None,
    db: Any | None = None,
) -> list[Any]:
    from bathos.campaigns import connect_catalog_db, list_campaigns, read_cool_campaigns

    if catalog_dir is None and db is None:
        return []
    owns_db = False
    con = db
    if con is None and catalog_dir is not None:
        with contextlib.suppress(Exception):
            con = connect_catalog_db(Path(catalog_dir), read_only=True)
            owns_db = con is not None
    try:
        if con is not None:
            try:
                return list_campaigns(
                    con,
                    project_slug=project_slug or None,
                    catalog_dir=Path(catalog_dir) if catalog_dir is not None else None,
                )
            except Exception as exc:
                logger.debug("Warm list_campaigns failed for project %r: %s", project_slug, exc)
        if catalog_dir is not None:
            cool = read_cool_campaigns(Path(catalog_dir))
            if project_slug:
                return [c for c in cool if c.project_slug == project_slug]
            return cool
        return []
    finally:
        if owns_db and con is not None:
            con.close()


def _campaign_member_runs(
    campaign_id: str,
    catalog_dir: Path | None,
    db: Any | None = None,
) -> list[Any]:
    from bathos.campaigns import connect_catalog_db, union_campaign_member_ids
    from bathos.stepback.engine import member_runs_chronological

    if catalog_dir is None and db is None:
        return []
    owns_db = False
    con = db
    if con is None and catalog_dir is not None:
        with contextlib.suppress(Exception):
            con = connect_catalog_db(Path(catalog_dir), read_only=True)
            owns_db = con is not None
    try:
        cat_path = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
        members = union_campaign_member_ids(con, campaign_id, cat_path)
        if not members:
            return []
        return member_runs_chronological(con, members, cat_path)
    except Exception:
        return []
    finally:
        if owns_db and con is not None:
            con.close()


def infer_campaign_direction(
    campaign: Any,
    catalog_dir: Path | None = None,
    *,
    workspace_root: Path | None = None,
    db: Any | None = None,
    member_runs: list[Any] | None = None,
) -> DirectionCampaignRecord:
    """Resolve `DirectionCampaignRecord` for `campaign`, inferring missing fields from member runs' sidecars."""
    cid = str(_attr_or_key(campaign, "id", "") or _attr_or_key(campaign, "campaign_id", "") or "")
    slug = str(_attr_or_key(campaign, "project_slug", "") or "")
    started_at = str(_attr_or_key(campaign, "started_at", "") or _attr_or_key(campaign, "created_at", "") or "")

    rec = load_direction_record(cid, catalog_dir) if (cid and catalog_dir is not None) else None
    if rec is None:
        rec = DirectionCampaignRecord(
            campaign_id=cid,
            project_slug=slug,
            created_at=started_at,
        )

    runs = member_runs
    if runs is None and cid and (catalog_dir is not None or db is not None):
        runs = _campaign_member_runs(cid, catalog_dir, db=db)

    if runs:
        for run in reversed(runs):
            sc = _resolve_sidecar_for_run(
                run, workspace_root=workspace_root, db=db, catalog_dir=catalog_dir
            )
            direction = getattr(sc, "direction", None) if sc is not None else None
            if direction is None:
                continue
            if not rec.avenue_id and getattr(direction, "avenue_id", ""):
                rec.avenue_id = str(direction.avenue_id)
            if not rec.target_metric and getattr(direction, "target_metric", ""):
                rec.target_metric = str(direction.target_metric)
            if not rec.metric_role and getattr(direction, "metric_role", ""):
                rec.metric_role = str(direction.metric_role)
            if not rec.end_metric and getattr(direction, "end_metric", ""):
                rec.end_metric = str(direction.end_metric)
            if not rec.headroom_run_id and getattr(direction, "headroom_run_id", ""):
                rec.headroom_run_id = str(direction.headroom_run_id)
            if not rec.headroom_waiver and getattr(direction, "headroom_waiver", ""):
                rec.headroom_waiver = str(direction.headroom_waiver)
            if not rec.headroom_waiver_owner and getattr(direction, "headroom_waiver_owner", ""):
                rec.headroom_waiver_owner = str(direction.headroom_waiver_owner)
            if not rec.scope:
                s_dict: dict[str, Any] = {}
                if getattr(direction, "scope_n", None) is not None:
                    s_dict["n"] = direction.scope_n
                if getattr(direction, "scope_model", ""):
                    s_dict["model"] = direction.scope_model
                if getattr(direction, "scope_regime", ""):
                    s_dict["regime"] = direction.scope_regime
                if s_dict:
                    rec.scope = s_dict
            if not rec.scope_change and getattr(direction, "scope_change", ""):
                rec.scope_change = str(direction.scope_change)
            if getattr(direction, "is_headroom_run", False):
                rec.is_headroom_campaign = True
            if rec.target_metric and rec.metric_role and rec.avenue_id:
                break

    if isinstance(campaign, dict):
        for k in (
            "avenue_id",
            "target_metric",
            "metric_role",
            "end_metric",
            "headroom_run_id",
            "headroom_waiver",
            "headroom_waiver_owner",
            "scope_change",
        ):
            if not getattr(rec, k) and campaign.get(k):
                setattr(rec, k, str(campaign[k]))
        if not rec.scope and isinstance(campaign.get("scope"), dict):
            rec.scope = dict(campaign["scope"])

    return rec


def _campaign_all_runs_hidden(
    campaign: Any,
    catalog_dir: Path | None,
    *,
    db: Any | None = None,
    workspace_root: Path | None = None,
) -> bool:
    if catalog_dir is None:
        return False
    outcome_label = str(_attr_or_key(campaign, "outcome_label", "") or "").lower().strip()
    if outcome_label not in ("void", "superseded"):
        return False
    cid = str(_attr_or_key(campaign, "id", "") or "")
    runs = _campaign_member_runs(cid, catalog_dir, db=db) if cid else []
    if not runs:
        return outcome_label == "void"
    try:
        from bathos.validity import resolve_validity

        v_map = resolve_validity([r.id for r in runs], catalog_dir, db=db, workspace_root=workspace_root)
        return all(v_map.get(r.id) is not None and v_map[r.id].is_hidden for r in runs)
    except Exception:
        return False


def _has_independent_stepback_headroom_clearance(
    project_slug: str,
    target_metric: str,
    prior_campaign_ids: list[str],
    catalog_dir: Path | None,
    *,
    threshold_ts: datetime | None = None,
) -> bool:
    """Return True if an independent StepBackReview clears the headroom gap after N was reached."""
    if catalog_dir is None or not Path(catalog_dir).is_dir():
        return False
    try:
        from bathos.stepback.catalog import list_reviews

        reviews = list_reviews(catalog_dir=Path(catalog_dir))
    except Exception:
        return False

    prior_set = set(prior_campaign_ids)
    norm_metric = normalize_metric(target_metric)
    for rev in reviews:
        if rev.campaign_id not in prior_set and not (
            project_slug and getattr(rev, "project_slug", "") == project_slug
        ):
            continue
        if not (getattr(rev, "reviewer_id", "") or "").strip():
            continue
        if threshold_ts is not None:
            rev_dt = _parse_iso_utc(getattr(rev, "created_at", None))
            if rev_dt is not None and rev_dt < threshold_ts:
                continue
        rec_val = str(getattr(rev, "recommendation", "") or "").upper().strip()
        rev_blob = json.dumps(asdict(rev), default=str).lower()
        explicit_clear = "cleared_for_headroom" in rev_blob
        if explicit_clear:
            return True
        if rec_val == "CONTINUE" and (
            rev.campaign_id in prior_set or (norm_metric and norm_metric in rev_blob)
        ):
            return True
    return False


def count_unanchored_intermediate_campaigns(
    project_slug: str,
    target_metric: str,
    catalog_dir: Path | str | None,
    *,
    workspace_root: Path | None = None,
    db: Any | None = None,
    exclude_campaign_id: str | None = None,
) -> dict[str, Any]:
    """Count unanchored `metric_role == 'intermediate'` campaigns sharing `(project_slug, target_metric)`."""
    norm_target = normalize_metric(target_metric)
    if not norm_target or catalog_dir is None:
        return {"count": 0, "campaign_ids": [], "campaign_names": [], "campaigns": [], "latest_ts": None}

    cat_path = Path(catalog_dir)
    if not _has_catalog_content(cat_path) and db is None:
        return {"count": 0, "campaign_ids": [], "campaign_names": [], "campaigns": [], "latest_ts": None}

    campaigns = _load_all_project_campaigns(project_slug, cat_path, db=db)
    by_id: dict[str, Any] = {str(c.id): c for c in campaigns}
    for rec in list_direction_records(cat_path):
        if (
            rec.campaign_id
            and rec.campaign_id not in by_id
            and (not project_slug or not rec.project_slug or rec.project_slug == project_slug)
        ):
            by_id[rec.campaign_id] = {
                    "id": rec.campaign_id,
                    "name": rec.campaign_id[:8],
                    "project_slug": rec.project_slug,
                    "started_at": rec.created_at,
                    "status": "open",
                    "outcome_label": "",
                }

    unanchored: list[dict[str, Any]] = []
    for cid, camp in by_id.items():
        if exclude_campaign_id and cid == exclude_campaign_id:
            continue
        if _campaign_all_runs_hidden(camp, cat_path, db=db, workspace_root=workspace_root):
            continue
        dir_rec = infer_campaign_direction(camp, cat_path, workspace_root=workspace_root, db=db)
        if normalize_metric(dir_rec.target_metric) != norm_target:
            continue
        if dir_rec.metric_role != "intermediate":
            continue

        anchored = False
        if dir_rec.headroom_run_id and dir_rec.end_metric:
            ok, _reason, _info = verify_headroom_run(
                dir_rec.headroom_run_id,
                dir_rec.end_metric,
                cat_path,
                workspace_root=workspace_root,
                db=db,
            )
            anchored = ok

        if not anchored:
            started_at = str(_attr_or_key(camp, "started_at", "") or dir_rec.created_at or "")
            unanchored.append(
                {
                    "campaign_id": cid,
                    "name": str(_attr_or_key(camp, "name", "") or cid[:8]),
                    "started_at": started_at,
                    "end_metric": dir_rec.end_metric,
                    "headroom_waiver": dir_rec.headroom_waiver,
                    "headroom_waiver_owner": dir_rec.headroom_waiver_owner,
                    "headroom_run_id": dir_rec.headroom_run_id,
                }
            )

    unanchored.sort(key=lambda item: item.get("started_at", ""))
    latest_ts: datetime | None = None
    if unanchored:
        latest_ts = _parse_iso_utc(unanchored[-1].get("started_at"))

    return {
        "count": len(unanchored),
        "campaign_ids": [u["campaign_id"] for u in unanchored],
        "campaign_names": [u["name"] for u in unanchored],
        "campaigns": unanchored,
        "latest_ts": latest_ts,
    }


def _any_intermediate_campaigns_exist(
    project_slug: str,
    target_metric: str,
    catalog_dir: Path | None,
    *,
    workspace_root: Path | None = None,
    db: Any | None = None,
    exclude_campaign_id: str | None = None,
) -> dict[str, Any]:
    return count_unanchored_intermediate_campaigns(
        project_slug,
        target_metric,
        catalog_dir,
        workspace_root=workspace_root,
        db=db,
        exclude_campaign_id=exclude_campaign_id,
    )


def check_headroom_before_screen(
    *,
    project_slug: str,
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    catalog_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
    db: Any | None = None,
    exclude_campaign_id: str | None = None,
    strict: bool | None = None,
    cfg: DirectionConfig | None = None,
) -> dict[str, Any]:
    """Validate and enforce headroom-gate-before-screen rules.

    Raises:
        DirectionHeadroomMissingError: intermediate role missing end_metric or run/waiver.
        DirectionHeadroomInvalidError: linked headroom_run_id fails verification.
        DirectionHeadroomGateError: unanchored intermediate count >= N without clearance.
    """
    ws_root = _resolve_root(workspace_root)
    d_cfg = cfg if cfg is not None else load_direction_config(ws_root)
    cat_path = Path(catalog_dir) if catalog_dir is not None else None

    role = (metric_role or "").strip()
    t_metric = (target_metric or "").strip()
    e_metric = (end_metric or "").strip()
    hr_id = (headroom_run_id or "").strip()
    waiver = (headroom_waiver or "").strip()
    owner = (headroom_waiver_owner or "").strip()
    strict_gate = d_cfg.strict_headroom_gate if strict is None else strict

    warnings: list[str] = []

    if role == "intermediate":
        if not t_metric:
            raise DirectionHeadroomMissingError(
                "Intermediate-metric campaign/sidecar must declare a non-empty target_metric",
                target_metric=t_metric,
                end_metric=e_metric,
            )
        if not e_metric:
            raise DirectionHeadroomMissingError(
                f"Intermediate-metric screen on {t_metric!r} must declare a downstream end_metric",
                target_metric=t_metric,
                end_metric=e_metric,
            )
        if normalize_metric(e_metric) == normalize_metric(t_metric):
            raise DirectionHeadroomMissingError(
                f"end_metric ({e_metric!r}) must differ from intermediate target_metric ({t_metric!r})",
                target_metric=t_metric,
                end_metric=e_metric,
            )

        if hr_id:
            if cat_path is not None:
                ok, reason, _info = verify_headroom_run(
                    hr_id, e_metric, cat_path, workspace_root=ws_root, db=db
                )
                if not ok:
                    raise DirectionHeadroomInvalidError(
                        reason, headroom_run_id=hr_id, end_metric=e_metric
                    )
            return {
                "ok": True,
                "anchored": True,
                "warnings": warnings,
                "unanchored_count": 0,
                "limit_n": d_cfg.headroom_intermediate_limit_n,
            }

        # No headroom_run_id: require valid non-placeholder waiver AND owner
        if is_placeholder_waiver(waiver):
            raise DirectionHeadroomMissingError(
                f"Intermediate-metric screen on {t_metric!r} (end_metric={e_metric!r}) requires "
                "either headroom_run_id or a non-placeholder headroom_waiver",
                target_metric=t_metric,
                end_metric=e_metric,
            )
        if is_placeholder_owner(owner):
            raise DirectionHeadroomMissingError(
                f"Waived intermediate-metric screen on {t_metric!r} requires a non-placeholder "
                "human/PI headroom_waiver_owner (got placeholder or empty)",
                target_metric=t_metric,
                end_metric=e_metric,
            )

        prior = count_unanchored_intermediate_campaigns(
            project_slug,
            t_metric,
            cat_path,
            workspace_root=ws_root,
            db=db,
            exclude_campaign_id=exclude_campaign_id,
        )
        unanchored_count = prior["count"]
        warnings.append(
            f"Waived headroom check for intermediate metric {t_metric!r} -> end_metric {e_metric!r} "
            f"(owner={owner!r}; prior unanchored count={unanchored_count}/{d_cfg.headroom_intermediate_limit_n})"
        )

        if unanchored_count >= d_cfg.headroom_intermediate_limit_n:
            cleared = _has_independent_stepback_headroom_clearance(
                project_slug,
                t_metric,
                prior["campaign_ids"],
                cat_path,
                threshold_ts=prior["latest_ts"],
            )
            if not cleared and strict_gate:
                prior_desc = ", ".join(
                    f"{cid[:8]}({cname})"
                    for cid, cname in zip(prior["campaign_ids"], prior["campaign_names"], strict=False)
                )
                raise DirectionHeadroomGateError(
                    f"Headroom gate blocked: target_metric={t_metric!r} (end_metric={e_metric!r}) "
                    f"already has {unanchored_count} unanchored intermediate campaign(s) "
                    f"(limit N={d_cfg.headroom_intermediate_limit_n}): [{prior_desc}]. "
                    "Link a valid oracle-vs-baseline headroom_run_id or complete an independent step-back review.",
                    target_metric=t_metric,
                    end_metric=e_metric,
                    unanchored_count=unanchored_count,
                    limit_n=d_cfg.headroom_intermediate_limit_n,
                    prior_campaign_ids=prior["campaign_ids"],
                )
        return {
            "ok": True,
            "anchored": False,
            "waived": True,
            "warnings": warnings,
            "unanchored_count": unanchored_count,
            "limit_n": d_cfg.headroom_intermediate_limit_n,
        }

    # Non-intermediate / omitted metric_role: check evasion if target_metric matches existing intermediate screens
    if role == "" and t_metric and not hr_id and cat_path is not None:
        prior = count_unanchored_intermediate_campaigns(
            project_slug,
            t_metric,
            cat_path,
            workspace_root=ws_root,
            db=db,
            exclude_campaign_id=exclude_campaign_id,
        )
        if prior["count"] >= d_cfg.headroom_intermediate_limit_n:
            cleared = _has_independent_stepback_headroom_clearance(
                project_slug,
                t_metric,
                prior["campaign_ids"],
                cat_path,
                threshold_ts=prior["latest_ts"],
            )
            if not cleared and strict_gate:
                prior_desc = ", ".join(
                    f"{cid[:8]}({cname})"
                    for cid, cname in zip(prior["campaign_ids"], prior["campaign_names"], strict=False)
                )
                raise DirectionHeadroomGateError(
                    f"Headroom gate blocked: target_metric={t_metric!r} is an established intermediate metric "
                    f"with {prior['count']} unanchored campaign(s) (limit N={d_cfg.headroom_intermediate_limit_n}): "
                    f"[{prior_desc}]. Omitting metric_role cannot bypass the headroom gate; link a valid "
                    "headroom_run_id or target metric_role='end'.",
                    target_metric=t_metric,
                    end_metric=e_metric,
                    unanchored_count=prior["count"],
                    limit_n=d_cfg.headroom_intermediate_limit_n,
                    prior_campaign_ids=prior["campaign_ids"],
                )

    if hr_id and e_metric and cat_path is not None:
        ok, reason, _info = verify_headroom_run(
            hr_id, e_metric, cat_path, workspace_root=ws_root, db=db
        )
        if not ok:
            raise DirectionHeadroomInvalidError(reason, headroom_run_id=hr_id, end_metric=e_metric)

    return {
        "ok": True,
        "anchored": bool(hr_id) or role == "end",
        "warnings": warnings,
        "unanchored_count": 0,
        "limit_n": d_cfg.headroom_intermediate_limit_n,
    }


# ── Built-But-Unrun-Arm & Stale-Open-Campaign Scanner ────────────────────────


@dataclass
class UnrunArmFinding:
    arm_id: str
    sidecar_path: str
    script_path: str
    avenue_id: str = ""
    source: str = "sidecar"
    target_metric: str = ""
    question_slug: str = ""
    claim_path: str = ""
    total_runs: int = 0
    crash_or_aborted_runs: int = 0
    outcome_bearing_runs: int = 0
    scope_match: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StaleOpenCampaignFinding:
    campaign_id: str
    name: str
    started_at: str
    open_age_days: float
    idle_days: float
    run_count: int
    avenue_id: str = ""
    target_metric: str = ""
    claim_path: str = ""
    parent_campaign_id: str = ""
    reasons: list[str] = field(default_factory=list)
    scope_match: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_excluded_arm_path(rel_posix: str, ignore_globs: tuple[str, ...]) -> bool:
    parts = rel_posix.split("/")
    if any(p in ("debug", "scratch") for p in parts):
        return True
    name = parts[-1] if parts else rel_posix
    for pat in ignore_globs:
        if fnmatch.fnmatchcase(rel_posix, pat) or fnmatch.fnmatchcase(name, pat):
            return True
    return False


def _resolve_companion_script_rel(sidecar_path: Path, project_root: Path) -> str:
    stem = sidecar_path.name
    if stem.endswith(".bth.toml"):
        stem = stem[: -len(".bth.toml")]
    for ext in (".py", ".sh", ".slurm", ".rs", ".R"):
        candidate = sidecar_path.parent / f"{stem}{ext}"
        if candidate.is_file():
            with contextlib.suppress(ValueError):
                return candidate.relative_to(project_root).as_posix()
    with contextlib.suppress(ValueError):
        return (sidecar_path.parent / f"{stem}.py").relative_to(project_root).as_posix()
    return f"{stem}.py"


def _normalize_rel_path(raw_path: str, project_root: Path) -> str:
    text = (raw_path or "").strip()
    if not text:
        return ""
    p = Path(text)
    if p.is_absolute():
        with contextlib.suppress(ValueError):
            return p.resolve().relative_to(project_root.resolve()).as_posix()
        return p.as_posix()
    return Path(text).as_posix().lstrip("./")


def _extract_run_script_rel_paths(run: Any, project_root: Path) -> set[str]:
    paths: set[str] = set()
    argv = _attr_or_key(run, "argv") or []
    if isinstance(argv, (list, tuple)):
        for token in argv:
            if isinstance(token, str) and token.endswith((".py", ".sh", ".slurm", ".R")):
                paths.add(_normalize_rel_path(token, project_root))
    cmd = str(_attr_or_key(run, "command", "") or "")
    for token in cmd.split():
        if token.endswith((".py", ".sh", ".slurm", ".R")):
            paths.add(_normalize_rel_path(token, project_root))
    return {p for p in paths if p}


def _load_non_hidden_project_runs(
    project_slug: str,
    catalog_dir: Path | None,
    *,
    db: Any | None = None,
    workspace_root: Path | None = None,
    cool_runs: list[Any] | None = None,
) -> list[Any]:
    if catalog_dir is None or not _has_catalog_content(catalog_dir):
        return []
    cat_path = Path(catalog_dir)
    from bathos.query import _row_to_run, list_runs
    from bathos.validity import resolve_validity

    by_id: dict[str, Any] = {}
    if db is not None:
        with contextlib.suppress(Exception):
            sql = "SELECT * FROM runs"
            params: list[Any] = []
            if project_slug:
                sql += " WHERE project_slug = ?"
                params.append(project_slug)
            sql += f" LIMIT {_UNBOUNDED_SCAN_LIMIT}"
            cur = db.execute(sql, params)
            cols = [d[0] for d in cur.description]
            for row in cur.fetchall():
                r_obj = _row_to_run(row, cols)
                if r_obj is not None:
                    by_id[r_obj.id] = r_obj
    else:
        with contextlib.suppress(Exception):
            for r in list_runs(
                cat_path,
                project=project_slug or None,
                limit=_UNBOUNDED_SCAN_LIMIT,
                include_superseded=True,
            ):
                by_id[r.id] = r
    pool = cool_runs
    if pool is None:
        from bathos.runlog.mode import is_log_mode

        # Log mode: index.db already holds folded runs; skip legacy Parquet glob.
        if is_log_mode(cat_path):
            pool = []
        else:
            from bathos.catalog import read_runs

            with contextlib.suppress(Exception):
                pool = read_runs(cat_path)
    if pool:
        with contextlib.suppress(Exception):
            for r in pool:
                if project_slug and r.project_slug != project_slug:
                    continue
                by_id.setdefault(r.id, r)

    runs = list(by_id.values())
    if not runs:
        return []

    try:
        v_map = resolve_validity([r.id for r in runs], cat_path, db=db, workspace_root=workspace_root)
        return [r for r in runs if not (v_map.get(r.id) and v_map[r.id].is_hidden)]
    except Exception:
        return runs


def _run_matches_arm(
    run: Any,
    arm: dict[str, Any],
    project_root: Path,
) -> bool:
    tags = set(_attr_or_key(run, "tags") or [])
    meta = _extract_run_results_dict(run)
    arm_id = arm["arm_id"]
    explicit_arm_id = arm.get("explicit_arm_id", False)

    # Check metadata / tags arm_id
    meta_arm = str(meta.get("arm_id") or "").strip()
    if not meta_arm and isinstance(meta.get("direction"), dict):
        meta_arm = str(meta["direction"].get("arm_id") or "").strip()
    if arm_id and (
        f"arm_id:{arm_id}" in tags
        or meta_arm == arm_id
        or str(_attr_or_key(run, "component_id", "") or "") == arm_id
        or ((explicit_arm_id or arm["source"] == "claim_matrix") and arm_id in tags)
    ):
        return True

    if arm["source"] == "claim_matrix":
        return False

    # Sidecar-backed arm matching (NEVER bare script stem across subdirectories)
    rel_sc = arm["sidecar_path"]
    run_sc = _normalize_rel_path(str(_attr_or_key(run, "sidecar_path", "") or ""), project_root)
    if run_sc and run_sc == rel_sc:
        return True

    # Only fall back to sidecar_sha256 when the run didn't record a different sidecar_path
    sc_sha = arm.get("sidecar_sha256", "")
    run_sc_sha = str(_attr_or_key(run, "sidecar_sha256", "") or "")
    if (not run_sc or run_sc == rel_sc) and sc_sha and run_sc_sha and run_sc_sha == sc_sha:
        return True

    rel_script = arm["script_path"]
    return bool(rel_script and rel_script in _extract_run_script_rel_paths(run, project_root))


def _discover_built_arms(
    project_root: Path,
    cfg: DirectionConfig,
) -> list[dict[str, Any]]:
    from bathos.claim import parse_claim
    from bathos.linter import iter_project_sidecars
    from bathos.sidecar import SidecarError, SidecarKind, parse_sidecar

    arms: list[dict[str, Any]] = []
    seen_arm_ids: set[str] = set()

    if project_root.is_dir():
        for sc_path in iter_project_sidecars(project_root):
            try:
                rel_sc = sc_path.relative_to(project_root).as_posix()
            except ValueError:
                continue
            if rel_sc == ".bth.toml" or rel_sc.endswith(".bth.lock.toml"):
                continue
            if _is_excluded_arm_path(rel_sc, cfg.ignore_arm_globs):
                continue
            try:
                sc = parse_sidecar(sc_path)
            except (SidecarError, OSError):
                continue
            if sc.kind not in (
                SidecarKind.EXPERIMENT,
                SidecarKind.BENCHMARK,
                SidecarKind.VALIDATION,
            ):
                continue
            if sc.status is not None and (
                sc.status.stale or bool((sc.status.superseded_by or "").strip())
            ):
                continue

            direction = sc.direction
            explicit_arm = direction.arm_id if direction is not None else ""
            arm_id = explicit_arm or rel_sc.removesuffix(".bth.toml")
            script_rel = _resolve_companion_script_rel(sc_path, project_root)
            seen_arm_ids.add(arm_id)
            arms.append(
                {
                    "arm_id": arm_id,
                    "explicit_arm_id": bool(explicit_arm),
                    "sidecar_path": rel_sc,
                    "script_path": script_rel,
                    "sidecar_sha256": sc.source_sha256,
                    "avenue_id": direction.avenue_id if direction is not None else "",
                    "target_metric": (
                        direction.target_metric
                        if direction is not None and direction.target_metric
                        else sc.metric
                    ),
                    "question_slug": sc.question_slug,
                    "claim_path": "",
                    "source": "sidecar",
                }
            )

        # Claim formulation.matrix[*].arm entries
        claims_dir = project_root / ".bth" / "claims"
        if claims_dir.is_dir():
            for claim_file in sorted(claims_dir.glob("*.toml")):
                try:
                    claim = parse_claim(claim_file)
                except Exception:
                    continue
                try:
                    rel_claim = claim_file.relative_to(project_root).as_posix()
                except ValueError:
                    rel_claim = str(claim_file)
                form = getattr(claim, "formulation", None) or {}
                matrix = form.get("matrix") if isinstance(form, dict) else None
                if not isinstance(matrix, list):
                    continue
                claim_avenue = str(form.get("avenue_id", "") or "")
                claim_metric = str(form.get("target_metric", "") or "")
                for row in matrix:
                    if not isinstance(row, dict):
                        continue
                    arm_name = str(row.get("arm", "") or "").strip()
                    if not arm_name or arm_name in seen_arm_ids:
                        continue
                    seen_arm_ids.add(arm_name)
                    arms.append(
                        {
                            "arm_id": arm_name,
                            "explicit_arm_id": True,
                            "sidecar_path": "",
                            "script_path": "",
                            "sidecar_sha256": "",
                            "avenue_id": str(row.get("avenue_id", "") or claim_avenue),
                            "target_metric": str(row.get("target_metric", "") or claim_metric),
                            "question_slug": "",
                            "claim_path": rel_claim,
                            "source": "claim_matrix",
                        }
                    )

    return arms


def scan_unrun_arms_and_stale_campaigns(
    project_root: Path | str | None,
    catalog_dir: Path | str | None,
    *,
    project_slug: str | None = None,
    avenue_id: str | None = None,
    campaign_id: str | None = None,
    now_dt: datetime | None = None,
    db: Any | None = None,
    cfg: DirectionConfig | None = None,
) -> dict[str, Any]:
    """Scan for built-but-unrun arms and stale open sibling campaigns, partitioned by avenue scope."""
    ws_root = _resolve_root(project_root) or Path.cwd().resolve()
    d_cfg = cfg if cfg is not None else load_direction_config(ws_root)
    cat_path = Path(catalog_dir) if catalog_dir is not None else None
    now = now_dt or datetime.now(UTC)

    eff_slug = (project_slug or "").strip() or _resolve_project_slug(ws_root)

    # Resolve target campaign metadata if campaign_id provided
    target_camp: Any | None = None
    target_dir_rec: DirectionCampaignRecord | None = None
    if campaign_id and (cat_path is not None or db is not None):
        from bathos.campaigns import connect_catalog_db, get_campaign

        owns_db = False
        con = db
        if con is None and cat_path is not None and _has_catalog_content(cat_path):
            with contextlib.suppress(Exception):
                con = connect_catalog_db(cat_path, read_only=True)
                owns_db = con is not None
        try:
            with contextlib.suppress(Exception):
                target_camp = get_campaign(con, campaign_id, catalog_dir=cat_path)
        finally:
            if owns_db and con is not None:
                con.close()
        if target_camp is not None:
            if not eff_slug:
                eff_slug = target_camp.project_slug or ""
            target_dir_rec = infer_campaign_direction(
                target_camp, cat_path, workspace_root=ws_root, db=db
            )

    target_avenue = (avenue_id or "").strip() or (
        target_dir_rec.avenue_id if target_dir_rec is not None else ""
    )
    target_claim_path = str(getattr(target_camp, "claim_path", "") or "") if target_camp else ""
    target_parent_id = (
        str(getattr(target_camp, "parent_campaign_id", "") or "") if target_camp else ""
    )
    target_metric = target_dir_rec.target_metric if target_dir_rec is not None else ""
    target_question = str(getattr(target_camp, "question", "") or "") if target_camp else ""
    target_camp_id = str(getattr(target_camp, "id", "") or campaign_id or "")

    # Load runs and built arms
    ws_slug = _resolve_project_slug(ws_root)
    implicit_root = project_root is None and not os.environ.get("BTH_WORKSPACE_ROOT")
    same_project_root = not (implicit_root and eff_slug and ws_slug and ws_slug != eff_slug)
    runs = _load_non_hidden_project_runs(
        eff_slug, cat_path, db=db, workspace_root=ws_root if same_project_root else None
    )
    built_arms = _discover_built_arms(ws_root, d_cfg) if same_project_root else []

    # Load open campaigns for stale sibling check (only when catalog exists and slug or avenue is scoped)
    open_campaigns: list[Any] = []
    if cat_path is not None and _has_catalog_content(cat_path) and (eff_slug or target_avenue):
        all_camps = _load_all_project_campaigns(eff_slug, cat_path, db=db)
        open_campaigns = [c for c in all_camps if getattr(c, "status", "") == "open"]

    # Determine whether the project uses avenue partitioning at all
    has_avenue_partitioning = bool(target_avenue) or any(
        bool(a.get("avenue_id")) for a in built_arms
    )
    if not has_avenue_partitioning and open_campaigns:
        for oc in open_campaigns:
            oc_rec = infer_campaign_direction(oc, cat_path, workspace_root=ws_root, db=db)
            if oc_rec.avenue_id:
                has_avenue_partitioning = True
                break

    def _matches_target_scope(
        *,
        item_avenue: str,
        item_claim_path: str,
        item_metric: str,
        item_question_slug: str = "",
        item_campaign_id: str = "",
        item_parent_id: str = "",
    ) -> bool:
        if target_avenue:
            if item_avenue == target_avenue:
                return True
            if target_claim_path and item_claim_path and item_claim_path == target_claim_path:
                return True
            if target_parent_id and item_campaign_id and item_campaign_id == target_parent_id:
                return True
            return bool(target_camp_id and item_parent_id and item_parent_id == target_camp_id)

        # No target avenue_id: avoid bypassing via omitted avenue_id
        if item_avenue:
            # Item explicitly belongs to a named avenue while target has none: only match via claim/lineage/metric
            if target_claim_path and item_claim_path == target_claim_path:
                return True
            if target_parent_id and item_campaign_id == target_parent_id:
                return True
            if target_camp_id and item_parent_id == target_camp_id:
                return True
            return bool(
                target_metric
                and item_metric
                and normalize_metric(item_metric) == normalize_metric(target_metric)
            )

        if target_claim_path and item_claim_path == target_claim_path:
            return True
        if target_parent_id and item_campaign_id == target_parent_id:
            return True
        if target_camp_id and item_parent_id == target_camp_id:
            return True
        if target_metric and item_metric:
            return normalize_metric(item_metric) == normalize_metric(target_metric)
        if (
            target_question
            and item_question_slug
            and (
                item_question_slug.lower() in target_question.lower()
                or target_question.lower() in item_question_slug.lower()
            )
        ):
            return True
        if not has_avenue_partitioning:
            return True
        # Un-avenued target & un-avenued item when project has no avenue match: still include if no specific metric filter excludes it
        return not target_metric

    unrun_findings: list[UnrunArmFinding] = []
    for arm in built_arms:
        matched_runs = [r for r in runs if _run_matches_arm(r, arm, ws_root)]
        outcome_bearing = sum(1 for r in matched_runs if is_outcome_bearing_run(r))
        if outcome_bearing > 0:
            continue
        scope_ok = _matches_target_scope(
            item_avenue=arm["avenue_id"],
            item_claim_path=arm["claim_path"],
            item_metric=arm["target_metric"],
            item_question_slug=arm["question_slug"],
        )
        unrun_findings.append(
            UnrunArmFinding(
                arm_id=arm["arm_id"],
                sidecar_path=arm["sidecar_path"],
                script_path=arm["script_path"],
                avenue_id=arm["avenue_id"],
                source=arm["source"],
                target_metric=arm["target_metric"],
                question_slug=arm["question_slug"],
                claim_path=arm["claim_path"],
                total_runs=len(matched_runs),
                crash_or_aborted_runs=len(matched_runs),
                outcome_bearing_runs=0,
                scope_match=scope_ok,
            )
        )

    runs_by_id = {r.id: r for r in runs}
    stale_findings: list[StaleOpenCampaignFinding] = []
    for oc in open_campaigns:
        if target_camp_id and oc.id == target_camp_id:
            continue
        oc_rec = infer_campaign_direction(oc, cat_path, workspace_root=ws_root, db=db)
        started_dt = _parse_iso_utc(getattr(oc, "started_at", None)) or now
        open_age_days = max(0.0, (now - started_dt).total_seconds() / 86400.0)

        mem_runs = _campaign_member_runs(oc.id, cat_path, db=db)
        # Also include any runs matching campaign_id from our run scan
        seen_mids = {getattr(r, "id", "") for r in mem_runs}
        for r in runs_by_id.values():
            if getattr(r, "campaign_id", "") == oc.id and r.id not in seen_mids:
                mem_runs.append(r)

        latest_run_dt: datetime | None = None
        for r in mem_runs:
            ts = _parse_iso_utc(_attr_or_key(r, "timestamp") or _attr_or_key(r, "created_at"))
            if ts is not None and (latest_run_dt is None or ts > latest_run_dt):
                latest_run_dt = ts
        idle_ref = latest_run_dt or started_dt
        idle_days = max(0.0, (now - idle_ref).total_seconds() / 86400.0)

        reasons: list[str] = []
        if open_age_days >= d_cfg.max_open_days:
            reasons.append("max_open_days_exceeded")
        if idle_days >= d_cfg.stale_idle_days:
            reasons.append("stale_idle_days_exceeded")
        if not reasons:
            continue

        scope_ok = _matches_target_scope(
            item_avenue=oc_rec.avenue_id,
            item_claim_path=str(getattr(oc, "claim_path", "") or ""),
            item_metric=oc_rec.target_metric,
            item_campaign_id=oc.id,
            item_parent_id=str(getattr(oc, "parent_campaign_id", "") or ""),
        )
        stale_findings.append(
            StaleOpenCampaignFinding(
                campaign_id=oc.id,
                name=oc.name,
                started_at=oc.started_at,
                open_age_days=round(open_age_days, 2),
                idle_days=round(idle_days, 2),
                run_count=len(mem_runs),
                avenue_id=oc_rec.avenue_id,
                target_metric=oc_rec.target_metric,
                claim_path=str(getattr(oc, "claim_path", "") or ""),
                parent_campaign_id=str(getattr(oc, "parent_campaign_id", "") or ""),
                reasons=reasons,
                scope_match=scope_ok,
            )
        )

    avenue_scoped_arms = [f.to_dict() for f in unrun_findings if f.scope_match]
    project_wide_arms = [f.to_dict() for f in unrun_findings]
    avenue_scoped_stale = [f.to_dict() for f in stale_findings if f.scope_match]
    project_wide_stale = [f.to_dict() for f in stale_findings]

    return {
        "project_slug": eff_slug,
        "avenue_id": target_avenue,
        "campaign_id": target_camp_id,
        "unrun_arms": avenue_scoped_arms,
        "stale_open_campaigns": avenue_scoped_stale,
        "avenue_scoped": {
            "unrun_arms": avenue_scoped_arms,
            "stale_open_campaigns": avenue_scoped_stale,
        },
        "project_wide": {
            "unrun_arms": project_wide_arms,
            "stale_open_campaigns": project_wide_stale,
        },
        "thresholds": {
            "max_open_days": d_cfg.max_open_days,
            "stale_idle_days": d_cfg.stale_idle_days,
        },
    }


def check_avenue_closure_readiness(
    workspace_root: Path | str | None,
    catalog_dir: Path | str | None,
    avenue_id: str,
    target_status: str,
    *,
    ack_unresolved: str = "",
    strict: bool | None = None,
    db: Any | None = None,
) -> dict[str, Any]:
    """Verify no avenue-scoped unrun built arms or stale open campaigns block closing an avenue.

    Defaults `strict=True` when `target_status in {"CLOSED-MECHANISM", "CLOSED-SCOPED"}`,
    even when underlying runs used `exploration` mode.
    """
    status_clean = (target_status or "").strip()
    ws_root = _resolve_root(workspace_root)
    cat_path = Path(catalog_dir) if catalog_dir is not None else None
    d_cfg = load_direction_config(ws_root)

    is_strict = (
        (status_clean in CLOSURE_STRICT_STATUSES or d_cfg.strict_negative_conclude)
        if strict is None
        else strict
    )

    if status_clean not in CLOSURE_STRICT_STATUSES and not is_strict:
        return {"ok": True, "warnings": [], "unrun_arms": [], "stale_open_campaigns": []}

    scan = scan_unrun_arms_and_stale_campaigns(
        ws_root,
        cat_path,
        avenue_id=avenue_id,
        db=db,
        cfg=d_cfg,
    )
    unrun = scan["avenue_scoped"]["unrun_arms"]
    stale = scan["avenue_scoped"]["stale_open_campaigns"]

    if not unrun and not stale:
        return {"ok": True, "warnings": [], "unrun_arms": [], "stale_open_campaigns": []}

    warnings = _format_unresolved_warnings(unrun, stale)
    ack_clean = (ack_unresolved or "").strip()
    if ack_clean:
        if is_placeholder_ack(ack_clean):
            raise DirectionUnresolvedWorkError(
                f"Placeholder ack_unresolved rationale {ack_clean!r} rejected while closing avenue "
                f"{avenue_id!r} as {status_clean}: {'; '.join(warnings)}",
                unrun_arms=unrun,
                stale_open_campaigns=stale,
                avenue_id=avenue_id,
            )
        with contextlib.suppress(Exception):
            event(
                "direction.unresolved_acknowledged",
                avenue_id=avenue_id,
                target_status=status_clean,
                rationale=ack_clean,
                unrun_count=len(unrun),
                stale_count=len(stale),
            )
        return {
            "ok": True,
            "acknowledged": True,
            "rationale": ack_clean,
            "warnings": warnings,
            "unrun_arms": unrun,
            "stale_open_campaigns": stale,
        }

    with contextlib.suppress(Exception):
        event(
            "direction.negative_gate_triggered",
            avenue_id=avenue_id,
            target_status=status_clean,
            unrun_count=len(unrun),
            stale_count=len(stale),
        )

    if is_strict:
        raise DirectionUnresolvedWorkError(
            f"Cannot close avenue {avenue_id!r} as {status_clean} with unresolved work: "
            f"{'; '.join(warnings)}. Run/archive them or supply a non-placeholder ack_unresolved rationale.",
            unrun_arms=unrun,
            stale_open_campaigns=stale,
            avenue_id=avenue_id,
        )

    return {
        "ok": True,
        "warnings": warnings,
        "unrun_arms": unrun,
        "stale_open_campaigns": stale,
    }


def _format_unresolved_warnings(
    unrun: list[dict[str, Any]],
    stale: list[dict[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    if unrun:
        names = ", ".join(a.get("sidecar_path") or a.get("arm_id", "?") for a in unrun[:5])
        warnings.append(f"{len(unrun)} built-but-unrun arm(s): {names}")
    if stale:
        names = ", ".join(
            f"{s.get('campaign_id', '')[:8]}({s.get('name', '?')}, idle={s.get('idle_days', 0)}d)"
            for s in stale[:5]
        )
        warnings.append(f"{len(stale)} stale open sibling campaign(s): {names}")
    return warnings


# ── Per-Avenue Circling Rollup ───────────────────────────────────────────────


def _read_closures_records(project_root: Path) -> list[dict[str, Any]]:
    closures_path = project_root / ".bth" / "closures.toml"
    if not closures_path.is_file():
        return []

    try:
        from bathos.closures import parse_closures_file

        recs = parse_closures_file(closures_path)
        return [r.to_dict() for r in recs]
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("parse_closures_file failed for %s; falling back to tomllib: %s", closures_path, exc)

    try:
        raw = tomllib.loads(closures_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    avenues = raw.get("avenues")
    if not isinstance(avenues, list):
        return []
    out: list[dict[str, Any]] = []
    for item in avenues:
        if isinstance(item, dict) and item.get("id"):
            out.append(dict(item))
    return out


def _collect_avenue_reviews(
    campaign_ids: set[str],
    catalog_dir: Path | None,
) -> list[dict[str, Any]]:
    if catalog_dir is None or not Path(catalog_dir).is_dir():
        return []
    try:
        from bathos.stepback.catalog import list_reviews

        reviews = list_reviews(catalog_dir=Path(catalog_dir))
    except Exception:
        return []
    matched: list[dict[str, Any]] = []
    for rev in reviews:
        if rev.campaign_id not in campaign_ids:
            continue
        if not (getattr(rev, "reviewer_id", "") or "").strip():
            continue
        rec_val = str(getattr(rev, "recommendation", "") or "").upper().strip()
        blob = json.dumps(asdict(rev), default=str).lower()
        clears = rec_val in ("CONTINUE", "PIVOT") or "cleared_for_circling" in blob
        if clears:
            matched.append(
                {
                    "review_id": rev.review_id,
                    "campaign_id": rev.campaign_id,
                    "recommendation": rec_val,
                    "created_at": str(getattr(rev, "created_at", "") or ""),
                    "dt": _parse_iso_utc(getattr(rev, "created_at", None)),
                }
            )
    matched.sort(key=lambda r: r["created_at"])
    return matched


def _is_episode_cleared_by_review(
    ep_dt: datetime | None,
    reviews: list[dict[str, Any]],
    *,
    prev_dt: datetime | None = None,
) -> bool:
    if not reviews:
        return False
    anchor = prev_dt if prev_dt is not None else ep_dt
    if anchor is None:
        return True
    return any(r["dt"] is not None and r["dt"] >= anchor for r in reviews)


def _closure_scope_tuple(rec: dict[str, Any]) -> tuple[str, str, str]:
    scope = rec.get("scope") or {}
    if not isinstance(scope, dict):
        return ("", "", "")
    return (
        normalize_scope_token(scope.get("n")),
        normalize_scope_token(scope.get("model")),
        normalize_scope_token(scope.get("regime")),
    )


def build_avenue_rollup(
    avenue_id: str,
    project_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    *,
    db: Any | None = None,
    now_dt: datetime | None = None,
    cfg: DirectionConfig | None = None,
) -> dict[str, Any]:
    """Build chronological circling & health rollup for `avenue_id`."""
    aid = (avenue_id or "").strip()
    ws_root = _resolve_root(project_root) or Path.cwd().resolve()
    d_cfg = cfg if cfg is not None else load_direction_config(ws_root)
    cat_path = Path(catalog_dir) if catalog_dir is not None else None
    slug = _resolve_project_slug(ws_root)

    closures_list = _read_closures_records(ws_root)
    closures_by_id = {str(r.get("id", "")): r for r in closures_list if r.get("id")}
    closure_rec = closures_by_id.get(aid)

    # Collect direction records & campaigns linked to `avenue_id`
    dir_records = {r.campaign_id: r for r in list_direction_records(cat_path)}
    all_camps = _load_all_project_campaigns(slug, cat_path, db=db)
    camp_by_id = {c.id: c for c in all_camps}

    linked_campaign_ids: set[str] = set()
    camp_dir_map: dict[str, DirectionCampaignRecord] = {}
    for cid, camp in camp_by_id.items():
        drec = infer_campaign_direction(camp, cat_path, workspace_root=ws_root, db=db)
        camp_dir_map[cid] = drec
        if drec.avenue_id == aid:
            linked_campaign_ids.add(cid)
    for cid, drec in dir_records.items():
        if drec.avenue_id == aid:
            linked_campaign_ids.add(cid)
            camp_dir_map.setdefault(cid, drec)

    # Inherit via parent_campaign_id / campaign_edges
    changed = True
    while changed:
        changed = False
        for cid, camp in camp_by_id.items():
            if cid not in linked_campaign_ids and getattr(camp, "parent_campaign_id", None) in linked_campaign_ids:
                linked_campaign_ids.add(cid)
                changed = True
        if cat_path is not None and _has_catalog_content(cat_path):
            with contextlib.suppress(Exception):
                from bathos.campaign_edges import get_campaign_parents

                for cid in list(camp_by_id):
                    if cid in linked_campaign_ids:
                        continue
                    parents = get_campaign_parents(db, cid, catalog_dir=cat_path)
                    if any(p in linked_campaign_ids for p in parents):
                        linked_campaign_ids.add(cid)
                        changed = True

    # Sort linked campaigns chronologically
    linked_campaigns: list[dict[str, Any]] = []
    for cid in linked_campaign_ids:
        camp = camp_by_id.get(cid)
        drec = camp_dir_map.get(cid) or load_direction_record(cid, cat_path)
        started_at = str(getattr(camp, "started_at", "") or (drec.created_at if drec else "") or "")
        concluded_at = str(getattr(camp, "concluded_at", "") or "")
        status = str(getattr(camp, "status", "open") or "open")
        outcome_label = str(getattr(camp, "outcome_label", "") or "")
        scope = (drec.scope if drec else {}) or {}
        target_metric = drec.target_metric if drec else ""
        scope_sig = compute_scope_signature(
            scope.get("n"),
            str(scope.get("model", "") or ""),
            str(scope.get("regime", "") or ""),
            target_metric,
        )
        linked_campaigns.append(
            {
                "campaign_id": cid,
                "name": str(getattr(camp, "name", "") or cid[:8]),
                "mode": str(getattr(camp, "mode", "exploration") or "exploration"),
                "status": status,
                "started_at": started_at,
                "concluded_at": concluded_at,
                "outcome_label": outcome_label,
                "target_metric": target_metric,
                "metric_role": drec.metric_role if drec else "",
                "end_metric": drec.end_metric if drec else "",
                "headroom_run_id": drec.headroom_run_id if drec else "",
                "scope": scope,
                "scope_change": drec.scope_change if drec else "",
                "scope_signature": list(scope_sig),
                "_sig_tuple": scope_sig,
                "_started_dt": _parse_iso_utc(started_at),
            }
        )
    linked_campaigns.sort(key=lambda c: c["started_at"])

    # Runs summary (tracking non-hidden vs hidden runs)
    all_runs = _load_non_hidden_project_runs(slug, cat_path, db=db, workspace_root=ws_root)
    avenue_run_ids: set[str] = set()
    raw_avenue_runs: list[Any] = []
    for cid in linked_campaign_ids:
        for r in _campaign_member_runs(cid, cat_path, db=db):
            if r.id not in avenue_run_ids:
                avenue_run_ids.add(r.id)
                raw_avenue_runs.append(r)
    for r in all_runs:
        if r.id in avenue_run_ids:
            continue
        if getattr(r, "campaign_id", "") in linked_campaign_ids:
            avenue_run_ids.add(r.id)
            raw_avenue_runs.append(r)
            continue
        sc = _resolve_sidecar_for_run(r, workspace_root=ws_root, db=db, catalog_dir=cat_path)
        if sc is not None and getattr(sc, "direction", None) is not None and sc.direction.avenue_id == aid:
            avenue_run_ids.add(r.id)
            raw_avenue_runs.append(r)

    hidden_run_ids: set[str] = set()
    if raw_avenue_runs and cat_path is not None and _has_catalog_content(cat_path):
        with contextlib.suppress(Exception):
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                [r.id for r in raw_avenue_runs], cat_path, db=db, workspace_root=ws_root
            )
            hidden_run_ids = {rid for rid, v in v_map.items() if v.is_hidden}

    avenue_runs = [r for r in raw_avenue_runs if r.id not in hidden_run_ids]
    outcome_counts: dict[str, int] = {}
    total_duration_s = 0.0
    for r in avenue_runs:
        out_lbl = str(_attr_or_key(r, "outcome", "") or "unknown")
        outcome_counts[out_lbl] = outcome_counts.get(out_lbl, 0) + 1
        total_duration_s += float(_attr_or_key(r, "duration_s", 0.0) or 0.0)

    # Scan unrun arms & stale open campaigns scoped to avenue
    scan = scan_unrun_arms_and_stale_campaigns(
        ws_root,
        cat_path,
        project_slug=slug,
        avenue_id=aid,
        now_dt=now_dt,
        db=db,
        cfg=d_cfg,
    )

    # Collect independent step-back clearances
    reviews = _collect_avenue_reviews(linked_campaign_ids, cat_path)

    # Chronological circling episodes
    from bathos.claim import is_negative_outcome

    episodes: list[dict[str, Any]] = []
    closure_episode_timestamps: list[datetime] = []

    # (a) Closure register reopen transitions (both `history` on the record and `supersedes` chain)
    if closure_rec is not None:
        # Check supersedes chain first
        cur = closure_rec
        visited_ids: set[str] = set()
        chain: list[dict[str, Any]] = []
        while cur is not None and str(cur.get("id", "")) not in visited_ids:
            visited_ids.add(str(cur.get("id", "")))
            chain.append(cur)
            sup = str(cur.get("supersedes", "") or "").strip()
            cur = closures_by_id.get(sup) if sup else None
        chain.reverse()
        for prev_rec, next_rec in zip(chain, chain[1:], strict=False):
            if str(prev_rec.get("status", "")) in CLOSED_OR_VOID_AVENUE_STATUSES:
                prev_scope = _closure_scope_tuple(prev_rec)
                next_scope = _closure_scope_tuple(next_rec)
                ts_str = str(next_rec.get("created_at", "") or next_rec.get("updated_at", "") or "")
                ts_dt = _parse_iso_utc(ts_str)
                scope_changed = prev_scope != next_scope
                cleared = _is_episode_cleared_by_review(ts_dt, reviews)
                counted = (not scope_changed) and (not cleared)
                if ts_dt is not None:
                    closure_episode_timestamps.append(ts_dt)
                episodes.append(
                    {
                        "source": "closure_supersedes",
                        "ts": ts_str,
                        "from_status": prev_rec.get("status", ""),
                        "to_status": next_rec.get("status", ""),
                        "reason": next_rec.get("reopen_reason", ""),
                        "scope_changed": scope_changed,
                        "cleared_by_stepback": cleared,
                        "counted": counted,
                    }
                )

        # History transitions on closure_rec itself
        history = closure_rec.get("history") or []
        prev_camp_sig: tuple[str, str, str, str] | None = None
        for idx_h, h in enumerate(history):
            if not isinstance(h, dict):
                continue
            from_st = str(h.get("from_status", "") or "")
            to_st = str(h.get("to_status", "") or "")
            if from_st not in CLOSED_OR_VOID_AVENUE_STATUSES:
                continue
            ts_str = str(h.get("ts", "") or "")
            ts_dt = _parse_iso_utc(ts_str)
            # Check if a campaign started right around or after this transition with a structured scope delta
            scope_changed = False
            if linked_campaigns and ts_dt is not None:
                # Find campaign immediately before and after ts_dt
                before = [c for c in linked_campaigns if c["_started_dt"] and c["_started_dt"] <= ts_dt]
                after = [c for c in linked_campaigns if c["_started_dt"] and c["_started_dt"] >= ts_dt]
                if before and after and before[-1]["_sig_tuple"] != after[0]["_sig_tuple"]:
                    scope_changed = True
            elif len(chain) >= 2 and idx_h == 0 and _closure_scope_tuple(chain[-2]) != _closure_scope_tuple(chain[-1]):
                scope_changed = True
            # Also check if closure scope itself differs from prior known campaign scope
            if not scope_changed and prev_camp_sig is not None:
                cur_cl_sig = _closure_scope_tuple(closure_rec)
                if cur_cl_sig != prev_camp_sig[:3] and any(cur_cl_sig):
                    scope_changed = True

            cleared = _is_episode_cleared_by_review(ts_dt, reviews)
            if ts_dt is not None:
                closure_episode_timestamps.append(ts_dt)
            episodes.append(
                {
                    "source": "closure_transition",
                    "ts": ts_str,
                    "from_status": from_st,
                    "to_status": to_st,
                    "reason": str(h.get("reason", "") or ""),
                    "scope_changed": scope_changed,
                    "cleared_by_stepback": cleared,
                    "counted": (not scope_changed) and (not cleared),
                }
            )

    # (b) Sequential campaign restarts after concluded/negative campaigns
    last_concluded_camp: dict[str, Any] | None = None
    for camp in linked_campaigns:
        if last_concluded_camp is not None:
            prev_sig = last_concluded_camp["_sig_tuple"]
            cur_sig = camp["_sig_tuple"]
            # If closure record provides structured scope and campaign had none, check closure scope
            scope_changed = prev_sig != cur_sig
            camp_dt = camp["_started_dt"]

            # Deduplicate with a closure transition that occurred between last_concluded_camp and camp
            prev_end_dt = _parse_iso_utc(
                last_concluded_camp.get("concluded_at") or last_concluded_camp.get("started_at")
            )
            already_covered_by_closure = False
            if camp_dt is not None and closure_episode_timestamps:
                for cl_dt in closure_episode_timestamps:
                    if (prev_end_dt is None or cl_dt >= prev_end_dt) and abs(
                        (camp_dt - cl_dt).total_seconds()
                    ) <= 86400.0:
                        already_covered_by_closure = True
                        break

            if not already_covered_by_closure:
                cleared = _is_episode_cleared_by_review(camp_dt, reviews, prev_dt=prev_end_dt)
                episodes.append(
                    {
                        "source": "campaign_restart",
                        "ts": camp["started_at"],
                        "prior_campaign_id": last_concluded_camp["campaign_id"],
                        "campaign_id": camp["campaign_id"],
                        "prior_outcome": last_concluded_camp["outcome_label"],
                        "scope_change": camp["scope_change"],
                        "scope_changed": scope_changed,
                        "cleared_by_stepback": cleared,
                        "counted": (not scope_changed) and (not cleared),
                    }
                )

        if camp["status"] == "concluded" or is_negative_outcome(camp["outcome_label"]):
            last_concluded_camp = camp

    # Count un-scoped, non-cleared episodes (if a later independent StepBackReview occurred
    # after ALL episodes so far, reset the active count to episodes after that review).
    reopen_without_scope_change_count = sum(1 for ep in episodes if ep.get("counted"))
    circling_detected = reopen_without_scope_change_count >= d_cfg.circling_reopen_limit_k

    # Strip internal keys from campaigns payload
    clean_campaigns = [
        {k: v for k, v in c.items() if not k.startswith("_")}
        for c in linked_campaigns
    ]

    latest_scope_sig = (
        linked_campaigns[-1]["_sig_tuple"]
        if linked_campaigns
        else (
            (*_closure_scope_tuple(closure_rec), "")
            if closure_rec is not None
            else ("", "", "", "")
        )
    )

    diag = ""
    if circling_detected:
        diag = (
            f"Avenue {aid!r} reopened {reopen_without_scope_change_count} time(s) without a structured "
            f"scope delta or independent step-back clearance (limit K={d_cfg.circling_reopen_limit_k})."
        )

    return {
        "avenue_id": aid,
        "project_slug": slug,
        "closure_record": closure_rec,
        "campaigns": clean_campaigns,
        "runs_summary": {
            "total_runs": len(avenue_runs),
            "non_hidden_runs": len(avenue_runs),
            "hidden_runs": len(hidden_run_ids),
            "outcome_counts": outcome_counts,
            "duration_s": round(total_duration_s, 2),
        },
        "unrun_arms": scan["avenue_scoped"]["unrun_arms"],
        "stale_open_campaigns": scan["avenue_scoped"]["stale_open_campaigns"],
        "reopen_without_scope_change_count": reopen_without_scope_change_count,
        "circling_reopen_limit_k": d_cfg.circling_reopen_limit_k,
        "circling_detected": circling_detected,
        "circling_diagnostic": diag,
        "episodes": episodes,
        "latest_scope_signature": list(latest_scope_sig),
        "stepback_clearances": [
            {k: v for k, v in r.items() if k != "dt"} for r in reviews
        ],
    }


def list_avenue_rollups(
    project_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    *,
    db: Any | None = None,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Discover all known avenues across `.bth/closures.toml`, direction bindings, and sidecars, and roll up each."""
    ws_root = _resolve_root(project_root) or Path.cwd().resolve()
    cat_path = Path(catalog_dir) if catalog_dir is not None else None
    d_cfg = load_direction_config(ws_root)
    slug = _resolve_project_slug(ws_root)

    avenue_ids: set[str] = set()
    for rec in _read_closures_records(ws_root):
        if rec.get("id"):
            avenue_ids.add(str(rec["id"]))
    for drec in list_direction_records(cat_path):
        if drec.avenue_id:
            avenue_ids.add(drec.avenue_id)
    for camp in _load_all_project_campaigns(slug, cat_path, db=db):
        drec = infer_campaign_direction(camp, cat_path, workspace_root=ws_root, db=db)
        if drec.avenue_id:
            avenue_ids.add(drec.avenue_id)
    for arm in _discover_built_arms(ws_root, d_cfg):
        if arm.get("avenue_id"):
            avenue_ids.add(str(arm["avenue_id"]))

    return [
        build_avenue_rollup(
            aid,
            project_root=ws_root,
            catalog_dir=cat_path,
            db=db,
            now_dt=now_dt,
            cfg=d_cfg,
        )
        for aid in sorted(avenue_ids)
    ]


def check_avenue_circling_before_create(
    *,
    avenue_id: str,
    mode: str,
    target_metric: str = "",
    scope_n: int | str | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    project_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    strict: bool | None = None,
) -> dict[str, Any]:
    """Enforce circling gate and placeholder `scope_change` guard at `create_campaign`."""
    sc_change = (scope_change or "").strip()
    if sc_change and is_placeholder_scope_change(sc_change):
        raise DirectionCirclingError(
            f"Placeholder scope_change {sc_change!r} rejected; specify an actual structured scope delta "
            "or leave scope_change empty when not re-entering an avenue.",
            avenue_id=avenue_id,
        )

    aid = (avenue_id or "").strip()
    if not aid:
        return {"ok": True, "circling_detected": False}

    ws_root = _resolve_root(project_root) or Path.cwd().resolve()
    d_cfg = load_direction_config(ws_root)
    rollup = build_avenue_rollup(
        aid, project_root=ws_root, catalog_dir=catalog_dir, db=db, cfg=d_cfg
    )
    if not rollup["circling_detected"]:
        return {"ok": True, "circling_detected": False, "rollup": rollup}

    # Check if the candidate campaign itself introduces a structured scope delta
    last_sig = tuple(rollup["latest_scope_signature"])
    candidate_sig = compute_scope_signature(scope_n, scope_model, scope_regime, target_metric)
    has_structured_delta = any(candidate_sig) and candidate_sig != last_sig

    is_strict = (
        (d_cfg.strict_circling_gate or mode in ("confirmation", "sequential"))
        if strict is None
        else strict
    )

    if is_strict and not has_structured_delta:
        raise DirectionCirclingError(
            f"{rollup['circling_diagnostic']} Provide an actual structured scope delta "
            "(scope_n, scope_model, scope_regime, or target_metric) or an independent step-back clearance.",
            avenue_id=aid,
            reopen_count=rollup["reopen_without_scope_change_count"],
            limit_k=rollup["circling_reopen_limit_k"],
        )

    return {
        "ok": True,
        "circling_detected": rollup["circling_detected"],
        "has_structured_delta": has_structured_delta,
        "rollup": rollup,
    }


def build_direction_context_for_campaign(
    campaign: Any,
    member_runs: list[Any] | None = None,
    *,
    catalog_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
    db: Any | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Build `direction_context` dict passed to `evaluate_all_triggers` & `render_advisor_brief`."""
    ws_root = _resolve_root(workspace_root)
    cat_path = Path(catalog_dir) if catalog_dir is not None else None
    d_cfg = load_direction_config(ws_root)
    dir_rec = infer_campaign_direction(
        campaign, cat_path, workspace_root=ws_root, db=db, member_runs=member_runs
    )

    slug = str(_attr_or_key(campaign, "project_slug", "") or "") or _resolve_project_slug(ws_root)
    cid = str(_attr_or_key(campaign, "id", "") or "")

    headroom_info: dict[str, Any] = {
        "metric_role": dir_rec.metric_role,
        "target_metric": dir_rec.target_metric,
        "end_metric": dir_rec.end_metric,
        "headroom_run_id": dir_rec.headroom_run_id,
        "headroom_waiver": dir_rec.headroom_waiver,
        "headroom_waiver_owner": dir_rec.headroom_waiver_owner,
        "limit_n": d_cfg.headroom_intermediate_limit_n,
        "unanchored_count": 0,
        "prior_campaign_ids": [],
        "headroom_valid": True,
        "headroom_invalid_reason": "",
    }
    if dir_rec.metric_role == "intermediate":
        if dir_rec.headroom_run_id and dir_rec.end_metric and cat_path is not None:
            ok, reason, _ = verify_headroom_run(
                dir_rec.headroom_run_id,
                dir_rec.end_metric,
                cat_path,
                workspace_root=ws_root,
                db=db,
            )
            headroom_info["headroom_valid"] = ok
            headroom_info["headroom_invalid_reason"] = reason
        elif not dir_rec.headroom_run_id and dir_rec.target_metric:
            counts = count_unanchored_intermediate_campaigns(
                slug,
                dir_rec.target_metric,
                cat_path,
                workspace_root=ws_root,
                db=db,
            )
            headroom_info["unanchored_count"] = counts["count"]
            headroom_info["prior_campaign_ids"] = counts["campaign_ids"]
            headroom_info["cleared"] = _has_independent_stepback_headroom_clearance(
                slug,
                dir_rec.target_metric,
                counts["campaign_ids"],
                cat_path,
                threshold_ts=counts["latest_ts"],
            )

    scan = scan_unrun_arms_and_stale_campaigns(
        workspace_root,
        cat_path,
        project_slug=slug,
        avenue_id=dir_rec.avenue_id or None,
        campaign_id=cid or None,
        now_dt=now_dt,
        db=db,
        cfg=d_cfg,
    )

    avenue_rollup: dict[str, Any] | None = None
    if dir_rec.avenue_id:
        avenue_rollup = build_avenue_rollup(
            dir_rec.avenue_id,
            project_root=ws_root,
            catalog_dir=cat_path,
            db=db,
            now_dt=now_dt,
            cfg=d_cfg,
        )

    return {
        "record": dir_rec.to_dict(),
        "headroom": headroom_info,
        "unrun_arms": scan["avenue_scoped"]["unrun_arms"],
        "stale_open_siblings": scan["avenue_scoped"]["stale_open_campaigns"],
        "project_wide": scan["project_wide"],
        "avenue_rollup": avenue_rollup,
    }
