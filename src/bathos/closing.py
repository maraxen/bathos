"""Closing manifest ``[[run]]`` verification and 1-unit closing dry-run (#6871).

Implements verification of closing TOML specs (matching the ``aminx-ensemble``
``[[run]]`` manifest schema):

- ``[[run]]`` groups with ``min_runs``, ``sidecar``, ``expect_outcome`` / ``outcomes``,
  ``outputs``, ``campaign``, and optional ``ttl_hours`` / ``max_age_seconds`` / ``ttl_days``.
- Empty optional ``min_runs = 0`` groups with ``0`` matched runs skip per-run
  timestamp TTL (and per-run binding/outputs/approval) checks cleanly.
- Any populated group (``count > 0``) or required group (``min_runs > 0``) strictly
  preserves fail-closed sidecar SHA-256 binding, outcome membership, outputs-hash
  integrity, per-run TTL, and ``approval_checker`` hook verification.
- ``verify_closing_dry_run`` and ``run_closing_dry_run`` exercise a single 1-unit
  smoke execution through the closing pipeline before full-scale sweeps.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import posixpath
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from bathos.checker import check_output_sha_drift
from bathos.compact import compact
from bathos.config import default_catalog_dir, find_project_config, load_project_config
from bathos.errors import (
    BathosError,
    BathosErrorCode,
    ClosingApprovalError,
    ClosingDryRunError,
    ClosingMinRunsError,
    ClosingOutputsError,
    ClosingSpecError,
    ClosingTtlExpiredError,
    ClosingVerificationError,
    ResultHiddenError,
)
from bathos.output_tiers.adopt import hash_outputs
from bathos.output_tiers.reference import OutputTierError
from bathos.query import get_run, list_runs
from bathos.runlog.emit import RunNotLaunchedError
from bathos.runlog.mode import is_log_mode
from bathos.runner import run_script, run_uuid_var
from bathos.schema import Run, run_failed_reason
from bathos.sidecar import NON_PASS_OUTCOME_LABELS, NON_PASS_OUTCOME_SUFFIXES
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClosingRunGroup:
    """One ``[[run]]`` group declared in a closing TOML manifest."""

    index: int
    sidecar: str | None = None
    outcomes: tuple[str, ...] = ("pass",)
    min_runs: int = 1
    outputs: bool = True
    campaign: str | None = None
    max_age_seconds: float | None = None
    name: str | None = None
    project_slug: str | None = None
    tags: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    require_clean_git: bool | None = None


@dataclass(frozen=True)
class ClosingSpec:
    """Parsed closing TOML specification."""

    groups: tuple[ClosingRunGroup, ...]
    item: str | None = None
    campaign: str | None = None
    project_slug: str | None = None
    max_age_seconds: float | None = None
    require_clean_git: bool = False
    source_path: Path | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ApprovalCheckResult:
    """Structured result from an ``approval_checker`` callback."""

    ok: bool
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ClosingApprovalContext:
    """Context passed to an ``approval_checker`` callback for a populated ``[[run]]`` group."""

    group_index: int
    group: ClosingRunGroup
    matched_runs: tuple[Run, ...]
    spec: ClosingSpec
    project_root: Path | None
    catalog_dir: Path


class ApprovalChecker(Protocol):
    """Callback protocol for campaign approval verification (e.g. #3633)."""

    def __call__(self, ctx: ClosingApprovalContext) -> ApprovalCheckResult | bool | str | None: ...


@dataclass
class ClosingGroupResult:
    """Verification result for one ``[[run]]`` group."""

    index: int
    name: str | None
    sidecar: str | None
    campaign: str | None
    outcomes: list[str]
    min_runs: int
    outputs_required: bool
    max_age_seconds: float | None
    matched_count: int
    matched_run_ids: list[str]
    status: str  # "passed" | "skipped_empty_optional" | "failed"
    skipped_ttl: bool = False
    ttl_checked: bool = False
    outputs_checked: bool = False
    approval_checked: bool = False
    errors: list[str] = field(default_factory=list)
    error_codes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ClosingReport:
    """Aggregate result of verifying a closing manifest."""

    ok: bool
    spec_path: str | None
    item: str | None
    dry_run: bool
    checked_at: str
    total_matched_runs: int
    skipped_empty_optional_groups: int
    groups: list[ClosingGroupResult]
    errors: list[str] = field(default_factory=list)
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "spec_path": self.spec_path,
            "item": self.item,
            "dry_run": self.dry_run,
            "checked_at": self.checked_at,
            "total_matched_runs": self.total_matched_runs,
            "skipped_empty_optional_groups": self.skipped_empty_optional_groups,
            "groups": [g.to_dict() for g in self.groups],
            "errors": list(self.errors),
            "error_code": self.error_code,
        }


@dataclass
class ClosingDryRunResult:
    """Result of a 1-unit closing dry-run (optional smoke execution + closing check)."""

    ok: bool
    executed: bool
    run_id: str | None
    exit_code: int | None
    group_index: int
    report: ClosingReport | None
    errors: list[str] = field(default_factory=list)
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "executed": self.executed,
            "run_id": self.run_id,
            "exit_code": self.exit_code,
            "group_index": self.group_index,
            "report": self.report.to_dict() if self.report is not None else None,
            "errors": list(self.errors),
            "error_code": self.error_code,
        }


# ---------------------------------------------------------------------------
# Spec parsing & validation
# ---------------------------------------------------------------------------


def _parse_non_negative_float(raw: object, field_name: str, where: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ClosingSpecError(f"{where}: '{field_name}' must be a non-negative number, got {type(raw).__name__}")
    val = float(raw)
    if not math.isfinite(val) or val < 0.0:
        raise ClosingSpecError(f"{where}: '{field_name}' must be a finite number >= 0, got {raw!r}")
    return val


def _extract_ttl_seconds(table: Mapping[str, Any], where: str) -> float | None:
    present = [k for k in ("max_age_seconds", "ttl_hours", "ttl_days") if k in table and table[k] is not None]
    if len(present) > 1:
        raise ClosingSpecError(f"{where}: specify at most one of {present}")
    if not present:
        return None
    key = present[0]
    val = _parse_non_negative_float(table[key], key, where)
    if key == "ttl_hours":
        return val * 3600.0
    if key == "ttl_days":
        return val * 86400.0
    return val


def _parse_str_list(raw: object, field_name: str, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ClosingSpecError(f"{where}: '{field_name}' must be non-empty")
        return (stripped,)
    if not isinstance(raw, list):
        raise ClosingSpecError(f"{where}: '{field_name}' must be a string or list of strings")
    items: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ClosingSpecError(f"{where}: '{field_name}[{i}]' must be a non-empty string")
        items.append(item.strip())
    if not allow_empty and not items:
        raise ClosingSpecError(f"{where}: '{field_name}' must not be empty")
    return tuple(items)


def _parse_outcomes(table: Mapping[str, Any], where: str) -> tuple[str, ...]:
    has_outcomes = "outcomes" in table and table["outcomes"] is not None
    has_expect = "expect_outcome" in table and table["expect_outcome"] is not None
    if has_outcomes and has_expect:
        a = _parse_str_list(table["outcomes"], "outcomes", where)
        b = _parse_str_list(table["expect_outcome"], "expect_outcome", where)
        if set(a) != set(b):
            raise ClosingSpecError(
                f"{where}: conflicting 'outcomes' ({list(a)}) and 'expect_outcome' ({list(b)})"
            )
        return a
    if has_outcomes:
        return _parse_str_list(table["outcomes"], "outcomes", where)
    if has_expect:
        return _parse_str_list(table["expect_outcome"], "expect_outcome", where)
    return ("pass",)


def _parse_optional_str(table: Mapping[str, Any], key: str, where: str) -> str | None:
    if key not in table or table[key] is None:
        return None
    val = table[key]
    if not isinstance(val, str) or not val.strip():
        raise ClosingSpecError(f"{where}: '{key}' must be a non-empty string")
    return val.strip()


def _parse_optional_bool(table: Mapping[str, Any], key: str, where: str, default: bool | None) -> bool | None:
    if key not in table or table[key] is None:
        return default
    val = table[key]
    if not isinstance(val, bool):
        raise ClosingSpecError(f"{where}: '{key}' must be a boolean, got {type(val).__name__}")
    return val


def parse_closing_spec(raw_toml: str, *, source_path: Path | None = None) -> ClosingSpec:
    """Parse and validate a closing TOML specification string."""
    where = str(source_path) if source_path else "<closing-spec>"
    try:
        data = tomllib.loads(raw_toml)
    except tomllib.TOMLDecodeError as exc:
        raise ClosingSpecError(f"{where}: malformed closing TOML: {exc}") from exc

    manifest_tbl = data.get("manifest")
    if manifest_tbl is not None and not isinstance(manifest_tbl, dict):
        raise ClosingSpecError(f"{where}: [manifest] must be a table")
    manifest_map: dict[str, Any] = manifest_tbl if isinstance(manifest_tbl, dict) else {}

    item = _parse_optional_str(manifest_map, "item", f"{where} [manifest]") or _parse_optional_str(
        data, "item", where
    )
    manifest_campaign = _parse_optional_str(manifest_map, "campaign", f"{where} [manifest]") or _parse_optional_str(
        data, "campaign", where
    )
    manifest_project = (
        _parse_optional_str(manifest_map, "project_slug", f"{where} [manifest]")
        or _parse_optional_str(manifest_map, "project", f"{where} [manifest]")
        or _parse_optional_str(data, "project_slug", where)
        or _parse_optional_str(data, "project", where)
    )
    manifest_ttl = _extract_ttl_seconds(manifest_map, f"{where} [manifest]")
    if manifest_ttl is None:
        manifest_ttl = _extract_ttl_seconds(data, where)
    manifest_clean_git = _parse_optional_bool(
        manifest_map, "require_clean_git", f"{where} [manifest]", None
    )
    if manifest_clean_git is None:
        manifest_clean_git = bool(_parse_optional_bool(data, "require_clean_git", where, False))

    raw_groups = data.get("run")
    if not isinstance(raw_groups, list) or not raw_groups:
        raise ClosingSpecError(f"{where}: closing spec must declare at least one [[run]] group")

    groups: list[ClosingRunGroup] = []
    for idx, raw_grp in enumerate(raw_groups):
        grp_where = f"{where} [[run]][{idx}]"
        if not isinstance(raw_grp, dict):
            raise ClosingSpecError(f"{grp_where}: entry must be a TOML table")

        raw_min = raw_grp.get("min_runs", 1)
        if isinstance(raw_min, bool) or not isinstance(raw_min, int) or raw_min < 0:
            raise ClosingSpecError(f"{grp_where}: 'min_runs' must be an integer >= 0, got {raw_min!r}")

        outputs_req = _parse_optional_bool(raw_grp, "outputs", grp_where, True)
        assert outputs_req is not None

        outcomes = _parse_outcomes(raw_grp, grp_where)
        sidecar = _parse_optional_str(raw_grp, "sidecar", grp_where)
        campaign = _parse_optional_str(raw_grp, "campaign", grp_where)
        name = _parse_optional_str(raw_grp, "name", grp_where)
        grp_project = _parse_optional_str(raw_grp, "project_slug", grp_where) or _parse_optional_str(
            raw_grp, "project", grp_where
        )
        tags = (
            _parse_str_list(raw_grp["tags"], "tags", grp_where, allow_empty=True)
            if "tags" in raw_grp and raw_grp["tags"] is not None
            else ()
        )
        grp_run_ids = (
            _parse_str_list(raw_grp["run_ids"], "run_ids", grp_where, allow_empty=True)
            if "run_ids" in raw_grp and raw_grp["run_ids"] is not None
            else ()
        )
        grp_ttl = _extract_ttl_seconds(raw_grp, grp_where)
        grp_clean_git = _parse_optional_bool(raw_grp, "require_clean_git", grp_where, None)

        groups.append(
            ClosingRunGroup(
                index=idx,
                sidecar=sidecar,
                outcomes=outcomes,
                min_runs=raw_min,
                outputs=outputs_req,
                campaign=campaign,
                max_age_seconds=grp_ttl,
                name=name,
                project_slug=grp_project,
                tags=tags,
                run_ids=grp_run_ids,
                require_clean_git=grp_clean_git,
            )
        )

    return ClosingSpec(
        groups=tuple(groups),
        item=item,
        campaign=manifest_campaign,
        project_slug=manifest_project,
        max_age_seconds=manifest_ttl,
        require_clean_git=bool(manifest_clean_git),
        source_path=source_path,
        raw=data,
    )


def load_closing_spec(spec_path: Path | str) -> ClosingSpec:
    """Load and parse a closing TOML manifest from disk."""
    path = Path(spec_path)
    if not path.is_file():
        raise ClosingSpecError(f"Closing spec file not found: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClosingSpecError(f"Cannot read closing spec {path}: {exc}") from exc
    return parse_closing_spec(raw, source_path=path)


def _ensure_spec(spec_or_path: ClosingSpec | Path | str) -> ClosingSpec:
    if isinstance(spec_or_path, ClosingSpec):
        return spec_or_path
    return load_closing_spec(spec_or_path)


# ---------------------------------------------------------------------------
# Path, catalog & campaign resolution helpers
# ---------------------------------------------------------------------------


def _resolve_catalog_dir(catalog_dir: Path | str | None, project_root: Path | None) -> Path:
    if catalog_dir is not None and str(catalog_dir):
        return Path(catalog_dir)
    if project_root is not None:
        cfg_path = find_project_config(project_root)
        if cfg_path is not None:
            cfg = load_project_config(cfg_path)
            if cfg.catalog_dir != default_catalog_dir() or not os.environ.get("BTH_CATALOG_DIR"):
                return cfg.catalog_dir
    env_dir = os.environ.get("BTH_CATALOG_DIR")
    if env_dir:
        return Path(env_dir)
    try:
        cfg_path = find_project_config(Path.cwd())
        if cfg_path is not None:
            return load_project_config(cfg_path).catalog_dir
    except FileNotFoundError:
        pass
    return default_catalog_dir()


def _infer_project_root(spec: ClosingSpec, project_root: Path | str | None) -> Path | None:
    if project_root is not None and str(project_root):
        p = Path(project_root)
        if not p.is_dir():
            raise ClosingSpecError(f"project_root does not exist or is not a directory: {p}")
        return p.resolve()
    if spec.source_path is not None:
        start = spec.source_path.resolve().parent
        cur = start
        while True:
            if (cur / ".bth.toml").is_file() or (cur / ".git").exists():
                return cur
            if cur.parent == cur:
                break
            cur = cur.parent
        return start
    try:
        return resolve_workspace(Path.cwd()).fs_root
    except Exception:  # noqa: BLE001 -- best-effort fallback when outside a git repo
        return Path.cwd()


def _normalize_sidecar_ref(raw_path: str, project_root: Path | None) -> str:
    p = Path(raw_path)
    if p.is_absolute() and project_root is not None:
        try:
            rel = p.resolve().relative_to(project_root.resolve())
            return posixpath.normpath(rel.as_posix())
        except ValueError:
            pass
    return posixpath.normpath(p.as_posix())


def _resolve_sidecar_file(sidecar_rel: str, project_root: Path | None, spec: ClosingSpec) -> Path | None:
    p = Path(sidecar_rel)
    if p.is_absolute():
        return p if p.is_file() else None
    if project_root is not None:
        cand = project_root / p
        if cand.is_file():
            return cand
    if spec.source_path is not None:
        cand2 = spec.source_path.resolve().parent / p
        if cand2.is_file():
            return cand2
    return p if p.is_file() else None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_campaign_path_ref(campaign_spec: str) -> bool:
    """Return True if ``campaign_spec`` looks like a file path rather than a campaign ID/name."""
    return (
        campaign_spec.endswith(".toml")
        or "/" in campaign_spec
        or "\\" in campaign_spec
        or Path(campaign_spec).is_absolute()
    )


def _resolve_campaign_ids(
    campaign_spec: str,
    project_root: Path | None,
    catalog_dir: Path,
    *,
    spec: ClosingSpec | None = None,
) -> set[str]:
    """Resolve a group's ``campaign`` field (campaign ID, name, or TOML path) to matching IDs.

    Fails closed with ``ClosingVerificationError`` when ``campaign_spec`` looks like a
    path/TOML reference and does not exist on disk or cannot be parsed.
    """
    ids: set[str] = {campaign_spec}
    p = Path(campaign_spec)
    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        if project_root is not None:
            candidates.append(project_root / p)
        if spec is not None and spec.source_path is not None:
            candidates.append(spec.source_path.resolve().parent / p)
        candidates.append(p)

    found_file: Path | None = None
    for cand in candidates:
        if cand.is_file():
            found_file = cand
            break

    if _is_campaign_path_ref(campaign_spec) and found_file is None:
        raise ClosingVerificationError(f"Campaign file not found: '{campaign_spec}'")

    if found_file is not None and found_file.suffix == ".toml":
        try:
            cdata = tomllib.loads(found_file.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ClosingVerificationError(f"Cannot parse campaign TOML {found_file}: {exc}") from exc
        for key in ("campaign_id", "id"):
            val = cdata.get(key)
            if isinstance(val, str) and val.strip():
                ids.add(val.strip())
        nested = cdata.get("campaign")
        if isinstance(nested, dict):
            for key in ("campaign_id", "id"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    ids.add(val.strip())

    try:
        from bathos.campaigns import connect_catalog_db, get_campaign

        db = connect_catalog_db(catalog_dir, read_only=True)
        if db is not None:
            try:
                camp = get_campaign(db, campaign_spec, catalog_dir=catalog_dir)
                if camp is not None and camp.id:
                    ids.add(camp.id)
            finally:
                db.close()
    except Exception as exc:  # noqa: BLE001 -- campaign table may not exist in cool-only catalogs
        logger.debug("Could not resolve campaign id %r from warm catalog: %s", campaign_spec, exc)

    return ids


# ---------------------------------------------------------------------------
# Per-run fail-closed checks
# ---------------------------------------------------------------------------


def _failed_run_refusal(run: Run) -> str | None:
    """Why a failed run cannot satisfy a ``[[run]]`` group, else None.

    A group may expect a refusal or a failure verdict, so a failed run still counts when its label
    is a plain non-pass one and no post-mortem override produced it.
    """
    reason = run_failed_reason(run.status, run.exit_code, run.postmortem_verdict_override)
    if reason is None:
        return None
    label = str(run.outcome or "").lower()
    plain_non_pass = (
        label in NON_PASS_OUTCOME_LABELS
        or label.endswith(NON_PASS_OUTCOME_SUFFIXES)
        or label in ("invalid_measurement", "invariant_fail")
    )
    overridden = str(run.postmortem_verdict_override or "none") != "none"
    return None if plain_non_pass and not overridden else reason


def _run_matches_group(
    run: Run,
    group: ClosingRunGroup,
    *,
    project_root: Path | None,
    catalog_dir: Path,
    spec: ClosingSpec,
    caller_project_slug: str | None = None,
    allowed_campaign_ids: set[str] | None = None,
) -> bool:
    if run.status == "running":
        return False
    if group.run_ids and run.id not in group.run_ids:
        return False
    if caller_project_slug and run.project_slug != caller_project_slug:
        return False
    eff_group_project = group.project_slug or spec.project_slug
    if eff_group_project and run.project_slug != eff_group_project:
        return False
    if group.tags and not all(t in run.tags for t in group.tags):
        return False
    eff_campaign = group.campaign or spec.campaign
    if eff_campaign:
        allowed_campaigns = (
            allowed_campaign_ids
            if allowed_campaign_ids is not None
            else _resolve_campaign_ids(eff_campaign, project_root, catalog_dir, spec=spec)
        )
        if not run.campaign_id or run.campaign_id not in allowed_campaigns:
            return False
    if run.outcome not in group.outcomes:
        return False
    if _failed_run_refusal(run):
        return False
    if group.sidecar:
        target_norm = _normalize_sidecar_ref(group.sidecar, project_root)
        if run.sidecar_path:
            run_norm = _normalize_sidecar_ref(run.sidecar_path, project_root)
            if run_norm != target_norm:
                sc_file = _resolve_sidecar_file(group.sidecar, project_root, spec)
                run_file = Path(run.sidecar_path)
                if not (sc_file and run_file.is_file() and sc_file.resolve() == run_file.resolve()):
                    return False
        else:
            # Run recorded no sidecar_path; only match if its sidecar_sha256 matches the group's sidecar
            sc_file = _resolve_sidecar_file(group.sidecar, project_root, spec)
            if sc_file is None or not run.sidecar_sha256 or run.sidecar_sha256 != _sha256_file(sc_file):
                return False
    return True


def _verify_sidecar_binding(
    run: Run,
    group: ClosingRunGroup,
    *,
    project_root: Path | None,
    spec: ClosingSpec,
) -> str | None:
    if not group.sidecar:
        return None
    sc_file = _resolve_sidecar_file(group.sidecar, project_root, spec)
    if sc_file is None:
        return f"Group {group.index} sidecar '{group.sidecar}' not found on disk (fail-closed)"
    disk_sha = _sha256_file(sc_file)
    if not run.sidecar_sha256:
        return f"Run '{run.id}' has empty sidecar_sha256 for bound sidecar '{group.sidecar}'"
    if run.sidecar_sha256 != disk_sha:
        return (
            f"Run '{run.id}' sidecar_sha256 mismatch for '{group.sidecar}': "
            f"recorded={run.sidecar_sha256}, disk={disk_sha}"
        )
    return None


def _verify_run_ttl(
    run: Run,
    *,
    max_age_seconds: float,
    now_utc: datetime,
) -> str | None:
    ts = run.timestamp
    if not isinstance(ts, datetime):
        return f"Run '{run.id}' missing valid timestamp for TTL check"
    ts_utc = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    age_s = (now_utc - ts_utc).total_seconds()
    if age_s > max_age_seconds:
        return (
            f"Run '{run.id}' timestamp {ts_utc.isoformat()} expired TTL "
            f"(age={age_s:.1f}s > max_age={max_age_seconds:.1f}s)"
        )
    return None


def _verify_run_outputs(
    run: Run,
    *,
    catalog_dir: Path,
    worktree_root: Path | str | None,
    project_root: Path | None,
) -> str | None:
    wt_arg = str(worktree_root) if worktree_root is not None else None
    if is_log_mode(catalog_dir):
        try:
            res = hash_outputs(catalog_dir, run.id, worktree_root=wt_arg)
        except (OutputTierError, RunNotLaunchedError) as exc:
            return f"Run '{run.id}' outputs verification failed: {exc}"
        if res.get("ok") is not True or res.get("all_match") is not True:
            return f"Run '{run.id}' outputs hash not ok/all_match"
        n_ref = res.get("n_reference")
        counts = res.get("counts")
        if not isinstance(n_ref, int) or isinstance(n_ref, bool) or n_ref <= 0:
            return f"Run '{run.id}' has no reference output files"
        if not isinstance(counts, dict):
            return f"Run '{run.id}' outputs counts missing"
        if counts.get("drift", 0) != 0 or counts.get("missing", 0) != 0:
            return (
                f"Run '{run.id}' outputs drift/missing detected "
                f"(drift={counts.get('drift')}, missing={counts.get('missing')})"
            )
        if counts.get("match") != n_ref:
            return f"Run '{run.id}' matched {counts.get('match')} of {n_ref} reference output files"
        files = res.get("files")
        if not isinstance(files, list) or len(files) != n_ref:
            return f"Run '{run.id}' outputs file list incomplete"
        for row in files:
            if (
                not isinstance(row, dict)
                or row.get("status") != "match"
                or not row.get("reference_sha256")
                or row.get("reference_sha256") != row.get("live_sha256")
            ):
                rel = row.get("relpath") if isinstance(row, dict) else "<invalid>"
                return f"Run '{run.id}' output '{rel}' failed hash match"
        return None

    # Legacy cool/warm catalog: require recorded output_metadata hashes and verify each on disk.
    effective_wt = Path(wt_arg) if wt_arg else project_root
    drift = check_output_sha_drift(run, worktree_root=effective_wt, catalog_dir=catalog_dir)
    if not drift:
        return f"Run '{run.id}' has no recorded output hashes (outputs=true requires verified output hashes)"
    bad = [f"{d.path}:{d.status}" for d in drift if d.status != "OK"]
    if bad:
        return f"Run '{run.id}' outputs check failed: {', '.join(bad)}"
    return None


def _invoke_approval_checker(
    checker: ApprovalChecker,
    ctx: ClosingApprovalContext,
) -> str | None:
    try:
        res = checker(ctx)
    except ClosingApprovalError as exc:
        return str(exc) or f"Approval check failed for group {ctx.group_index}"
    except Exception as exc:  # noqa: BLE001 -- fail closed on any approval hook failure
        return f"Approval check failed for group {ctx.group_index}: {exc}"

    if res is None or res is True:
        return None
    if res is False:
        return f"Approval check returned False for group {ctx.group_index}"
    if isinstance(res, str):
        return res if res.strip() else None
    if isinstance(res, ApprovalCheckResult):
        if res.ok:
            return None
        return res.reason or f"Approval check failed for group {ctx.group_index}"
    return f"Approval check returned unsupported result {type(res).__name__} for group {ctx.group_index}"


def _raise_for_code(error_code: str | None, message: str) -> None:
    if error_code == BathosErrorCode.CLOSING_MIN_RUNS_NOT_MET.value:
        raise ClosingMinRunsError(message)
    if error_code == BathosErrorCode.CLOSING_TTL_EXPIRED.value:
        raise ClosingTtlExpiredError(message)
    if error_code == BathosErrorCode.CLOSING_OUTPUTS_INVALID.value:
        raise ClosingOutputsError(message)
    if error_code == BathosErrorCode.CLOSING_APPROVAL_FAILED.value:
        raise ClosingApprovalError(message)
    raise ClosingVerificationError(message)


# ---------------------------------------------------------------------------
# Public verification & 1-unit dry-run APIs
# ---------------------------------------------------------------------------


def verify_closing(
    spec_or_path: ClosingSpec | Path | str,
    *,
    catalog_dir: Path | str | None = None,
    project_root: Path | str | None = None,
    project_slug: str | None = None,
    run_ids: Sequence[str] | None = None,
    ttl_hours: float | None = None,
    max_age_seconds: float | None = None,
    now: datetime | None = None,
    approval_checker: ApprovalChecker | None = None,
    worktree_root: Path | str | None = None,
    require_clean_git: bool = False,
    dry_run: bool = False,
    raise_on_error: bool = False,
) -> ClosingReport:
    """Verify catalog runs against a closing TOML ``[[run]]`` specification.

    Key ``#6871`` semantics:
    - When a ``[[run]]`` group declares ``min_runs = 0`` and matches ``0`` runs,
      per-run timestamp TTL (and per-run binding/outputs/approval) checks are
      skipped and the group passes as ``skipped_empty_optional``.
    - Whenever a group is populated (``count > 0``) or required (``min_runs > 0``),
      all binding, outcome, outputs-hash, TTL, and ``approval_checker`` checks
      remain strictly fail-closed.
    """
    spec = _ensure_spec(spec_or_path)
    if ttl_hours is not None and max_age_seconds is not None:
        raise ClosingSpecError("Specify at most one of ttl_hours and max_age_seconds")
    caller_ttl: float | None = None
    if max_age_seconds is not None:
        caller_ttl = _parse_non_negative_float(max_age_seconds, "max_age_seconds", "verify_closing")
    elif ttl_hours is not None:
        caller_ttl = _parse_non_negative_float(ttl_hours, "ttl_hours", "verify_closing") * 3600.0

    eff_project_root = _infer_project_root(spec, project_root)
    eff_catalog_dir = _resolve_catalog_dir(catalog_dir, eff_project_root)

    now_utc = now if now is not None else datetime.now(UTC)
    now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)

    top_errors: list[str] = []
    top_codes: list[str] = []
    group_matched: list[list[Run]] = [[] for _ in spec.groups]
    caller_proj = project_slug or None

    # Pre-resolve each group's effective campaign (group.campaign or spec.campaign) up front
    # so missing/malformed campaign TOML paths fail closed even on empty min_runs=0 groups.
    group_campaign_ids: list[set[str] | None] = [None] * len(spec.groups)
    group_campaign_errors: list[str | None] = [None] * len(spec.groups)
    for idx, grp in enumerate(spec.groups):
        eff_campaign = grp.campaign or spec.campaign
        if eff_campaign:
            try:
                group_campaign_ids[idx] = _resolve_campaign_ids(
                    eff_campaign, eff_project_root, eff_catalog_dir, spec=spec
                )
            except ClosingVerificationError as exc:
                group_campaign_errors[idx] = str(exc)

    if run_ids is not None:
        seen_ids: set[str] = set()
        loaded_runs: list[Run] = []
        for rid in run_ids:
            if rid in seen_ids:
                top_errors.append(f"Duplicate run_id '{rid}' provided")
                top_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
                continue
            seen_ids.add(rid)
            try:
                run = get_run(
                    rid,
                    eff_catalog_dir,
                    allow_cool_fallback=False,
                    include_superseded=False,
                    raise_if_not_found=False,
                )
            except ResultHiddenError as exc:
                top_errors.append(str(exc))
                top_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
                continue
            if run is None:
                top_errors.append(f"Run '{rid}' not found in catalog {eff_catalog_dir}")
                top_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
                continue
            loaded_runs.append(run)

        for run in loaded_runs:
            matched_idx: int | None = None
            for idx, grp in enumerate(spec.groups):
                if group_campaign_errors[idx] is not None:
                    continue
                if _run_matches_group(
                    run,
                    grp,
                    project_root=eff_project_root,
                    catalog_dir=eff_catalog_dir,
                    spec=spec,
                    caller_project_slug=caller_proj,
                    allowed_campaign_ids=group_campaign_ids[idx],
                ):
                    matched_idx = idx
                    break
            if matched_idx is None:
                top_errors.append(
                    f"Run '{run.id}' (outcome={run.outcome!r}, sidecar={run.sidecar_path!r}) "
                    "matches no [[run]] group"
                    + (f": {refusal}" if (refusal := _failed_run_refusal(run)) else "")
                )
                top_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
            else:
                group_matched[matched_idx].append(run)
    else:
        has_group_project_override = any(grp.project_slug is not None for grp in spec.groups)
        list_project = caller_proj or (None if has_group_project_override else spec.project_slug)
        catalog_runs = list_runs(
            eff_catalog_dir,
            project=list_project,
            limit=100_000,
            include_superseded=False,
        )
        for run in catalog_runs:
            for idx, grp in enumerate(spec.groups):
                if group_campaign_errors[idx] is not None:
                    continue
                if _run_matches_group(
                    run,
                    grp,
                    project_root=eff_project_root,
                    catalog_dir=eff_catalog_dir,
                    spec=spec,
                    caller_project_slug=caller_proj,
                    allowed_campaign_ids=group_campaign_ids[idx],
                ):
                    group_matched[idx].append(run)
                    break

    group_results: list[ClosingGroupResult] = []
    skipped_empty_optional = 0
    total_matched = 0

    for idx, grp in enumerate(spec.groups):
        runs_in_group = group_matched[idx]
        count = len(runs_in_group)
        total_matched += count
        eff_campaign = grp.campaign or spec.campaign
        eff_ttl = (
            grp.max_age_seconds
            if grp.max_age_seconds is not None
            else (spec.max_age_seconds if spec.max_age_seconds is not None else caller_ttl)
        )
        eff_clean_git = (
            grp.require_clean_git
            if grp.require_clean_git is not None
            else (spec.require_clean_git or require_clean_git)
        )

        camp_err = group_campaign_errors[idx]
        if camp_err is not None:
            top_errors.append(camp_err)
            top_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
            group_results.append(
                ClosingGroupResult(
                    index=idx,
                    name=grp.name,
                    sidecar=grp.sidecar,
                    campaign=eff_campaign,
                    outcomes=list(grp.outcomes),
                    min_runs=grp.min_runs,
                    outputs_required=grp.outputs,
                    max_age_seconds=eff_ttl,
                    matched_count=0,
                    matched_run_ids=[],
                    status="failed",
                    errors=[camp_err],
                    error_codes=[BathosErrorCode.CLOSING_VERIFICATION_FAILED.value],
                )
            )
            continue

        # #6871: Empty optional min_runs=0 group -> skip per-run timestamp TTL and per-run checks.
        if grp.min_runs == 0 and count == 0:
            skipped_empty_optional += 1
            group_results.append(
                ClosingGroupResult(
                    index=idx,
                    name=grp.name,
                    sidecar=grp.sidecar,
                    campaign=eff_campaign,
                    outcomes=list(grp.outcomes),
                    min_runs=grp.min_runs,
                    outputs_required=grp.outputs,
                    max_age_seconds=eff_ttl,
                    matched_count=0,
                    matched_run_ids=[],
                    status="skipped_empty_optional",
                    skipped_ttl=True,
                    ttl_checked=False,
                    outputs_checked=False,
                    approval_checked=False,
                )
            )
            continue

        grp_errors: list[str] = []
        grp_codes: list[str] = []

        if count < grp.min_runs:
            grp_errors.append(
                f"[[run]] group {idx} requires min_runs={grp.min_runs}, but only {count} matched"
            )
            grp_codes.append(BathosErrorCode.CLOSING_MIN_RUNS_NOT_MET.value)

        ttl_checked = False
        outputs_checked = False
        approval_checked = False

        for run in runs_in_group:
            if eff_clean_git:
                if run.git_dirty:
                    grp_errors.append(f"Run '{run.id}' has git_dirty=True")
                    grp_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)
                elif run.git_hash in ("", "unknown"):
                    grp_errors.append(f"Run '{run.id}' has unknown git_hash")
                    grp_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)

            sidecar_err = _verify_sidecar_binding(
                run,
                grp,
                project_root=eff_project_root,
                spec=spec,
            )
            if sidecar_err:
                grp_errors.append(sidecar_err)
                grp_codes.append(BathosErrorCode.CLOSING_VERIFICATION_FAILED.value)

            if eff_ttl is not None:
                ttl_checked = True
                ttl_err = _verify_run_ttl(run, max_age_seconds=eff_ttl, now_utc=now_utc)
                if ttl_err:
                    grp_errors.append(ttl_err)
                    grp_codes.append(BathosErrorCode.CLOSING_TTL_EXPIRED.value)

            if grp.outputs:
                outputs_checked = True
                out_err = _verify_run_outputs(
                    run,
                    catalog_dir=eff_catalog_dir,
                    worktree_root=worktree_root,
                    project_root=eff_project_root,
                )
                if out_err:
                    grp_errors.append(out_err)
                    grp_codes.append(BathosErrorCode.CLOSING_OUTPUTS_INVALID.value)

        if count > 0 and approval_checker is not None:
            approval_checked = True
            eff_grp = grp if grp.campaign == eff_campaign else replace(grp, campaign=eff_campaign)
            ctx = ClosingApprovalContext(
                group_index=idx,
                group=eff_grp,
                matched_runs=tuple(runs_in_group),
                spec=spec,
                project_root=eff_project_root,
                catalog_dir=eff_catalog_dir,
            )
            app_err = _invoke_approval_checker(approval_checker, ctx)
            if app_err:
                grp_errors.append(app_err)
                grp_codes.append(BathosErrorCode.CLOSING_APPROVAL_FAILED.value)

        top_errors.extend(grp_errors)
        top_codes.extend(grp_codes)
        group_results.append(
            ClosingGroupResult(
                index=idx,
                name=grp.name,
                sidecar=grp.sidecar,
                campaign=eff_campaign,
                outcomes=list(grp.outcomes),
                min_runs=grp.min_runs,
                outputs_required=grp.outputs,
                max_age_seconds=eff_ttl,
                matched_count=count,
                matched_run_ids=[r.id for r in runs_in_group],
                status="failed" if grp_errors else "passed",
                skipped_ttl=False,
                ttl_checked=ttl_checked,
                outputs_checked=outputs_checked,
                approval_checked=approval_checked,
                errors=grp_errors,
                error_codes=grp_codes,
            )
        )

    primary_code = top_codes[0] if top_codes else None
    report = ClosingReport(
        ok=len(top_errors) == 0,
        spec_path=str(spec.source_path) if spec.source_path else None,
        item=spec.item,
        dry_run=dry_run,
        checked_at=now_utc.isoformat(),
        total_matched_runs=total_matched,
        skipped_empty_optional_groups=skipped_empty_optional,
        groups=group_results,
        errors=top_errors,
        error_code=primary_code,
    )
    if not report.ok and raise_on_error:
        _raise_for_code(primary_code, "; ".join(top_errors))
    return report


def _build_dry_run_spec(spec: ClosingSpec, *, group_index: int | None) -> ClosingSpec:
    """Scale ``[[run]]`` min_runs down to 1-unit dry-run thresholds while keeping ``min_runs=0`` optional."""
    if group_index is not None:
        if group_index < 0 or group_index >= len(spec.groups):
            raise ClosingSpecError(
                f"group_index={group_index} out of range (0..{len(spec.groups) - 1})"
            )
        scaled = tuple(
            replace(grp, min_runs=1 if grp.index == group_index else 0)
            for grp in spec.groups
        )
    else:
        scaled = tuple(
            replace(grp, min_runs=min(grp.min_runs, 1))
            for grp in spec.groups
        )
    return ClosingSpec(
        groups=scaled,
        item=spec.item,
        campaign=spec.campaign,
        project_slug=spec.project_slug,
        max_age_seconds=spec.max_age_seconds,
        require_clean_git=spec.require_clean_git,
        source_path=spec.source_path,
        raw=spec.raw,
    )


def verify_closing_dry_run(
    spec_or_path: ClosingSpec | Path | str,
    *,
    catalog_dir: Path | str | None = None,
    project_root: Path | str | None = None,
    project_slug: str | None = None,
    group_index: int | None = None,
    run_ids: Sequence[str] | None = None,
    ttl_hours: float | None = None,
    max_age_seconds: float | None = None,
    now: datetime | None = None,
    approval_checker: ApprovalChecker | None = None,
    worktree_root: Path | str | None = None,
    require_clean_git: bool = False,
    raise_on_error: bool = False,
) -> ClosingReport:
    """Verify 1-unit closing constraints against a closing TOML spec.

    When ``group_index`` is given, that group requires ``min_runs = 1`` and all
    other groups become optional (``min_runs = 0``), still failing closed if
    populated. Otherwise every required group (``min_runs > 1``) is clamped to
    ``min_runs = 1`` while preserving ``min_runs = 0`` empty-skip semantics.
    """
    spec = _ensure_spec(spec_or_path)
    dry_spec = _build_dry_run_spec(spec, group_index=group_index)
    return verify_closing(
        dry_spec,
        catalog_dir=catalog_dir,
        project_root=project_root,
        project_slug=project_slug,
        run_ids=run_ids,
        ttl_hours=ttl_hours,
        max_age_seconds=max_age_seconds,
        now=now,
        approval_checker=approval_checker,
        worktree_root=worktree_root,
        require_clean_git=require_clean_git,
        dry_run=True,
        raise_on_error=raise_on_error,
    )


def _resolve_dry_run_target_index(spec: ClosingSpec, group_index: int | None) -> int:
    if group_index is not None:
        if group_index < 0 or group_index >= len(spec.groups):
            raise ClosingSpecError(
                f"group_index={group_index} out of range (0..{len(spec.groups) - 1})"
            )
        return group_index
    for grp in spec.groups:
        if grp.min_runs > 0:
            return grp.index
    return 0


def run_closing_dry_run(
    spec_or_path: ClosingSpec | Path | str,
    *,
    script_path: str | Path | None = None,
    args: Sequence[str] = (),
    run_id: str | None = None,
    group_index: int | None = None,
    catalog_dir: Path | str | None = None,
    project_root: Path | str | None = None,
    project_slug: str | None = None,
    sidecar_path: str | Path | None = None,
    campaign_id: str | None = None,
    output_paths: Sequence[str] = (),
    tags: Sequence[str] = (),
    no_sidecar: bool = False,
    allow_stale: bool = False,
    ttl_hours: float | None = None,
    max_age_seconds: float | None = None,
    now: datetime | None = None,
    approval_checker: ApprovalChecker | None = None,
    worktree_root: Path | str | None = None,
    require_clean_git: bool = False,
    raise_on_error: bool = False,
) -> ClosingDryRunResult:
    """Execute a 1-unit smoke/unit run (if ``script_path`` given) and verify it via closing checks."""
    spec = _ensure_spec(spec_or_path)
    target_idx = _resolve_dry_run_target_index(spec, group_index)
    target_group = spec.groups[target_idx]
    eff_project_root = _infer_project_root(spec, project_root)
    eff_catalog_dir = _resolve_catalog_dir(catalog_dir, eff_project_root)

    if script_path is not None and str(script_path):
        script = Path(script_path)
        if not script.is_absolute() and eff_project_root is not None and (eff_project_root / script).exists():
            script = eff_project_root / script
        if not script.is_file():
            err_msg = f"Dry-run script not found: {script}"
            if raise_on_error:
                raise ClosingDryRunError(err_msg)
            return ClosingDryRunResult(
                ok=False,
                executed=False,
                run_id=None,
                exit_code=None,
                group_index=target_idx,
                report=None,
                errors=[err_msg],
                error_code=BathosErrorCode.CLOSING_DRY_RUN_FAILED.value,
            )

        eff_sidecar: str | Path | None = sidecar_path
        if eff_sidecar is None and target_group.sidecar:
            sc_file = _resolve_sidecar_file(target_group.sidecar, eff_project_root, spec)
            eff_sidecar = sc_file if sc_file is not None else target_group.sidecar

        eff_campaign: str | None = campaign_id
        spec_or_grp_campaign = target_group.campaign or spec.campaign
        if eff_campaign is None and spec_or_grp_campaign:
            try:
                resolved_ids = _resolve_campaign_ids(
                    spec_or_grp_campaign, eff_project_root, eff_catalog_dir, spec=spec
                )
            except ClosingVerificationError as exc:
                if raise_on_error:
                    raise ClosingDryRunError(str(exc)) from exc
                return ClosingDryRunResult(
                    ok=False,
                    executed=False,
                    run_id=None,
                    exit_code=None,
                    group_index=target_idx,
                    report=None,
                    errors=[str(exc)],
                    error_code=BathosErrorCode.CLOSING_VERIFICATION_FAILED.value,
                )
            # Prefer a resolved non-path campaign id when campaign TOML was supplied
            non_path = [cid for cid in resolved_ids if not cid.endswith(".toml")]
            eff_campaign = sorted(non_path)[0] if non_path else spec_or_grp_campaign

        eff_slug = project_slug or target_group.project_slug or spec.project_slug
        if not eff_slug:
            eff_slug = os.environ.get("BTH_PROJECT_SLUG") or ""
        if not eff_slug and eff_project_root is not None:
            cfg_p = find_project_config(eff_project_root)
            if cfg_p is not None:
                eff_slug = load_project_config(cfg_p).slug
        if not eff_slug:
            eff_slug = "default"

        argv = [sys.executable, str(script), *args] if script.suffix == ".py" else [str(script), *args]
        merged_tags = list(dict.fromkeys([*tags, "closing-dry-run"]))

        token = run_uuid_var.set("")
        try:
            exit_code = run_script(
                argv=argv,
                project_slug=eff_slug,
                catalog_dir=eff_catalog_dir,
                output_paths=list(output_paths),
                tags=merged_tags,
                cwd=eff_project_root,
                no_sidecar=no_sidecar,
                sidecar_path=eff_sidecar,
                allow_stale=allow_stale,
                campaign_id=eff_campaign,
            )
            executed_run_id = run_uuid_var.get("") or None
        finally:
            run_uuid_var.reset(token)

        if not executed_run_id:
            err_msg = f"1-unit dry-run script did not produce a catalog run (exit_code={exit_code})"
            if raise_on_error:
                raise ClosingDryRunError(err_msg)
            return ClosingDryRunResult(
                ok=False,
                executed=True,
                run_id=None,
                exit_code=exit_code,
                group_index=target_idx,
                report=None,
                errors=[err_msg],
                error_code=BathosErrorCode.CLOSING_DRY_RUN_FAILED.value,
            )

        if not is_log_mode(eff_catalog_dir):
            compact(eff_catalog_dir)

        try:
            report = verify_closing_dry_run(
                spec,
                catalog_dir=eff_catalog_dir,
                project_root=eff_project_root,
                project_slug=project_slug,
                group_index=target_idx,
                run_ids=[executed_run_id],
                ttl_hours=ttl_hours,
                max_age_seconds=max_age_seconds,
                now=now,
                approval_checker=approval_checker,
                worktree_root=worktree_root,
                require_clean_git=require_clean_git,
                raise_on_error=False,
            )
        except BathosError as exc:
            if raise_on_error:
                raise ClosingDryRunError(str(exc)) from exc
            return ClosingDryRunResult(
                ok=False,
                executed=True,
                run_id=executed_run_id,
                exit_code=exit_code,
                group_index=target_idx,
                report=None,
                errors=[str(exc)],
                error_code=BathosErrorCode.CLOSING_DRY_RUN_FAILED.value,
            )

        unexpected_nonzero = exit_code != 0 and target_group.outcomes == ("pass",)
        if not report.ok or unexpected_nonzero:
            errors = list(report.errors)
            if unexpected_nonzero and not errors:
                errors.append(f"1-unit dry-run script exited with status {exit_code}")
            code = report.error_code or BathosErrorCode.CLOSING_DRY_RUN_FAILED.value
            if raise_on_error:
                raise ClosingDryRunError("; ".join(errors))
            return ClosingDryRunResult(
                ok=False,
                executed=True,
                run_id=executed_run_id,
                exit_code=exit_code,
                group_index=target_idx,
                report=report,
                errors=errors,
                error_code=code,
            )

        return ClosingDryRunResult(
            ok=True,
            executed=True,
            run_id=executed_run_id,
            exit_code=exit_code,
            group_index=target_idx,
            report=report,
            errors=[],
            error_code=None,
        )

    # Verification-only dry-run (against an explicit run_id or existing catalog runs).
    try:
        report = verify_closing_dry_run(
            spec,
            catalog_dir=eff_catalog_dir,
            project_root=eff_project_root,
            project_slug=project_slug,
            group_index=target_idx if run_id else group_index,
            run_ids=[run_id] if run_id else None,
            ttl_hours=ttl_hours,
            max_age_seconds=max_age_seconds,
            now=now,
            approval_checker=approval_checker,
            worktree_root=worktree_root,
            require_clean_git=require_clean_git,
            raise_on_error=raise_on_error,
        )
    except BathosError as exc:
        if raise_on_error:
            raise
        return ClosingDryRunResult(
            ok=False,
            executed=False,
            run_id=run_id,
            exit_code=None,
            group_index=target_idx,
            report=None,
            errors=[str(exc)],
            error_code=BathosErrorCode.CLOSING_DRY_RUN_FAILED.value,
        )

    return ClosingDryRunResult(
        ok=report.ok,
        executed=False,
        run_id=run_id,
        exit_code=None,
        group_index=target_idx,
        report=report,
        errors=list(report.errors),
        error_code=report.error_code,
    )


__all__ = [
    "ApprovalCheckResult",
    "ApprovalChecker",
    "ClosingApprovalContext",
    "ClosingDryRunResult",
    "ClosingGroupResult",
    "ClosingReport",
    "ClosingRunGroup",
    "ClosingSpec",
    "load_closing_spec",
    "parse_closing_spec",
    "run_closing_dry_run",
    "verify_closing",
    "verify_closing_dry_run",
]
