from __future__ import annotations

import logging
import math
import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from bathos.errors import CampaignApprovalError, DirectionConfigError, RatchetConfigError

logger = logging.getLogger(__name__)

PROJECTS_REGISTRY = Path.home() / ".bth" / "projects.toml"


@dataclass
class ProjectConfig:
    slug: str
    root: Path
    catalog_dir: Path = field(default_factory=lambda: Path.home() / ".bth" / "catalog")
    remotes: dict[str, dict] = field(default_factory=dict)
    slurm: dict = field(default_factory=dict)
    sync_filter: str = "project_slug"
    claim: dict = field(default_factory=dict)
    #: [obligations] — per-trigger opt-in for the §5 post-mortem obligation triggers,
    #: plus `enforce`. Lives in .bth.toml so the setting is versioned and reaches SLURM
    #: jobs, which read the same file; a shell-only env var would be honoured locally and
    #: silently skipped on the cluster. Env vars still override (see obligations.py).
    obligations: dict = field(default_factory=dict)
    campaign: dict = field(default_factory=dict)
    direction: dict = field(default_factory=dict)
    ratchet: dict = field(default_factory=dict)


@dataclass(frozen=True)
class DirectionConfig:
    """Project-level `[direction]` thresholds and gate toggles in `.bth.toml` (#3353)."""

    headroom_intermediate_limit_n: int = 2
    max_open_days: float = 30.0
    stale_idle_days: float = 14.0
    circling_reopen_limit_k: int = 2
    strict_headroom_gate: bool = True
    strict_negative_conclude: bool = False
    strict_circling_gate: bool = False
    ignore_arm_globs: tuple[str, ...] = ()


_DIRECTION_PROJECT_KEYS: frozenset[str] = frozenset(
    {
        "headroom_intermediate_limit_n",
        "max_open_days",
        "stale_idle_days",
        "circling_reopen_limit_k",
        "strict_headroom_gate",
        "strict_negative_conclude",
        "strict_circling_gate",
        "ignore_arm_globs",
    }
)
_DIRECTION_SIDECAR_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "avenue_id",
        "arm_id",
        "target_metric",
        "metric_role",
        "end_metric",
        "headroom_run_id",
        "headroom_waiver",
        "headroom_waiver_owner",
        "is_headroom_run",
        "headroom_baseline_arm",
        "headroom_oracle_arm",
        "scope_n",
        "scope_model",
        "scope_regime",
        "scope_change",
    }
)


def _pos_int_config(raw: object, key: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise DirectionConfigError(
            f"[direction].{key} must be a positive integer (not bool), got {raw!r}"
        )
    return int(raw)


def _pos_float_config(raw: object, key: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise DirectionConfigError(
            f"[direction].{key} must be a positive finite number (not bool), got {raw!r}"
        )
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise DirectionConfigError(
            f"[direction].{key} must be > 0 and finite, got {raw!r}"
        )
    return val


def _bool_config(raw: object, key: str) -> bool:
    if not isinstance(raw, bool):
        raise DirectionConfigError(f"[direction].{key} must be a boolean, got {raw!r}")
    return raw


def parse_direction_config(section: object) -> DirectionConfig:
    """Validate and normalize `.bth.toml [direction]` project configuration."""
    if section is None:
        return DirectionConfig()
    if not isinstance(section, dict):
        raise DirectionConfigError("[direction] in .bth.toml must be a TOML table")
    sidecar_keys = sorted(set(section) & _DIRECTION_SIDECAR_ONLY_KEYS)
    if sidecar_keys:
        raise DirectionConfigError(
            f"[direction] in .bth.toml cannot contain sidecar-only key(s) {sidecar_keys}; "
            "declare those in per-script <stem>.bth.toml sidecars"
        )
    unknown = sorted(set(section) - _DIRECTION_PROJECT_KEYS)
    if unknown:
        raise DirectionConfigError(
            f"[direction] in .bth.toml has unknown key(s) {unknown}; "
            f"allowed: {sorted(_DIRECTION_PROJECT_KEYS)}"
        )

    limit_n = (
        _pos_int_config(section["headroom_intermediate_limit_n"], "headroom_intermediate_limit_n")
        if "headroom_intermediate_limit_n" in section
        else 2
    )
    max_open = (
        _pos_float_config(section["max_open_days"], "max_open_days")
        if "max_open_days" in section
        else 30.0
    )
    stale_idle = (
        _pos_float_config(section["stale_idle_days"], "stale_idle_days")
        if "stale_idle_days" in section
        else 14.0
    )
    limit_k = (
        _pos_int_config(section["circling_reopen_limit_k"], "circling_reopen_limit_k")
        if "circling_reopen_limit_k" in section
        else 2
    )
    strict_headroom = (
        _bool_config(section["strict_headroom_gate"], "strict_headroom_gate")
        if "strict_headroom_gate" in section
        else True
    )
    strict_neg = (
        _bool_config(section["strict_negative_conclude"], "strict_negative_conclude")
        if "strict_negative_conclude" in section
        else False
    )
    strict_circling = (
        _bool_config(section["strict_circling_gate"], "strict_circling_gate")
        if "strict_circling_gate" in section
        else False
    )
    globs: tuple[str, ...] = ()
    if "ignore_arm_globs" in section:
        raw_globs = section["ignore_arm_globs"]
        if not isinstance(raw_globs, list) or not all(
            isinstance(g, str) and g.strip() for g in raw_globs
        ):
            raise DirectionConfigError(
                "[direction].ignore_arm_globs must be a list of non-empty strings"
            )
        globs = tuple(g.strip() for g in raw_globs)

    return DirectionConfig(
        headroom_intermediate_limit_n=limit_n,
        max_open_days=max_open,
        stale_idle_days=stale_idle,
        circling_reopen_limit_k=limit_k,
        strict_headroom_gate=strict_headroom,
        strict_negative_conclude=strict_neg,
        strict_circling_gate=strict_circling,
        ignore_arm_globs=globs,
    )


@dataclass(frozen=True)
class RatchetConfig:
    """Project-level `[ratchet]` thresholds and gate toggles in `.bth.toml` (#4023)."""

    enabled: bool = False
    enforce: bool = False
    max_margin_burn_warn: float = 0.10
    max_margin_burn_gate: float = 0.15
    max_utilization_warn: float = 0.80
    max_utilization_gate: float | None = None
    max_remaining_burn_warn: float | None = None
    max_remaining_burn_gate: float | None = None


_RATCHET_PROJECT_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "enforce",
        "max_margin_burn_warn",
        "max_margin_burn_gate",
        "max_utilization_warn",
        "max_utilization_gate",
        "max_remaining_burn_warn",
        "max_remaining_burn_gate",
    }
)
_RATCHET_SIDECAR_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "baseline_ref",
        "objective",
        "objective_direction",
        "gates",
        "justification",
        "justification_owner",
    }
)


def _ratchet_float(raw: object, key: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RatchetConfigError(f"[ratchet].{key} must be a finite number (not bool), got {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise RatchetConfigError(f"[ratchet].{key} must be finite, got {raw!r}")
    return val


def _ratchet_bool(raw: object, key: str) -> bool:
    if not isinstance(raw, bool):
        raise RatchetConfigError(f"[ratchet].{key} must be a boolean, got {raw!r}")
    return raw


def parse_ratchet_config(section: object) -> RatchetConfig:
    """Validate and normalize `.bth.toml [ratchet]` project configuration (#4023)."""
    if section is None:
        return RatchetConfig()
    if not isinstance(section, dict):
        raise RatchetConfigError("[ratchet] in .bth.toml must be a TOML table")
    sidecar_keys = sorted(set(section) & _RATCHET_SIDECAR_ONLY_KEYS)
    if sidecar_keys:
        raise RatchetConfigError(
            f"[ratchet] in .bth.toml cannot contain sidecar-only key(s) {sidecar_keys}; "
            "declare those in per-script <stem>.bth.toml sidecars"
        )
    unknown = sorted(set(section) - _RATCHET_PROJECT_KEYS)
    if unknown:
        raise RatchetConfigError(
            f"[ratchet] in .bth.toml has unknown key(s) {unknown}; "
            f"allowed: {sorted(_RATCHET_PROJECT_KEYS)}"
        )

    enabled = _ratchet_bool(section["enabled"], "enabled") if "enabled" in section else False
    enforce = _ratchet_bool(section["enforce"], "enforce") if "enforce" in section else False

    burn_warn = (
        _ratchet_float(section["max_margin_burn_warn"], "max_margin_burn_warn")
        if "max_margin_burn_warn" in section
        else 0.10
    )
    burn_gate = (
        _ratchet_float(section["max_margin_burn_gate"], "max_margin_burn_gate")
        if "max_margin_burn_gate" in section
        else 0.15
    )
    if burn_warn < 0.0:
        raise RatchetConfigError(f"[ratchet].max_margin_burn_warn must be >= 0.0, got {burn_warn}")
    if burn_gate <= 0.0:
        raise RatchetConfigError(f"[ratchet].max_margin_burn_gate must be > 0.0, got {burn_gate}")
    if burn_warn > burn_gate:
        raise RatchetConfigError(
            f"[ratchet].max_margin_burn_warn ({burn_warn}) cannot exceed "
            f"max_margin_burn_gate ({burn_gate})"
        )

    util_warn = (
        _ratchet_float(section["max_utilization_warn"], "max_utilization_warn")
        if "max_utilization_warn" in section
        else 0.80
    )
    if not (0.0 < util_warn <= 1.0):
        raise RatchetConfigError(
            f"[ratchet].max_utilization_warn must be in (0.0, 1.0], got {util_warn}"
        )

    util_gate: float | None = None
    if "max_utilization_gate" in section:
        util_gate = _ratchet_float(section["max_utilization_gate"], "max_utilization_gate")
        if not (util_warn <= util_gate <= 1.0):
            raise RatchetConfigError(
                f"[ratchet].max_utilization_gate ({util_gate}) must satisfy "
                f"max_utilization_warn ({util_warn}) <= max_utilization_gate <= 1.0"
            )

    rem_warn: float | None = None
    if "max_remaining_burn_warn" in section:
        rem_warn = _ratchet_float(section["max_remaining_burn_warn"], "max_remaining_burn_warn")
        if not (0.0 <= rem_warn <= 1.0):
            raise RatchetConfigError(
                f"[ratchet].max_remaining_burn_warn must be in [0.0, 1.0], got {rem_warn}"
            )

    rem_gate: float | None = None
    if "max_remaining_burn_gate" in section:
        rem_gate = _ratchet_float(section["max_remaining_burn_gate"], "max_remaining_burn_gate")
        if not (0.0 < rem_gate <= 1.0):
            raise RatchetConfigError(
                f"[ratchet].max_remaining_burn_gate must be in (0.0, 1.0], got {rem_gate}"
            )
    if rem_warn is not None and rem_gate is not None and rem_warn > rem_gate:
        raise RatchetConfigError(
            f"[ratchet].max_remaining_burn_warn ({rem_warn}) cannot exceed "
            f"max_remaining_burn_gate ({rem_gate})"
        )

    return RatchetConfig(
        enabled=enabled,
        enforce=enforce,
        max_margin_burn_warn=burn_warn,
        max_margin_burn_gate=burn_gate,
        max_utilization_warn=util_warn,
        max_utilization_gate=util_gate,
        max_remaining_burn_warn=rem_warn,
        max_remaining_burn_gate=rem_gate,
    )


def load_ratchet_config(repo_root: Path | str | None = None) -> RatchetConfig:
    """Load `.bth.toml [ratchet]` from *repo_root* (or nearest `.bth.toml`)."""
    cfg_path: Path | None
    if repo_root is not None:
        candidate = Path(repo_root) / ".bth.toml"
        cfg_path = candidate if candidate.is_file() else find_project_config(Path(repo_root))
    else:
        cfg_path = find_project_config()
    if cfg_path is None or not cfg_path.is_file():
        return RatchetConfig()
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RatchetConfigError(f"cannot parse {cfg_path}: {exc}") from exc
    if "ratchet" not in data:
        return RatchetConfig()
    try:
        return parse_ratchet_config(data.get("ratchet"))
    except RatchetConfigError as exc:
        raise RatchetConfigError(f"{cfg_path}: {exc}") from exc


def ratchet_enforce_enabled(workspace_root: Path | str | None = None) -> bool:
    """Return True if margin-burn conclude enforcement is enabled via BTH_RATCHET_ENFORCE=1 or `[ratchet] enforce = true`."""
    return resolve_flag("BTH_RATCHET_ENFORCE", "ratchet", "enforce", workspace_root, default=False)


def load_direction_config(repo_root: Path | str | None = None) -> DirectionConfig:
    """Load `.bth.toml [direction]` from *repo_root* (or nearest `.bth.toml`)."""
    cfg_path: Path | None
    if repo_root is not None:
        candidate = Path(repo_root) / ".bth.toml"
        cfg_path = candidate if candidate.is_file() else find_project_config(Path(repo_root))
    else:
        cfg_path = find_project_config()
    if cfg_path is None or not cfg_path.is_file():
        return DirectionConfig()
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DirectionConfigError(f"cannot parse {cfg_path}: {exc}") from exc
    if "direction" not in data:
        return DirectionConfig()
    try:
        return parse_direction_config(data.get("direction"))
    except DirectionConfigError as exc:
        raise DirectionConfigError(f"{cfg_path}: {exc}") from exc


@dataclass(frozen=True)
class CampaignApprovalConfig:
    """Configuration for `[campaign.approval]` in `.bth.toml` (#3633)."""

    approvals_dir: str = "campaigns/approvals"
    campaigns_dir: str = "campaigns"
    tag_prefix: str = "ae-approved"
    default_ttl_days: float = 30.0

    @property
    def gates_dir(self) -> str:
        return f"{self.approvals_dir}/gates"

    @property
    def owner_rel(self) -> str:
        return f"{self.approvals_dir}/gates/OWNER"


_CAMPAIGN_APPROVAL_KEYS = frozenset(
    {"approvals_dir", "campaigns_dir", "tag_prefix", "default_ttl_days"}
)


def _validate_rel_config_dir(raw: object, key: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise CampaignApprovalError(f"[campaign.approval].{key} must be a non-empty string")
    if "\\" in raw or raw.startswith("/") or raw.endswith("/"):
        raise CampaignApprovalError(
            f"[campaign.approval].{key} ({raw!r}) must be a relative posix path without leading/trailing '/' or '\\'"
        )
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CampaignApprovalError(
            f"[campaign.approval].{key} ({raw!r}) must not contain empty, '.', or '..' components"
        )
    return posixpath.normpath(raw)


def parse_campaign_approval_config(section: object) -> CampaignApprovalConfig:
    """Validate and normalize `.bth.toml [campaign.approval]` fail-closed."""
    if section is None:
        return CampaignApprovalConfig()
    if not isinstance(section, dict):
        raise CampaignApprovalError("[campaign.approval] must be a TOML table")
    unknown = sorted(set(section) - _CAMPAIGN_APPROVAL_KEYS)
    if unknown:
        raise CampaignApprovalError(
            f"[campaign.approval] has unknown key(s) {unknown}; "
            f"supported keys are {sorted(_CAMPAIGN_APPROVAL_KEYS)}"
        )

    approvals_dir = (
        _validate_rel_config_dir(section["approvals_dir"], "approvals_dir")
        if "approvals_dir" in section
        else "campaigns/approvals"
    )
    campaigns_dir = (
        _validate_rel_config_dir(section["campaigns_dir"], "campaigns_dir")
        if "campaigns_dir" in section
        else "campaigns"
    )

    if "tag_prefix" in section:
        raw_tag = section["tag_prefix"]
        if (
            not isinstance(raw_tag, str)
            or not raw_tag.strip()
            or raw_tag != raw_tag.strip()
            or raw_tag.startswith("/")
            or raw_tag.endswith("/")
            or any(ch.isspace() for ch in raw_tag)
            or ".." in raw_tag
            or "@{" in raw_tag
        ):
            raise CampaignApprovalError(
                f"[campaign.approval].tag_prefix ({raw_tag!r}) must be a valid non-empty git ref prefix"
            )
        tag_prefix = raw_tag
    else:
        tag_prefix = "ae-approved"

    if "default_ttl_days" in section:
        raw_ttl = section["default_ttl_days"]
        if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, (int, float)):
            raise CampaignApprovalError(
                f"[campaign.approval].default_ttl_days must be a positive finite number, got {raw_ttl!r}"
            )
        ttl_val = float(raw_ttl)
        if not math.isfinite(ttl_val) or ttl_val <= 0:
            raise CampaignApprovalError(
                f"[campaign.approval].default_ttl_days must be > 0 and finite, got {raw_ttl!r}"
            )
        default_ttl_days = ttl_val
    else:
        default_ttl_days = 30.0

    return CampaignApprovalConfig(
        approvals_dir=approvals_dir,
        campaigns_dir=campaigns_dir,
        tag_prefix=tag_prefix,
        default_ttl_days=default_ttl_days,
    )


def load_campaign_approval_config(repo_root: Path | str | None = None) -> CampaignApprovalConfig:
    """Load `.bth.toml [campaign.approval]` from *repo_root* (or nearest `.bth.toml`), fail-closed."""
    if repo_root is not None:
        cfg_path = Path(repo_root) / ".bth.toml"
        if not cfg_path.is_file():
            return CampaignApprovalConfig()
    else:
        found = find_project_config()
        if found is None:
            return CampaignApprovalConfig()
        cfg_path = found

    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CampaignApprovalError(f"Cannot parse {cfg_path}: {exc}") from exc

    campaign_tbl = data.get("campaign")
    if campaign_tbl is None:
        return CampaignApprovalConfig()
    if not isinstance(campaign_tbl, dict):
        raise CampaignApprovalError(f"{cfg_path}: [campaign] must be a TOML table")
    unknown_camp = sorted(set(campaign_tbl) - {"approval"})
    if unknown_camp:
        raise CampaignApprovalError(
            f"{cfg_path}: [campaign] has unknown key(s) {unknown_camp}; only 'approval' is supported"
        )
    return parse_campaign_approval_config(campaign_tbl.get("approval"))


def default_catalog_dir() -> Path:
    return Path.home() / ".bth" / "catalog"


_TRUE = ("1", "true", "yes")
_FALSE = ("0", "false", "no")


def env_override(name: str) -> bool | None:
    """Tri-state read of a boolean env flag: True / False / None (unset or unrecognised).

    A set-but-false value must be able to turn a config-enabled flag OFF, so this cannot
    collapse to a plain truthiness test — otherwise `BTH_X=0` would silently mean "fall
    through to config", i.e. still enabled, which is the opposite of what an override is for.
    An unrecognised value returns None rather than False so garbage is not read as a
    deliberate "off" that beats a considered config setting.
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in _TRUE:
        return True
    if val in _FALSE:
        return False
    return None


def resolve_flag(
    env_name: str,
    section: str,
    key: str,
    workspace_root: Path | str | None = None,
    default: bool = False,
) -> bool:
    """Resolve a boolean gate: env var (both directions) → `.bth.toml [section] key` → `default`.

    Single implementation so the obligation triggers and the review-coverage gate cannot
    drift apart on the subtle half (the tri-state env read above).

    The config file is the durable home for these settings: a SLURM job reads the same
    `.bth.toml`, whereas a shell-only export is honoured locally and silently skipped on the
    cluster. A malformed or missing config resolves to `default` (False unless a caller opts a
    gate in by default, as the `near_bound` obligation does) rather than raising mid-run.
    """
    override = env_override(env_name)
    if override is not None:
        return override
    try:
        cfg_path = find_project_config(Path(workspace_root) if workspace_root else None)
        if cfg_path is None:
            return default
        return bool(getattr(load_project_config(cfg_path), section, {}).get(key, default))
    except Exception:
        return default


def find_project_config(start: Path | None = None) -> Path | None:
    if start is None:
        start = Path.cwd()
    for directory in [start, *start.parents]:
        candidate = directory / ".bth.toml"
        if candidate.exists():
            return candidate
    return None


class EnforcementConfigError(ValueError):
    """``.bth.toml [enforcement]`` is unreadable or invalid.

    Raised and never swallowed: a typo in a setting that ADDS enforcement must not silently leave the gate off
    (the failure class behind protamer debt #1960 / bathos #2210 -- the gate is fail-open for any directory not named).
    """


_ENFORCEMENT_KEYS = frozenset({"dirs"})


def parse_enforcement(
    section: object,
) -> tuple[frozenset[str], tuple[tuple[str, ...], ...]]:
    """Validate an ``[enforcement]`` table -> (component names, project-root-relative prefixes).

    ``dirs`` entries are additive to ``bathos.sidecar.ENFORCED_DIRS``. An entry without ``/`` is a path COMPONENT name
    (matched anywhere below the project root); an entry with ``/`` is a project-root-relative PREFIX, so ``scripts/method``
    does not match ``scripts/methodology`` or ``vendor/scripts/method``. Ambiguous or escaping entries (empty, absolute,
    ``.``/``..``, backslash, doubled or trailing ``/``) are rejected rather than guessed at.
    """
    if section is None:
        return frozenset(), ()
    if not isinstance(section, dict):
        raise EnforcementConfigError("[enforcement] must be a table")
    unknown = sorted(set(section) - _ENFORCEMENT_KEYS)
    if unknown:
        raise EnforcementConfigError(
            f"[enforcement] has unknown key(s) {unknown}; the only supported key is 'dirs'"
        )
    dirs = section.get("dirs", [])
    if not isinstance(dirs, list):
        raise EnforcementConfigError("[enforcement] dirs must be a list of strings")
    names: set[str] = set()
    prefixes: list[tuple[str, ...]] = []
    for entry in dirs:
        if not isinstance(entry, str) or not entry or entry != entry.strip():
            raise EnforcementConfigError(
                f"[enforcement] dirs entry {entry!r} must be a non-empty string without surrounding whitespace"
            )
        if "\\" in entry or entry.startswith("/") or entry.endswith("/"):
            raise EnforcementConfigError(
                f"[enforcement] dirs entry {entry!r} must be a relative posix path without a leading or trailing '/' or any backslash"
            )
        parts = tuple(entry.split("/"))
        if any(part in ("", ".", "..") for part in parts):
            raise EnforcementConfigError(
                f"[enforcement] dirs entry {entry!r} must not contain empty, '.' or '..' components"
            )
        if len(parts) == 1:
            names.add(entry)
        elif parts not in prefixes:
            prefixes.append(parts)
    return frozenset(names), tuple(prefixes)


_GATE_KEYS = frozenset({"requires_enforce_after"})


def _parse_requires_enforce_after(value: object, cfg_path: Path) -> date:
    """Validate ``[gate] requires_enforce_after``: a TOML date or a strict ``YYYY-MM-DD`` string."""
    if isinstance(value, datetime):
        # A TOML date-time is not a date; refuse it rather than silently truncating the time.
        raise EnforcementConfigError(
            f"{cfg_path}: [gate] requires_enforce_after must be a date (YYYY-MM-DD), not a date-time"
        )
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise EnforcementConfigError(
        f'{cfg_path}: [gate] requires_enforce_after must be a TOML date or a "YYYY-MM-DD" '
        f"string, got {value!r}"
    )


def _read_gate_table(cfg_path: Path) -> dict | None:
    """The ``[gate]`` table of one ``.bth.toml``, or None when it declares none.

    Raises :class:`EnforcementConfigError` on an unreadable file, a non-table ``[gate]``, or unknown keys. A
    config that cannot be parsed is tolerated (None) unless it mentions ``requires_enforce_after``.
    """
    try:
        raw = cfg_path.read_bytes()
    except OSError as e:
        raise EnforcementConfigError(f"cannot read {cfg_path}: {e}") from e
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        if b"requires_enforce_after" in raw.lower():
            raise EnforcementConfigError(f"cannot parse {cfg_path}: {e}") from e
        logger.warning("cannot parse %s (%s); no [gate] setting is applied", cfg_path, e)
        return None
    gate = data.get("gate")
    if gate is None:
        return None
    if not isinstance(gate, dict):
        raise EnforcementConfigError(f"{cfg_path}: [gate] must be a table")
    unknown = sorted(set(gate) - _GATE_KEYS)
    if unknown:
        raise EnforcementConfigError(
            f"{cfg_path}: [gate] has unknown key(s) {unknown}; the only supported key is "
            "'requires_enforce_after'"
        )
    return gate


def _git_root(start: Path) -> Path | None:
    """The nearest directory at or above ``start`` that holds a ``.git`` entry, or None."""
    for directory in [start, *start.parents]:
        if (directory / ".git").exists():
            return directory
    return None


def load_requires_enforce_after(start: Path) -> date | None:
    """The ``[gate] requires_enforce_after`` cutoff for a path, or None if unset.

    The cutoff is the date from which ``[requires]``/``[budget]`` violations block at validation, ablation and production
    stages (spec 261016 B2). It has no default: unset means warn-only. A malformed value, unknown ``[gate]`` key, or
    a config that cannot be parsed while mentioning ``requires_enforce_after`` raises :class:`EnforcementConfigError`
    (fail closed). A config that never mentions the key is tolerated and reads as unset, as ``[enforcement]`` does.

    The cutoff is project policy, so the OUTERMOST ``.bth.toml`` that declares ``[gate]`` within the git repository
    wins (searched from ``start`` up to the git root; with no git root, only the nearest config is consulted). When
    that is not the nearest ``.bth.toml``, a warning names both files.
    """
    start_abs = Path(os.path.abspath(start))
    nearest = find_project_config(start_abs)
    if nearest is None:
        return None
    candidates = [nearest]
    root = _git_root(nearest.parent)
    if root is not None and root != nearest.parent:
        for directory in nearest.parent.parents:
            candidate = directory / ".bth.toml"
            if candidate.exists():
                candidates.append(candidate)
            if directory == root:
                break
    declaring: list[tuple[Path, dict]] = []
    for cfg in candidates:
        gate = _read_gate_table(cfg)
        if gate is not None:
            declaring.append((cfg, gate))
    if not declaring:
        return None
    chosen_path, gate = declaring[-1]
    if chosen_path != nearest:
        logger.warning(
            "%s does not set [gate]; using [gate] requires_enforce_after from %s (the outermost "
            "declaration within the repository)",
            nearest,
            chosen_path,
        )
    if "requires_enforce_after" not in gate:
        return None
    return _parse_requires_enforce_after(gate["requires_enforce_after"], chosen_path)


def load_enforcement(
    script_path: Path,
) -> tuple[frozenset[str], tuple[tuple[str, ...], ...], Path | None]:
    """The project's configured extra enforcement dirs for ``script_path`` -> (names, prefixes, project root).

    The project is found by walking up from the script to the NEAREST ``.bth.toml`` (the same rule as everywhere else in bathos: a nested
    ``.bth.toml`` without ``[enforcement]`` is its own project and hides an outer one's dirs). No config file, or no ``[enforcement]``
    table, is the built-in behaviour (empty result). An invalid ``[enforcement]`` table raises :class:`EnforcementConfigError`. A config
    that cannot be PARSED raises only if the file mentions ``enforcement`` (it evidently intended to opt in); otherwise it is logged and
    treated as the built-in behaviour, because bathos has always tolerated a broken project config and a project that never asked for
    this must not start having every run refused. An unreadable file is logged and treated the same way.
    """
    cfg_path = find_project_config(Path(os.path.abspath(script_path)).parent)
    if cfg_path is None:
        return frozenset(), (), None
    try:
        raw = cfg_path.read_bytes()
    except OSError as e:
        # Unreadable, so we cannot tell whether it opted in. Bathos has always tolerated an unreadable project config; keep that.
        logger.warning(
            "cannot read %s, so any [enforcement] setting in it is NOT applied: %s", cfg_path, e
        )
        return frozenset(), (), None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        # case-insensitive: a miscased header must not read as "never opted in"
        if b"enforcement" in raw.lower():
            # The file evidently intended to opt in, so a parse error must not silently leave the gate off.
            raise EnforcementConfigError(f"cannot parse {cfg_path}: {e}") from e
        # Never mentioned enforcement: a broken config that bathos already tolerated must not start refusing every run.
        logger.warning("cannot parse %s (%s); no [enforcement] setting is applied", cfg_path, e)
        return frozenset(), (), None
    try:
        names, prefixes = parse_enforcement(data.get("enforcement"))
    except EnforcementConfigError as e:
        raise EnforcementConfigError(f"{cfg_path}: {e}") from e
    return names, prefixes, cfg_path.parent


def load_project_config(path: Path) -> ProjectConfig:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    if "premises" in data:
        raise ValueError(
            f"{path}: [premises]/[[premises]] are forbidden in project .bth.toml; "
            "declare them in per-script <stem>.bth.toml sidecars"
        )
    forbidden_tables = [
        t
        for t in ("estimand", "nulls", "assumptions", "calibration_gate", "result_schema_meta")
        if t in data
    ]
    if forbidden_tables:
        raise ValueError(
            f"{path}: {', '.join(forbidden_tables)} are forbidden in project .bth.toml; "
            "declare them in per-script <stem>.bth.toml sidecars"
        )
    if "direction" in data:
        parse_direction_config(data["direction"])
    if "ratchet" in data:
        parse_ratchet_config(data["ratchet"])
    project = data["project"]
    return ProjectConfig(
        slug=project["slug"],
        root=Path(project["root"]).expanduser(),
        catalog_dir=Path(project["catalog_dir"]).expanduser()
        if "catalog_dir" in project
        else default_catalog_dir(),
        remotes=data.get("remotes", {}),
        slurm=data.get("slurm", {}),
        sync_filter=project.get("sync_filter", "project_slug"),
        claim=data.get("claim", {}),
        obligations=data.get("obligations", {}),
        campaign=data.get("campaign", {}),
        direction=data.get("direction", {}),
        ratchet=data.get("ratchet", {}),
    )


def register_project(slug: str, catalog_dir: Path) -> None:
    """Register project in global registry at ~/.bth/projects.toml."""
    try:
        import toml

        registry: dict = {}
        if PROJECTS_REGISTRY.exists():
            registry = tomllib.loads(PROJECTS_REGISTRY.read_text())
        projects = registry.setdefault("projects", [])
        # Avoid duplicates
        existing_slugs = [p.get("slug") for p in projects]
        if slug not in existing_slugs:
            projects.append({"slug": slug, "catalog_dir": str(catalog_dir)})
        PROJECTS_REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        PROJECTS_REGISTRY.write_text(toml.dumps(registry))
    except Exception as e:
        logger.warning(
            f"Failed to register project {slug} in global registry: {e}"
        )  # Registry is best-effort; never block init


def list_registered_projects() -> list[dict]:
    """List all registered projects from global registry."""
    if not PROJECTS_REGISTRY.exists():
        return []
    try:
        return tomllib.loads(PROJECTS_REGISTRY.read_text()).get("projects", [])
    except Exception as e:
        logger.warning(f"Failed to read projects registry {PROJECTS_REGISTRY}: {e}")
        return []
