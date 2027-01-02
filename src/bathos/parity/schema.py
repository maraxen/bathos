"""Parity record schema core, closed vocabularies, cell_id, and validator (WP03a).

Implements Spec 261123 §3.2, §3.3, §3.4, §3.6, §3.7, §3.10, §3.16, §3.17.1-4, §6.4, and §12.2 WP03a.
Folds held debts #2322, #2677, #3096 via the spec's declaration schema.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import tomllib
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from bathos.parity.npy_stdlib import BF16_DTYPE, STRING_DTYPE, normalize_dtype_str

STANDARD_VERSION = "1.0.0"
FLOATING_WIDTH_RANK: dict[str, int] = {
    BF16_DTYPE: 1,
    "<f2": 1,
    "<f4": 2,
    "<f8": 3,
}
PRECISION_QUALIFICATION_STATUSES = frozenset({"qualified", "unqualified"})
PROBE_CONTRACT_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?\Z")

_SEMVER_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)\Z")
_RECORD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,80}\Z")
_SUPERSEDES_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,80}@[0-9a-f]{12}\Z")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")

# Closed vocabularies (§3.2 - §3.10)
WEIGHTS_CHECKPOINT_STATUSES_GRADABLE = frozenset(
    {"rederived", "attested_only", "attested_only_source_deleted"}
)
WEIGHTS_CHECKPOINT_STATUSES = WEIGHTS_CHECKPOINT_STATUSES_GRADABLE | {"pending_conversion"}
AMENDMENT_PHASES = frozenset({"pre_results", "post_results"})
PRONGS = frozenset({"reimplementation", "optimisation", "approximation"})
LAYERS_UNDER_TEST = frozenset({"kernel", "module", "model", "pipeline", "api", "cli"})
INSTRUMENTATIONS = frozenset({"instrumented", "black_box"})
MODES = frozenset({"confirmatory", "exploratory"})
STRICTNESS_VALUES = frozenset({"inconclusive_blocks", "inconclusive_allowed"})

DATA_TIERS_ORDER = ("smoke", "toy", "production_shape")
DATA_TIERS = frozenset(DATA_TIERS_ORDER)
DATA_TIER_RANK: dict[str, int] = {tier: idx for idx, tier in enumerate(DATA_TIERS_ORDER)}

PAIRINGS = frozenset({"fixture", "live"})
POOLING_RULES = frozenset({"all_runs", "per_input"})
INPUT_CLASSES_ORDER = ("random", "bounded_random", "exemplar", "representative")
INPUT_CLASSES = frozenset(INPUT_CLASSES_ORDER)
INPUT_ASSERTION_ROLES = frozenset(
    {"user", "record_user", "benchmark_author", "port_author", "domain_expert", "reviewer"}
)

REFERENCE_ROLES = frozenset({"comparator", "specification"})
SPECIFICATION_KINDS = frozenset({"paper", "supplement", "documentation", "functional_spec"})
REFERENCE_KINDS = frozenset(
    {
        "upstream_live",
        "sealed_dump",
        "published_values",
        "experimental_data",
        "own_prior_version",
        "reference_implementation",
        "chained_record",
    }
)
LIVE_PAIRING_ALLOWED_REFS = frozenset(
    {"upstream_live", "own_prior_version", "reference_implementation", "chained_record"}
)

# Exact §3.4 order
PARITY_KINDS_ORDER = (
    "bitwise",
    "within_tolerance",
    "distributional",
    "behavioural",
    "association",
    "approximate",
)
PARITY_KINDS = frozenset(PARITY_KINDS_ORDER)
PARITY_KIND_ORDER_INDEX: dict[str, int] = {k: i for i, k in enumerate(PARITY_KINDS_ORDER)}

SUPPORT_MATRIX: dict[str, frozenset[str]] = {
    "upstream_live": PARITY_KINDS,
    "sealed_dump": PARITY_KINDS,
    "published_values": frozenset(
        {"within_tolerance", "distributional", "behavioural", "association", "approximate"}
    ),
    "experimental_data": frozenset({"distributional", "behavioural", "association", "approximate"}),
    "own_prior_version": PARITY_KINDS,
    "reference_implementation": PARITY_KINDS,
    "chained_record": PARITY_KINDS,
}

# Closed 8 verdicts (§3.2)
VERDICTS = frozenset(
    {
        "pass",
        "fail",
        "not_run",
        "not_covered",
        "waived",
        "inconclusive",
        "contested",
        "declared_deviation",
    }
)

OUTPUT_TYPES_BASE = frozenset(
    {"logits", "probabilities", "scores", "samples", "rankings", "structures", "energies"}
)

TOLERANCE_BASES = frozenset(
    {
        "decomposition_floor",
        "published_precision",
        "analytic_bound",
        "owner_stated",
        "static_error_bound",
    }
)

WAIVER_REASON_CODES = frozenset(
    {
        # alias-map equivalence / reasons (§4.3)
        "identical",
        "semantic",
        "divergence",
        "exclusion",
        "extension",
        "io_only",
        "device",
        "checkpoint_derived",
        "visualization",
        "training_only",
        "internal",
        "no_op",
        "duplicate",
        # §3.10 additional reason codes
        "out_of_scope",
        "reference_unavailable",
        "refused_by_design",
        "not_exposed",
    }
)

INCOMPATIBILITY_CLASSES = frozenset(
    {
        "rng_scheme",
        "float_precision",
        "device_backend",
        "operation_ordering",
        "algorithm_substitution",
        "convention",
        "reference_defect",
    }
)

DISTRIBUTIONAL_PROCEDURES = frozenset({"ci_within_margin", "tost"})
MULTIPLICITY_VALUES = frozenset({"holm", "none"})

CORRELATION_RANK_METRICS = frozenset(
    {
        "pearson",
        "pearson_r",
        "pearsonr",
        "spearman",
        "spearman_rho",
        "spearmanr",
        "kendall",
        "kendall_tau",
        "kendalltau",
        "rank_correlation",
    }
)

# Published standard values for 1.0.0 (§3.17.4, §6.4)
STANDARD_POOL_CRITICAL_1_0_0: tuple[str, ...] = (
    "x64_enabled",
    "xla_flags",
    "device_kind",
    "platform",
    "git_sha",
    "torch_deterministic_algorithms",
    "torch_tf32",
    "torch_default_dtype",
    "python_version",
    "jax_version",
    "jaxlib_version",
    "torch_version",
    "cuda_version",
    "cudnn_version",
    "driver_version",
)

STANDARD_VALUES_1_0_0: dict[str, Any] = {
    "badge_min_tier": "production_shape",
    "mode": "confirmatory",
    "drift_status_max_age_days": 30,
    "pool_critical": STANDARD_POOL_CRITICAL_1_0_0,
    "floor_multiple": 4.0,
}

# All 26 gate check codes (§3.11.2, §9.3)
ALL_G_CODES: tuple[str, ...] = tuple(f"G{i:02d}" for i in range(1, 27))
INFORMATIONAL_G_CODES = frozenset({"G17", "G18"})
APPLICABLE_G_CODES: tuple[str, ...] = tuple(
    c for c in ALL_G_CODES if c not in INFORMATIONAL_G_CODES
)

# WP03b closed vocabularies (§3.5, §3.8, §3.9, §3.14.5, §5.1)
COMPONENT_KINDS = frozenset({"system", "model", "module", "layer", "kernel", "stage", "function"})
RNG_STRATEGIES = frozenset(
    {"deterministic", "injected_stream", "teacher_forced", "distributional_fallback"}
)
RNG_TRANSFORMS = frozenset({"identity", "abs_argsort_order", "inverse_cdf_categorical"})
CHECK_STATUSES = frozenset({"required", "supplementary"})
CHECK_KINDS = frozenset({"probe", "invariant", "adversarial_input", "component_split", "metric"})
PROVENANCE_RELATIONSHIPS = frozenset({"vendored", "ported", "derived", "inspired", "clean_room"})
CLEAN_ROOM_LEVELS = frozenset({"L1", "L2-hook", "L2-os"})

_PROVENANCE_TOP_KEYS = frozenset(
    {
        "modules",
        "spec_sha256",
        "spec_author",
        "implementer_sessions",
        "deny_policy_sha256",
        "level_claimed",
        "verifier_only_toml_sha256",
        "verifier_only_toml_path",
        "verifier_sessions",
        "live_reference",
    }
)
_CLEANROOM_FIELDS = (
    "spec_sha256",
    "spec_author",
    "implementer_sessions",
    "deny_policy_sha256",
    "level_claimed",
    "verifier_only_toml_sha256",
)


class SchemaVersionError(ValueError):
    """Raised when a parity ``schema_version`` is malformed or an unsupported newer major."""


@dataclass(frozen=True)
class SchemaVersionResult:
    """Four-way semantic versioning check result per Spec 261123 §3.15.4."""

    status: (
        str  # compatible | newer_minor_warning | older_major_upgrade_needed | unknown_newer_major
    )
    declared_version: str
    own_version: str
    can_read: bool
    can_grade: bool
    warning: str | None = None
    label: str | None = None
    upgrade_available: bool = False


SchemaUpgrader = Callable[[Mapping[str, Any]], dict[str, Any]]
_SCHEMA_UPGRADERS: dict[int, SchemaUpgrader] = {}
_RECORD_UPGRADERS: dict[int, SchemaUpgrader] = {}


def get_probe_contract_version() -> str:
    """Return the active probe contract version from ``bathos.probe_bridge`` (WP47 / §3.15.4)."""
    try:
        from bathos.probe_bridge import CONTRACT_VERSION

        if isinstance(CONTRACT_VERSION, str) and PROBE_CONTRACT_VERSION_RE.match(
            CONTRACT_VERSION.strip()
        ):
            return CONTRACT_VERSION.strip()
    except ImportError:
        pass
    return "3.0"


def register_schema_upgrader(from_major: int, upgrader: SchemaUpgrader) -> None:
    """Register a declaration upgrade function from an older major version (WP47)."""
    if isinstance(from_major, bool) or not isinstance(from_major, int) or from_major < 0:
        raise ValueError(f"from_major must be a non-negative integer, got {from_major!r}")
    _SCHEMA_UPGRADERS[from_major] = upgrader


def get_schema_upgrader(from_major: int) -> SchemaUpgrader | None:
    """Return the registered upgrade function for *from_major*, if any."""
    return _SCHEMA_UPGRADERS.get(from_major)


def register_record_upgrader(from_major: int, upgrader: SchemaUpgrader) -> None:
    """Register a record/report upgrade function from an older major version (WP47)."""
    if isinstance(from_major, bool) or not isinstance(from_major, int) or from_major < 0:
        raise ValueError(f"from_major must be a non-negative integer, got {from_major!r}")
    _RECORD_UPGRADERS[from_major] = upgrader


def get_record_upgrader(from_major: int) -> SchemaUpgrader | None:
    """Return the registered record/report upgrade function for *from_major*, if any."""
    return _RECORD_UPGRADERS.get(from_major)


def unregister_schema_upgrader(from_major: int) -> None:
    """Remove any registered declaration/record upgrader for *from_major* (for tests/fixtures)."""
    _SCHEMA_UPGRADERS.pop(from_major, None)
    _RECORD_UPGRADERS.pop(from_major, None)


def parse_semver(version: Any) -> tuple[int, int, int]:
    """Parse ``MAJOR.MINOR.PATCH`` into integer triple or raise :class:`SchemaVersionError`."""
    if not isinstance(version, str):
        raise SchemaVersionError(
            f"schema_version must be a MAJOR.MINOR.PATCH string, got {version!r}"
        )
    m = _SEMVER_RE.match(version)
    if m is None:
        raise SchemaVersionError(f"schema_version must match MAJOR.MINOR.PATCH, got {version!r}")
    return int(m.group("major")), int(m.group("minor")), int(m.group("patch"))


def check_schema_version(
    version: Any,
    *,
    own_version: str = STANDARD_VERSION,
) -> SchemaVersionResult:
    """Evaluate the 4-way semantic versioning reader policy (§3.15.4).

    1. Same major, ``minor <= own`` -> ``compatible`` (read & grade).
    2. Same major, ``minor > own`` -> ``newer_minor_warning`` (read with warning; refuse re-grade).
    3. Older major (``declared_major < own_major``) -> ``older_major_upgrade_needed`` (``upgrade-needed`` label).
    4. Unknown newer major (``declared_major > own_major``) -> ``unknown_newer_major`` (refused everywhere).
    """
    d_maj, d_min, _d_pat = parse_semver(version)
    o_maj, o_min, _o_pat = parse_semver(own_version)
    declared_s = str(version)
    if d_maj > o_maj:
        return SchemaVersionResult(
            status="unknown_newer_major",
            declared_version=declared_s,
            own_version=own_version,
            can_read=False,
            can_grade=False,
            warning=(
                f"schema_version {declared_s!r} has unknown newer major version {d_maj} > {o_maj}; "
                "refused (§3.15.4)"
            ),
        )
    if d_maj < o_maj:
        upgrader = get_schema_upgrader(d_maj)
        return SchemaVersionResult(
            status="older_major_upgrade_needed",
            declared_version=declared_s,
            own_version=own_version,
            can_read=True,
            can_grade=upgrader is not None,
            label="upgrade-needed",
            warning=(
                f"schema_version {declared_s!r} uses older major version {d_maj} < {o_maj}; "
                "upgrade-needed (§3.15.4)"
            ),
            upgrade_available=upgrader is not None,
        )
    if d_min > o_min:
        return SchemaVersionResult(
            status="newer_minor_warning",
            declared_version=declared_s,
            own_version=own_version,
            can_read=True,
            can_grade=False,
            warning=(
                f"schema_version {declared_s!r} has newer minor version {d_maj}.{d_min} > {o_maj}.{o_min}; "
                "reading with warning and refusing re-grade (§3.15.4)"
            ),
        )
    return SchemaVersionResult(
        status="compatible",
        declared_version=declared_s,
        own_version=own_version,
        can_read=True,
        can_grade=True,
    )


def upgrade_declaration(
    data: Mapping[str, Any],
    *,
    own_version: str = STANDARD_VERSION,
) -> tuple[dict[str, Any], SchemaVersionResult]:
    """Check ``parity.schema_version`` and apply a registered older-major upgrader if needed."""
    sv = (
        data.get("parity", {}).get("schema_version")
        if isinstance(data.get("parity"), Mapping)
        else None
    )
    res = check_schema_version(sv, own_version=own_version)
    if res.status == "unknown_newer_major":
        raise SchemaVersionError(res.warning or f"Unsupported newer major schema_version {sv!r}")
    if res.status == "older_major_upgrade_needed":
        d_maj, _, _ = parse_semver(sv)
        upgrader = get_schema_upgrader(d_maj)
        if upgrader is None:
            raise SchemaVersionError(
                f"Declaration uses older major schema_version {sv!r} (upgrade-needed) and no upgrader is registered"
            )
        return dict(upgrader(data)), res
    return dict(data), res


def upgrade_v0_record_fixture(record: Mapping[str, Any]) -> dict[str, Any]:
    """Tested fixture upgrader transforming a major-0 declaration/result/report to 1.0.0 (WP47)."""
    out: dict[str, Any] = dict(record)
    if isinstance(out.get("parity"), Mapping):
        parity_tbl = dict(out["parity"])
        parity_tbl["schema_version"] = STANDARD_VERSION
        parity_tbl.setdefault("prior_runs", [])
        out["parity"] = parity_tbl
    if "standard_version" in out or "cells" in out:
        out["standard_version"] = STANDARD_VERSION
        out.setdefault("probe_contract_version", get_probe_contract_version())
        out.setdefault("amendments", [])
        out.setdefault("prior_records_on_pair", 0)
        out.setdefault("has_dirty_evidence_run", False)
        out.setdefault("dirty_evidence_run_ids", [])
    return out


def upgrade_record_view(
    record: Mapping[str, Any],
    *,
    own_version: str = STANDARD_VERSION,
    require_upgrader: bool = True,
) -> tuple[dict[str, Any], SchemaVersionResult]:
    """Check record version and apply a registered older-major upgrader, labelling the view (WP47)."""
    raw_ver: Any = record.get("standard_version")
    if raw_ver is None and isinstance(record.get("parity"), Mapping):
        raw_ver = record["parity"].get("schema_version")
    if raw_ver is None:
        raw_ver = record.get("schema_version")
    res = check_schema_version(raw_ver, own_version=own_version)
    ver_str = str(raw_ver)
    if res.status == "unknown_newer_major":
        raise SchemaVersionError(res.warning or f"Unsupported newer major version {ver_str!r}")
    if res.status == "newer_minor_warning":
        warnings.warn(res.warning or f"Newer minor version {ver_str!r}", UserWarning, stacklevel=2)
        out = dict(record)
        out["schema_label"] = "newer-minor-read-only"
        return out, res
    if res.status == "older_major_upgrade_needed":
        d_maj, _, _ = parse_semver(ver_str)
        upgrader = get_record_upgrader(d_maj) or get_schema_upgrader(d_maj)
        if upgrader is None:
            if require_upgrader:
                raise SchemaVersionError(
                    f"Record uses older major version {ver_str!r} (upgrade-needed) and no upgrader is registered"
                )
            out = dict(record)
            out["schema_label"] = "upgrade-needed"
            return out, res
        upgraded = dict(upgrader(record))
        label = f"upgraded from {ver_str}"
        upgraded["schema_upgrade"] = {
            "from_version": ver_str,
            "to_version": own_version,
            "label": label,
        }
        upgraded["schema_label"] = label
        return upgraded, SchemaVersionResult(
            status=res.status,
            declared_version=res.declared_version,
            own_version=res.own_version,
            can_read=True,
            can_grade=True,
            warning=res.warning,
            label=label,
            upgrade_available=True,
        )
    return dict(record), res


@dataclass(frozen=True)
class ValidationIssue:
    """Structured schema or gate validation issue."""

    path: str
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.path}: {self.message}"


class ParityValidationError(ValueError):
    """Raised when a parity declaration or result fails schema/gate validation."""

    def __init__(self, issues: Sequence[ValidationIssue]) -> None:
        self.issues = list(issues)
        summary = "\n".join(str(i) for i in self.issues)
        super().__init__(f"Parity validation failed ({len(self.issues)} issue(s)):\n{summary}")


def canonical_json(obj: Any) -> str:
    """Serialize *obj* canonically with sorted keys and compact separators (shortest float repr)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


METRIC_SOURCES = frozenset({"builtin", "entry_point", "file_pinned"})
METRIC_POOLING_LAYOUTS = frozenset({"stack_axis0", "concat_axis0"})
RESERVED_METRIC_KWARGS = frozenset(
    {"ours", "ref", "alpha", "threshold", "delta", "atol", "rtol", "quality_budget", "seed"}
)
_SSH_GIT_REPO_RE = re.compile(r"^[^@]+@([^:]+):(.+?)(?:\.git)?/?\Z")
_PEP440_SPECIFIER_CHARS = frozenset("<>=!~,*")


def normalize_repo_url(raw: Any) -> str:
    """Normalize SSH, HTTPS, or local git repository identifiers for equivalence comparison."""
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    m = _SSH_GIT_REPO_RE.match(s)
    if m:
        return f"{m.group(1).lower()}/{m.group(2).strip('/').lower()}"
    if "://" in s:
        parsed = urlparse(s)
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return f"{host}/{path.lower()}" if host else path.lower()
    if s.endswith(".git"):
        s = s[:-4]
    return s.rstrip("/").lower()


def _validate_metric_kwarg_value(val: Any, path: str, issues: list[ValidationIssue]) -> Any:
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        issues.append(
            ValidationIssue(
                path,
                "G01_INVALID_METRIC_KWARG_TYPE",
                f"TOML temporal value {type(val).__name__} is not JSON-serializable in metric kwargs",
            )
        )
        return None
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            issues.append(
                ValidationIssue(
                    path,
                    "G01_INVALID_METRIC_KWARG_TYPE",
                    f"non-finite float {val!r} is forbidden in metric kwargs",
                )
            )
            return None
        return val
    if isinstance(val, (list, tuple)):
        return [
            _validate_metric_kwarg_value(item, f"{path}[{idx}]", issues)
            for idx, item in enumerate(val)
        ]
    if isinstance(val, Mapping):
        out: dict[str, Any] = {}
        for k in sorted(val, key=str):
            if not isinstance(k, str):
                issues.append(
                    ValidationIssue(
                        path,
                        "G01_INVALID_METRIC_KWARG_TYPE",
                        f"metric kwargs nested key must be str, got {type(k).__name__}",
                    )
                )
                continue
            out[k] = _validate_metric_kwarg_value(val[k], f"{path}.{k}", issues)
        return out
    issues.append(
        ValidationIssue(
            path,
            "G01_INVALID_METRIC_KWARG_TYPE",
            f"unsupported value type {type(val).__name__} in metric kwargs",
        )
    )
    return None


def validate_metric_kwargs(
    raw_kwargs: Any,
    prefix: str = "use.metric.kwargs",
    issues: list[ValidationIssue] | None = None,
) -> dict[str, Any]:
    """Validate and canonicalize ``[use.metric.kwargs]`` (rejecting temporal & reserved keys)."""
    sink = issues if issues is not None else []
    if raw_kwargs is None:
        return {}
    if not isinstance(raw_kwargs, Mapping):
        sink.append(ValidationIssue(prefix, "G01_TYPE", "metric.kwargs must be a table"))
        return {}
    out: dict[str, Any] = {}
    for k in sorted(raw_kwargs, key=str):
        if not isinstance(k, str) or not k.strip():
            sink.append(
                ValidationIssue(
                    prefix,
                    "G01_INVALID_METRIC_KWARG_TYPE",
                    "metric kwargs key must be non-empty str",
                )
            )
            continue
        if k in RESERVED_METRIC_KWARGS:
            sink.append(
                ValidationIssue(
                    f"{prefix}.{k}",
                    "G01_RESERVED_METRIC_KWARG",
                    f"metric kwargs key {k!r} is reserved by the grader",
                )
            )
            continue
        out[k] = _validate_metric_kwarg_value(raw_kwargs[k], f"{prefix}.{k}", sink)
    return out


def parse_use_metric_spec(
    metric: Mapping[str, Any],
    *,
    parity_mode: str = "confirmatory",
    prefix: str = "use.metric",
    issues: list[ValidationIssue] | None = None,
) -> dict[str, Any]:
    """Parse and validate a ``[use.metric]`` mapping across builtin, entry_point, and file_pinned."""
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version

    sink = issues if issues is not None else []
    metric_id = str(metric.get("id", "")).strip()
    impl = str(metric.get("impl", "")).strip()
    raw_source = metric.get("source")
    if raw_source is not None and (
        not isinstance(raw_source, str) or raw_source not in METRIC_SOURCES
    ):
        sink.append(
            ValidationIssue(
                f"{prefix}.source",
                "G01_ENUM",
                f"metric.source must be one of {sorted(METRIC_SOURCES)}, got {raw_source!r}",
            )
        )

    if isinstance(raw_source, str) and raw_source in METRIC_SOURCES:
        source = raw_source
    elif impl.startswith("bathos.parity.metrics:"):
        source = "builtin"
    elif impl.startswith("file:"):
        source = "file_pinned"
    else:
        source = "entry_point"

    rel_file = ""
    mod_name = ""
    attr_name = ""
    sha_norm = ""
    pkg_raw = ""
    pkg_norm = ""
    version_str = ""
    ep_name = metric_id
    wheel_sha = ""

    if source == "builtin":
        if impl and not impl.startswith("bathos.parity.metrics:"):
            sink.append(
                ValidationIssue(
                    f"{prefix}.impl",
                    "G01_CONFLICTING_FIELDS",
                    f"source='builtin' requires 'bathos.parity.metrics:<fn>[@builtin]', got {impl!r}",
                )
            )
    elif source == "file_pinned":
        if impl and not impl.startswith("file:"):
            sink.append(
                ValidationIssue(
                    f"{prefix}.impl",
                    "G12_PLUGIN_INVALID_IMPL",
                    f"file_pinned metric impl must be 'file:<posix/rel/path.py>:<attr>@<64hex>', got {impl!r}",
                )
            )
        elif impl:
            rest = impl[len("file:") :]
            if ":" not in rest:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.impl",
                        "G12_PLUGIN_INVALID_IMPL",
                        f"file_pinned metric impl missing ':<attr>@<sha256>': {impl!r}",
                    )
                )
            else:
                rel_file, attr_pin = rest.split(":", 1)
                attr_raw, has_at, sha_raw = attr_pin.partition("@")
                attr_name = attr_raw.strip()
                sha_norm = sha_raw.strip().lower()
                parts = rel_file.split("/")
                if (
                    not rel_file
                    or rel_file.startswith("/")
                    or "\\" in rel_file
                    or not rel_file.endswith(".py")
                    or any(p in ("", ".", "..") for p in parts)
                    or PurePosixPath(rel_file).is_absolute()
                ):
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.impl",
                            "G12_PLUGIN_INVALID_IMPL",
                            f"file_pinned path must be relative POSIX .py without '..': {rel_file!r}",
                        )
                    )
                if not attr_name or not attr_name.isidentifier():
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.impl",
                            "G12_PLUGIN_INVALID_IMPL",
                            f"file_pinned attr must be a valid Python identifier, got {attr_name!r}",
                        )
                    )
                if not has_at or not is_sha256_hex(sha_norm):
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.impl",
                            "G12_PLUGIN_INVALID_IMPL",
                            f"file_pinned metric impl requires @<64hex> sha256 pin, got {impl!r}",
                        )
                    )
        if "file" in metric and metric["file"] is not None:
            f_val = metric["file"]
            if not isinstance(f_val, str) or not f_val.strip():
                sink.append(
                    ValidationIssue(
                        f"{prefix}.file", "G01_TYPE", "metric.file must be a non-empty string"
                    )
                )
            elif rel_file and f_val.strip() != rel_file:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.file",
                        "G01_CONFLICTING_FIELDS",
                        f"metric.file {f_val!r} disagrees with impl path {rel_file!r}",
                    )
                )
        if "attr" in metric and metric["attr"] is not None:
            a_val = metric["attr"]
            if not isinstance(a_val, str) or not a_val.strip():
                sink.append(
                    ValidationIssue(
                        f"{prefix}.attr", "G01_TYPE", "metric.attr must be a non-empty string"
                    )
                )
            elif attr_name and a_val.strip() != attr_name:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.attr",
                        "G01_CONFLICTING_FIELDS",
                        f"metric.attr {a_val!r} disagrees with impl attr {attr_name!r}",
                    )
                )
        if "sha256" in metric and metric["sha256"] is not None:
            s_val = metric["sha256"]
            if not isinstance(s_val, str) or not is_sha256_hex(s_val.strip().lower()):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.sha256", "G01_VALUE", "metric.sha256 must be 64-hex sha256"
                    )
                )
            elif sha_norm and s_val.strip().lower() != sha_norm:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.sha256",
                        "G01_CONFLICTING_FIELDS",
                        f"metric.sha256 {s_val!r} disagrees with impl @sha256 {sha_norm!r}",
                    )
                )
    else:
        # entry_point
        if impl.startswith("file:") or impl.startswith("bathos.parity.metrics:"):
            sink.append(
                ValidationIssue(
                    f"{prefix}.impl",
                    "G01_CONFLICTING_FIELDS",
                    f"source='entry_point' conflicts with impl {impl!r}",
                )
            )
        elif impl:
            raw_impl, has_at, sha_raw = impl.partition("@")
            if ":" not in raw_impl:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.impl",
                        "G12_PLUGIN_INVALID_IMPL",
                        f"entry_point metric impl must be '<module>:<attr>@<64hex>', got {impl!r}",
                    )
                )
            else:
                mod_raw, attr_raw = raw_impl.split(":", 1)
                mod_name = mod_raw.strip()
                attr_name = attr_raw.strip()
                if not mod_name or not attr_name:
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.impl",
                            "G12_PLUGIN_INVALID_IMPL",
                            f"entry_point metric impl must have non-empty module and attr, got {impl!r}",
                        )
                    )
                if has_at:
                    sha_norm = sha_raw.strip().lower()
                    if not is_sha256_hex(sha_norm):
                        sink.append(
                            ValidationIssue(
                                f"{prefix}.impl",
                                "G12_PLUGIN_INVALID_IMPL",
                                f"entry_point metric @sha256 pin must be 64-hex, got {sha_raw!r}",
                            )
                        )
                elif parity_mode == "confirmatory":
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.impl",
                            "G01_UNPINNED_METRIC",
                            f"entry_point metric {impl!r} must include @<64hex> pin in confirmatory mode",
                        )
                    )
        if raw_source == "entry_point":
            _require_fields(metric, prefix, ("package", "version"), sink)
            _require_nonempty_str_fields(metric, prefix, ("package", "version"), sink)
        if "package" in metric and metric["package"] is not None:
            if not _is_nonempty_str(metric["package"]):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.package", "G01_EMPTY_FIELD", "metric.package must be non-empty"
                    )
                )
            else:
                pkg_raw = str(metric["package"]).strip()
                base_pkg = pkg_raw.partition("[")[0].strip()
                if not base_pkg:
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.package", "G01_VALUE", f"invalid metric.package {pkg_raw!r}"
                        )
                    )
                else:
                    pkg_norm = canonicalize_name(base_pkg)
        if "version" in metric and metric["version"] is not None:
            if not _is_nonempty_str(metric["version"]):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.version", "G01_EMPTY_FIELD", "metric.version must be non-empty"
                    )
                )
            else:
                version_str = str(metric["version"]).strip()
                if any(ch in version_str for ch in _PEP440_SPECIFIER_CHARS):
                    sink.append(
                        ValidationIssue(
                            f"{prefix}.version",
                            "G01_VALUE",
                            f"metric.version must be an exact PEP 440 version without specifiers, got {version_str!r}",
                        )
                    )
                else:
                    try:
                        Version(version_str)
                    except InvalidVersion:
                        sink.append(
                            ValidationIssue(
                                f"{prefix}.version",
                                "G01_VALUE",
                                f"metric.version must be a valid PEP 440 version, got {version_str!r}",
                            )
                        )
        if "entry_point" in metric and metric["entry_point"] is not None:
            if not _is_nonempty_str(metric["entry_point"]):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.entry_point",
                        "G01_EMPTY_FIELD",
                        "metric.entry_point must be non-empty",
                    )
                )
            else:
                ep_name = str(metric["entry_point"]).strip()
        if "wheel_sha256" in metric and metric["wheel_sha256"] is not None:
            w_val = metric["wheel_sha256"]
            if not isinstance(w_val, str) or not is_sha256_hex(w_val.strip().lower()):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.wheel_sha256",
                        "G01_VALUE",
                        "metric.wheel_sha256 must be 64-hex sha256",
                    )
                )
            else:
                wheel_sha = w_val.strip().lower()
        if "sha256" in metric and metric["sha256"] is not None:
            s_val = metric["sha256"]
            if not isinstance(s_val, str) or not is_sha256_hex(s_val.strip().lower()):
                sink.append(
                    ValidationIssue(
                        f"{prefix}.sha256", "G01_VALUE", "metric.sha256 must be 64-hex sha256"
                    )
                )
            elif sha_norm and s_val.strip().lower() != sha_norm:
                sink.append(
                    ValidationIssue(
                        f"{prefix}.sha256",
                        "G01_CONFLICTING_FIELDS",
                        f"metric.sha256 {s_val!r} disagrees with impl @sha256 {sha_norm!r}",
                    )
                )
            elif not sha_norm:
                sha_norm = s_val.strip().lower()

    for opt_bool in ("requires_scipy", "stochastic"):
        if (
            opt_bool in metric
            and metric[opt_bool] is not None
            and not isinstance(metric[opt_bool], bool)
        ):
            sink.append(
                ValidationIssue(
                    f"{prefix}.{opt_bool}", "G01_TYPE", f"metric.{opt_bool} must be a boolean"
                )
            )

    pooling_layout = "concat_axis0"
    if "pooling_layout" in metric and metric["pooling_layout"] is not None:
        pl = metric["pooling_layout"]
        if not isinstance(pl, str) or pl not in METRIC_POOLING_LAYOUTS:
            sink.append(
                ValidationIssue(
                    f"{prefix}.pooling_layout",
                    "G01_ENUM",
                    f"metric.pooling_layout must be one of {sorted(METRIC_POOLING_LAYOUTS)}, got {pl!r}",
                )
            )
        else:
            pooling_layout = pl

    kwargs_clean = (
        validate_metric_kwargs(metric["kwargs"], f"{prefix}.kwargs", sink)
        if "kwargs" in metric and metric["kwargs"] is not None
        else {}
    )
    kwargs_sha256 = hashlib.sha256(canonical_json(kwargs_clean).encode("utf-8")).hexdigest()

    return {
        "id": metric_id,
        "impl": impl,
        "source": source,
        "module": mod_name,
        "file": rel_file,
        "attr": attr_name,
        "sha256": sha_norm,
        "package": pkg_norm or pkg_raw,
        "package_raw": pkg_raw,
        "version": version_str,
        "entry_point": ep_name,
        "wheel_sha256": wheel_sha,
        "requires_scipy": bool(metric.get("requires_scipy", False)),
        "stochastic": bool(metric.get("stochastic", False)),
        "pooling_layout": pooling_layout,
        "kwargs": kwargs_clean,
        "kwargs_sha256": kwargs_sha256,
    }


DECISION_FUNCTION_BUILTINS = frozenset({"identity", "sign", "positive", "argmax", "argmax_class"})
_DECISION_BUILTIN_PREFIX = "bathos.parity.decisions:"


def parse_decision_function_spec(
    spec: Any, *, prefix: str = "decision_function"
) -> tuple[dict[str, str], list[ValidationIssue]]:
    """Parse a fail-closed ``decision_function`` spec: builtin allowlist or ``file:`` SHA pin."""
    issues: list[ValidationIssue] = []
    parsed: dict[str, str] = {
        "source": "",
        "name": "",
        "file": "",
        "attr": "",
        "sha256": "",
        "impl": "",
    }
    if not isinstance(spec, str) or not spec.strip():
        issues.append(
            ValidationIssue(
                prefix, "G01_EMPTY_FIELD", "decision_function must be a non-empty string"
            )
        )
        return parsed, issues
    impl = spec.strip()
    parsed["impl"] = impl

    builtin_name = ""
    if impl in DECISION_FUNCTION_BUILTINS:
        builtin_name = impl
    elif impl.startswith(_DECISION_BUILTIN_PREFIX):
        rest = impl[len(_DECISION_BUILTIN_PREFIX) :]
        name_raw, has_at, suffix = rest.partition("@")
        builtin_name = name_raw.strip()
        if has_at and suffix.strip() not in {"", "builtin"}:
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"builtin decision_function suffix must be @builtin, got {impl!r}",
                )
            )
        if builtin_name not in DECISION_FUNCTION_BUILTINS:
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"unknown builtin decision_function {builtin_name!r}",
                )
            )
            builtin_name = ""
    if builtin_name:
        parsed["source"] = "builtin"
        parsed["name"] = builtin_name
        return parsed, issues

    if impl.startswith("file:"):
        rest = impl[len("file:") :]
        if ":" not in rest:
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"file_pinned decision_function missing ':<attr>@<sha256>': {impl!r}",
                )
            )
            return parsed, issues
        rel_file, attr_pin = rest.split(":", 1)
        attr_raw, has_at, sha_raw = attr_pin.partition("@")
        attr_name = attr_raw.strip()
        sha_norm = sha_raw.strip().lower()
        parts = rel_file.split("/")
        if (
            not rel_file
            or rel_file.startswith("/")
            or "\\" in rel_file
            or not rel_file.endswith(".py")
            or any(p in ("", ".", "..") for p in parts)
            or PurePosixPath(rel_file).is_absolute()
        ):
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"file_pinned decision_function path must be relative POSIX .py without '..': {rel_file!r}",
                )
            )
        if not attr_name or not attr_name.isidentifier():
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"file_pinned decision_function attr must be a valid Python identifier, got {attr_name!r}",
                )
            )
        if not has_at or not is_sha256_hex(sha_norm):
            issues.append(
                ValidationIssue(
                    prefix,
                    "G12_PLUGIN_INVALID_IMPL",
                    f"file_pinned decision_function requires @<64hex> sha256 pin, got {impl!r}",
                )
            )
        if not issues:
            parsed["source"] = "file_pinned"
            parsed["file"] = rel_file
            parsed["attr"] = attr_name
            parsed["sha256"] = sha_norm
        return parsed, issues

    issues.append(
        ValidationIssue(
            prefix,
            "G12_PLUGIN_REFUSED",
            "decision_function must be an allowlisted builtin "
            f"({_DECISION_BUILTIN_PREFIX}<name>) or file:<rel.py>:<attr>@<sha256>, got {impl!r}",
        )
    )
    return parsed, issues


def compute_cell_id(
    component_id: str,
    use_id: str,
    knob_setting: Any,
    axis_value: Any,
    data_tier: str,
    pairing: str,
) -> str:
    """Compute the 16-hex deterministic ``cell_id`` per §3.2."""
    payload = "|".join(
        [
            component_id,
            use_id,
            canonical_json(knob_setting),
            canonical_json(axis_value),
            data_tier,
            pairing,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _validate_known_from_ref(
    kf: Any,
    prefix: str,
    issues: list[ValidationIssue],
    *,
    code_prefix: str = "G01",
) -> None:
    """Validate a cross-record ``known_from`` reference table."""
    if not isinstance(kf, Mapping):
        issues.append(
            ValidationIssue(prefix, f"{code_prefix}_TYPE", "known_from must be a table/object")
        )
        return
    _require_fields(kf, prefix, ("record_id", "discrepancy_id"), issues)
    _require_nonempty_str_fields(kf, prefix, ("record_id", "discrepancy_id"), issues)
    rid = kf.get("record_id")
    if isinstance(rid, str) and rid.strip():
        seg = rid.strip()
        if (
            seg != rid
            or "\x00" in seg
            or "/" in seg
            or "\\" in seg
            or ".." in seg
            or seg.startswith(".")
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.record_id",
                    f"{code_prefix}_VALUE",
                    f"invalid known_from.record_id {rid!r}",
                )
            )
    if "result_sha256" in kf and kf["result_sha256"] is not None:
        rsha = kf["result_sha256"]
        if not isinstance(rsha, str) or not is_sha256_hex(rsha.strip().lower()):
            issues.append(
                ValidationIssue(
                    f"{prefix}.result_sha256",
                    f"{code_prefix}_SHA256" if code_prefix == "RESULT" else f"{code_prefix}_VALUE",
                    f"known_from.result_sha256 must be 64-hex sha256, got {rsha!r}",
                )
            )
    if "created" in kf and kf["created"] is not None:
        _require_nonempty_str_fields(kf, prefix, ("created",), issues)


def _validate_input_assertion(
    raw_ia: Any,
    prefix: str,
    issues: list[ValidationIssue],
) -> None:
    """Validate ``[[cell_plan]].input_assertion`` fields per Spec 261214 OD-9."""
    if not isinstance(raw_ia, Mapping):
        issues.append(ValidationIssue(prefix, "G01_TYPE", "input_assertion must be a table"))
        return
    _require_fields(raw_ia, prefix, ("asserter", "role", "covers", "not_covers"), issues)
    _require_nonempty_str_fields(
        raw_ia, prefix, ("asserter", "role", "covers", "not_covers"), issues
    )
    ia_role = raw_ia.get("role")
    if ia_role is not None and (
        not isinstance(ia_role, str)
        or (
            ia_role not in INPUT_ASSERTION_ROLES
            and not (ia_role.startswith("other:") and bool(ia_role[len("other:") :].strip()))
        )
    ):
        issues.append(
            ValidationIssue(
                f"{prefix}.role",
                "G01_ENUM",
                f"invalid input_assertion.role {ia_role!r}",
            )
        )


def is_sha256_hex(val: Any) -> bool:
    """Return True if *val* is a 64-char lowercase hexadecimal SHA-256 digest."""
    return isinstance(val, str) and bool(_SHA256_HEX_RE.match(val))


_WEIGHTS_SHA256_FIELDS = frozenset(
    {
        "artifact_sha256",
        "attested_source_checkpoint_sha256",
        "weights_lock_sha256",
        "source_leaf_hash",
        "conversion_script_sha256",
    }
)
_WEIGHTS_PENDING_OPTIONAL_FIELDS = (
    "weights_lock_path",
    "weights_lock_sha256",
    "source_leaf_hash",
    "hf_repo",
    "hf_revision",
    "provenance_note",
)
_WEIGHTS_GRADABLE_OPTIONAL_FIELDS = (
    "attested_source_checkpoint",
    "attested_source_checkpoint_sha256",
    "weights_lock_path",
    "weights_lock_sha256",
    "source_leaf_hash",
    "manifest_path",
    "conversion_script",
    "conversion_script_sha256",
    "conversion_command",
    "hf_repo",
    "hf_revision",
    "provenance_note",
)


_IMPL_PATH_GLOB_CHARS = frozenset("*?[")


def _impl_path_problem(entry: Any) -> str | None:
    """Return why one ``[implementation] paths`` entry is invalid, or None (CR-1 "Implementation paths")."""
    if not isinstance(entry, str) or not entry:
        return "must be a non-empty string"
    if entry.startswith("/") or entry.startswith("\\"):
        return "must be repo-relative, not absolute"
    if any(ch in _IMPL_PATH_GLOB_CHARS for ch in entry):
        return "must be literal, not a glob"
    if ".." in entry.split("/"):
        return "must not contain a '..' segment"
    if entry.startswith("./"):
        return "must not start with './'"
    if entry.endswith("/"):
        return "must not end with '/'"
    if "//" in entry:
        return "must not contain an empty segment"
    return None


def _validate_implementation_paths(paths: Any, issues: list[ValidationIssue]) -> None:
    """Validate the optional ``[implementation] paths`` list (OD-CR13)."""
    path = "implementation.paths"
    if not isinstance(paths, list) or not paths:
        issues.append(
            ValidationIssue(
                path, "G01_IMPL_PATHS", "[implementation] paths must be a non-empty list of strings"
            )
        )
        return
    seen: set[str] = set()
    for index, entry in enumerate(paths):
        problem = _impl_path_problem(entry)
        if problem is None and entry in seen:
            problem = "is a duplicate"
        if problem is not None:
            issues.append(
                ValidationIssue(path, "G01_IMPL_PATHS", f"paths[{index}] {problem}: {entry!r}")
            )
        if isinstance(entry, str):
            seen.add(entry)


def implementation_paths(declaration: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the declared ``[implementation] paths``, or an empty tuple when the field is absent."""
    impl = declaration.get("implementation")
    if not isinstance(impl, Mapping):
        return ()
    raw = impl.get("paths")
    if not isinstance(raw, list):
        return ()
    return tuple(str(entry) for entry in raw)


def _validate_implementation_weights(
    weights: Any,
    prefix: str,
    issues: list[ValidationIssue],
    *,
    code_prefix: str = "G01",
    allowed_statuses: frozenset[str] = WEIGHTS_CHECKPOINT_STATUSES,
) -> None:
    if not isinstance(weights, Mapping):
        issues.append(ValidationIssue(prefix, f"{code_prefix}_TYPE", f"{prefix} must be a table"))
        return
    _require_fields(weights, prefix, ("source_checkpoint_status",), issues)
    _require_nonempty_str_fields(weights, prefix, ("source_checkpoint_status",), issues)
    status = weights.get("source_checkpoint_status")
    if isinstance(status, str) and status.strip() and status not in allowed_statuses:
        issues.append(
            ValidationIssue(
                f"{prefix}.source_checkpoint_status",
                f"{code_prefix}_ENUM",
                f"invalid source_checkpoint_status {status!r}; expected one of {sorted(allowed_statuses)}",
            )
        )

    if status == "pending_conversion" and "pending_conversion" in allowed_statuses:
        req_fields: tuple[str, ...] = (
            "attested_source_checkpoint",
            "attested_source_checkpoint_sha256",
        )
        opt_fields = _WEIGHTS_PENDING_OPTIONAL_FIELDS
        for forbidden_f in ("artifact_path", "artifact_sha256"):
            if forbidden_f in weights:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.{forbidden_f}",
                        f"{code_prefix}_FORBIDDEN_FIELD",
                        f"'{prefix}.{forbidden_f}' is forbidden when source_checkpoint_status is 'pending_conversion'",
                    )
                )
    else:
        req_fields = ("artifact_path", "artifact_sha256")
        opt_fields = _WEIGHTS_GRADABLE_OPTIONAL_FIELDS

    _require_fields(weights, prefix, req_fields, issues)
    _require_nonempty_str_fields(weights, prefix, req_fields, issues)

    for opt_field in opt_fields:
        if opt_field in weights and weights[opt_field] is not None:
            val = weights[opt_field]
            if not isinstance(val, str):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.{opt_field}",
                        f"{code_prefix}_TYPE",
                        f"'{prefix}.{opt_field}' must be a string",
                    )
                )
            elif not val.strip():
                issues.append(
                    ValidationIssue(
                        f"{prefix}.{opt_field}",
                        f"{code_prefix}_EMPTY_FIELD",
                        f"'{prefix}.{opt_field}' must be non-empty",
                    )
                )

    for sha_field in _WEIGHTS_SHA256_FIELDS:
        if sha_field in weights and weights[sha_field] is not None:
            sha_val = weights[sha_field]
            if isinstance(sha_val, str) and sha_val.strip() and not is_sha256_hex(sha_val):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.{sha_field}",
                        f"{code_prefix}_VALUE",
                        f"{sha_field} must be a 64-char lowercase hex sha256",
                    )
                )


def _require_fields(
    tbl: Mapping[str, Any],
    prefix: str,
    fields: Sequence[str],
    issues: list[ValidationIssue],
) -> None:
    for field in fields:
        if field not in tbl or tbl[field] is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.{field}",
                    "G01_MISSING_FIELD",
                    f"missing required field '{prefix}.{field}'",
                )
            )
        elif isinstance(tbl[field], str) and not tbl[field].strip():
            issues.append(
                ValidationIssue(
                    f"{prefix}.{field}", "G01_EMPTY_FIELD", f"'{prefix}.{field}' must be non-empty"
                )
            )


def _require_nonempty_str_fields(
    tbl: Mapping[str, Any],
    prefix: str,
    fields: Sequence[str],
    issues: list[ValidationIssue],
) -> None:
    for field in fields:
        if field not in tbl or tbl[field] is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.{field}",
                    "G01_MISSING_FIELD",
                    f"missing required field '{prefix}.{field}'",
                )
            )
        elif not isinstance(tbl[field], str):
            issues.append(
                ValidationIssue(
                    f"{prefix}.{field}", "G01_TYPE", f"'{prefix}.{field}' must be a string"
                )
            )
        elif not tbl[field].strip():
            issues.append(
                ValidationIssue(
                    f"{prefix}.{field}", "G01_EMPTY_FIELD", f"'{prefix}.{field}' must be non-empty"
                )
            )


_BASE_RECORD_RE = re.compile(r"^(?P<record_id>[A-Za-z0-9._-]+)@(?P<sha12>[0-9a-f]{12})\Z")


def parse_base_record_ref(base_record: str) -> tuple[str, str]:
    """Parse ``<record_id>@<12-hex-sha>`` into ``(record_id, sha12)``."""
    m = _BASE_RECORD_RE.match(base_record.strip())
    if m is None:
        raise ValueError(f"base_record must match '<record_id>@<12-hex>', got {base_record!r}")
    return m.group("record_id"), m.group("sha12")


def _is_upstream_release_form(identity: Mapping[str, Any]) -> bool:
    return any(k in identity for k in ("package", "version", "artifact_sha256"))


def _validate_specification_identity(
    identity: Any,
    prefix: str,
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(identity, Mapping):
        issues.append(ValidationIssue(f"{prefix}.identity", "G01_TYPE", "identity must be a table"))
        return
    _require_nonempty_str_fields(identity, f"{prefix}.identity", ("sha256",), issues)
    sha = identity.get("sha256")
    if isinstance(sha, str) and sha.strip() and not is_sha256_hex(sha):
        issues.append(
            ValidationIssue(
                f"{prefix}.identity.sha256",
                "G01_VALUE",
                "specification identity.sha256 must be a 64-char lowercase hex sha256",
            )
        )


def resolve_authoritative_reference_from_list(
    references: Sequence[Mapping[str, Any]],
    reference_set: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Resolve the authoritative ``[[reference]]`` entry from *references* and optional *reference_set*.

    When *reference_set* specifies a scalar ``authoritative`` id, return the matching entry.
    Otherwise a single-entry *references* list resolves to ``references[0]``, and a multi-source
    list without ``[reference_set].authoritative`` raises ``ValueError``.
    """
    if (
        isinstance(references, (str, bytes))
        or not isinstance(references, Sequence)
        or not references
    ):
        raise ValueError("declaration must define at least one [[reference]] entry")
    if isinstance(reference_set, Mapping) and "authoritative" in reference_set:
        auth = reference_set.get("authoritative")
        if not isinstance(auth, str) or not auth.strip():
            raise ValueError("reference_set.authoritative must be a scalar non-empty string")
        matches = [r for r in references if isinstance(r, Mapping) and r.get("id") == auth]
        if not matches:
            raise ValueError(
                f"reference_set.authoritative {auth!r} does not match any [[reference]] id"
            )
        if len(matches) > 1:
            raise ValueError(f"duplicate [[reference]] id {auth!r}")
        return matches[0]
    if len(references) > 1:
        raise ValueError("multiple [[reference]] sources require [reference_set].authoritative")
    if not isinstance(references[0], Mapping):
        raise ValueError("reference[0] must be a table")
    return references[0]


def resolve_authoritative_reference(declaration: Mapping[str, Any]) -> Mapping[str, Any]:
    """Resolve the authoritative ``[[reference]]`` entry for a parity declaration (§3.14.1)."""
    refs = declaration.get("reference")
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        raise ValueError("declaration [[reference]] must be a list of tables")
    ref_set = declaration.get("reference_set")
    return resolve_authoritative_reference_from_list(
        refs,
        ref_set if isinstance(ref_set, Mapping) else None,
    )


def _validate_reference_identity(
    kind: str,
    identity: Any,
    prefix: str,
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(identity, Mapping):
        issues.append(ValidationIssue(f"{prefix}.identity", "G01_TYPE", "identity must be a table"))
        return
    if kind == "upstream_live":
        has_commit_form = any(k in identity for k in ("repo", "commit"))
        has_release_form = _is_upstream_release_form(identity)
        if has_commit_form and has_release_form:
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity",
                    "G01_CONFLICTING_IDENTITY",
                    "upstream_live identity cannot mix commit form (repo, commit) and release form (package, version, artifact_sha256)",
                )
            )
        elif has_release_form:
            _require_nonempty_str_fields(
                identity,
                f"{prefix}.identity",
                ("package", "version", "artifact_sha256"),
                issues,
            )
            asha = identity.get("artifact_sha256")
            if (
                isinstance(asha, str)
                and asha.strip()
                and not _SHA256_HEX_RE.match(asha.strip().lower())
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.identity.artifact_sha256",
                        "G01_VALUE",
                        "artifact_sha256 must be 64-hex sha256",
                    )
                )
        else:
            _require_nonempty_str_fields(identity, f"{prefix}.identity", ("repo", "commit"), issues)
    elif kind == "sealed_dump":
        _require_nonempty_str_fields(
            identity, f"{prefix}.identity", ("dump_sha256", "upstream_commit"), issues
        )
        dsha = identity.get("dump_sha256")
        if (
            isinstance(dsha, str)
            and dsha.strip()
            and not _SHA256_HEX_RE.match(dsha.strip().lower())
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity.dump_sha256",
                    "G01_VALUE",
                    "dump_sha256 must be 64-hex sha256",
                )
            )
        if not (
            _is_nonempty_str(identity.get("producer_record_id"))
            or _is_nonempty_str(identity.get("producer_run_id"))
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity.producer_run_id",
                    "G01_MISSING_FIELD",
                    "sealed_dump identity requires 'producer_record_id' or 'producer_run_id'",
                )
            )
    elif kind == "published_values":
        _require_nonempty_str_fields(
            identity, f"{prefix}.identity", ("doi", "locator", "transcription_run_id"), issues
        )
    elif kind == "experimental_data":
        _require_nonempty_str_fields(identity, f"{prefix}.identity", ("assay",), issues)
        if not (
            _is_nonempty_str(identity.get("accession"))
            or _is_nonempty_str(identity.get("dataset_sha256"))
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity.accession",
                    "G01_MISSING_FIELD",
                    "experimental_data identity requires 'accession' or 'dataset_sha256'",
                )
            )
    elif kind == "own_prior_version":
        _require_nonempty_str_fields(identity, f"{prefix}.identity", ("repo", "commit"), issues)
    elif kind == "reference_implementation":
        _require_nonempty_str_fields(
            identity, f"{prefix}.identity", ("repo", "commit", "entrypoint"), issues
        )
    elif kind == "chained_record":
        _require_nonempty_str_fields(
            identity,
            f"{prefix}.identity",
            ("base_record", "base_result_sha256", "repo", "commit"),
            issues,
        )
        brec = identity.get("base_record")
        if isinstance(brec, str) and brec.strip() and _BASE_RECORD_RE.match(brec.strip()) is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity.base_record",
                    "G01_VALUE",
                    f"base_record must match '<record_id>@<12-hex>', got {brec!r}",
                )
            )
        bsha = identity.get("base_result_sha256")
        if (
            isinstance(bsha, str)
            and bsha.strip()
            and not _SHA256_HEX_RE.match(bsha.strip().lower())
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.identity.base_result_sha256",
                    "G01_VALUE",
                    "base_result_sha256 must be 64-hex sha256",
                )
            )


def _validate_nc_expect_fields(
    nc_obj: Mapping[str, Any],
    prefix: str,
    issues: list[ValidationIssue],
) -> None:
    from bathos.parity.selectors import (
        NC_DOMAIN_SCOPES,
        SelectorSchemaError,
        validate_cell_selector_syntax,
    )

    if "expect_cells_mode" in nc_obj and nc_obj["expect_cells_mode"] is not None:
        ecm = nc_obj["expect_cells_mode"]
        if ecm not in ("exact", "subset"):
            issues.append(
                ValidationIssue(
                    f"{prefix}.expect_cells_mode",
                    "G01_ENUM",
                    f"expect_cells_mode must be 'exact' or 'subset', got {ecm!r}",
                )
            )
    if "domain_scope" in nc_obj and nc_obj["domain_scope"] is not None:
        ds = nc_obj["domain_scope"]
        if ds not in NC_DOMAIN_SCOPES:
            issues.append(
                ValidationIssue(
                    f"{prefix}.domain_scope",
                    "G01_ENUM",
                    f"domain_scope must be one of {sorted(NC_DOMAIN_SCOPES)}, got {ds!r}",
                )
            )
    if "expect_cells" in nc_obj and nc_obj["expect_cells"] is not None:
        ec = nc_obj["expect_cells"]
        if not isinstance(ec, list) or not ec:
            issues.append(
                ValidationIssue(
                    f"{prefix}.expect_cells",
                    "G01_SELECTOR_INVALID",
                    "expect_cells must be a non-empty list of cell selector tables",
                )
            )
            return
        try:
            validate_cell_selector_syntax(ec, allow_domain_scope=True)
        except SelectorSchemaError as exc:
            issues.append(
                ValidationIssue(f"{prefix}.expect_cells", "G01_SELECTOR_INVALID", str(exc))
            )


def _validate_use_entry(
    use: Any,
    prefix: str,
    issues: list[ValidationIssue],
    *,
    allow_fallback_only_kinds: bool = False,
    parity_mode: str = "confirmatory",
) -> None:
    if not isinstance(use, Mapping):
        issues.append(ValidationIssue(prefix, "G01_TYPE", f"{prefix} must be a table"))
        return
    _require_fields(
        use,
        prefix,
        ("id", "purpose", "output_type", "quantity", "parity_kind", "metric", "judgement_id"),
        issues,
    )
    _require_nonempty_str_fields(
        use,
        prefix,
        ("id", "purpose", "output_type", "quantity", "parity_kind", "judgement_id"),
        issues,
    )
    if "output_type" in use:
        ot = use["output_type"]
        if not isinstance(ot, str) or (ot not in OUTPUT_TYPES_BASE and not ot.startswith("other:")):
            issues.append(
                ValidationIssue(
                    f"{prefix}.output_type",
                    "G01_ENUM",
                    f"invalid output_type {ot!r}: use one of "
                    f"{', '.join(sorted(OUTPUT_TYPES_BASE))}, or 'other:<name>'",
                )
            )

    kind = use.get("parity_kind")
    if kind is not None and kind not in PARITY_KINDS:
        issues.append(
            ValidationIssue(f"{prefix}.parity_kind", "G01_ENUM", f"unknown parity_kind {kind!r}")
        )
    if allow_fallback_only_kinds and kind not in ("distributional", "behavioural"):
        issues.append(
            ValidationIssue(
                f"{prefix}.parity_kind",
                "G01_PRECISION_AMP_KIND",
                f"precision_amplification fallback_use.parity_kind must be 'distributional' or 'behavioural', got {kind!r}",
            )
        )

    metric = use.get("metric")
    if isinstance(metric, Mapping):
        _require_nonempty_str_fields(metric, f"{prefix}.metric", ("id", "impl"), issues)
        parsed_metric = parse_use_metric_spec(
            metric,
            parity_mode=parity_mode,
            prefix=f"{prefix}.metric",
            issues=issues,
        )
        if (
            kind in ("bitwise", "within_tolerance", "behavioural")
            and parsed_metric["source"] != "builtin"
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.metric.impl",
                    "G10_METRIC_FORBIDDEN_FOR_KIND",
                    f"custom metric {parsed_metric['impl']!r} is forbidden for parity_kind={kind!r}; only built-in metrics are allowed",
                )
            )
        metric_id = str(metric.get("id", "")).strip().lower()
        if metric_id in CORRELATION_RANK_METRICS and kind in PARITY_KINDS and kind != "association":
            issues.append(
                ValidationIssue(
                    f"{prefix}.metric.id",
                    "G10_CORRELATION_REQUIRES_ASSOCIATION",
                    f"correlation/rank metric {metric_id!r} requires parity_kind='association', got {kind!r}",
                )
            )
    elif metric is not None:
        issues.append(ValidationIssue(f"{prefix}.metric", "G01_TYPE", "metric must be a table"))

    has_neg = "negative_control" in use
    has_negs = "negative_controls" in use
    if not has_neg and not has_negs:
        issues.append(
            ValidationIssue(
                f"{prefix}.negative_control",
                "G01_MISSING_FIELD",
                f"missing required field '{prefix}.negative_control' or '{prefix}.negative_controls'",
            )
        )
    elif has_neg and has_negs:
        issues.append(
            ValidationIssue(
                f"{prefix}.negative_controls",
                "G01_CONFLICTING_FIELDS",
                f"{prefix} cannot declare both 'negative_control' and 'negative_controls'",
            )
        )
    if has_neg:
        neg = use.get("negative_control")
        if isinstance(neg, Mapping):
            _require_nonempty_str_fields(
                neg, f"{prefix}.negative_control", ("kind", "impl", "expect"), issues
            )
            _validate_nc_expect_fields(neg, f"{prefix}.negative_control", issues)
        else:
            issues.append(
                ValidationIssue(
                    f"{prefix}.negative_control", "G01_TYPE", "negative_control must be a table"
                )
            )
    if has_negs:
        negs = use.get("negative_controls")
        if not isinstance(negs, list):
            issues.append(
                ValidationIssue(
                    f"{prefix}.negative_controls",
                    "G01_TYPE",
                    "negative_controls must be an array of tables",
                )
            )
        elif not negs:
            issues.append(
                ValidationIssue(
                    f"{prefix}.negative_controls",
                    "G01_EMPTY_FIELD",
                    "negative_controls must contain at least one entry",
                )
            )
        else:
            seen_nc_ids: set[str] = set()
            for nc_idx, nc_item in enumerate(negs):
                nc_prefix = f"{prefix}.negative_controls[{nc_idx}]"
                if not isinstance(nc_item, Mapping):
                    issues.append(
                        ValidationIssue(
                            nc_prefix, "G01_TYPE", "negative_controls entry must be a table"
                        )
                    )
                    continue
                _require_fields(nc_item, nc_prefix, ("id", "kind", "impl", "expect"), issues)
                _require_nonempty_str_fields(
                    nc_item, nc_prefix, ("id", "kind", "impl", "expect"), issues
                )
                _validate_nc_expect_fields(nc_item, nc_prefix, issues)
                raw_nc_id = nc_item.get("id")
                if isinstance(raw_nc_id, str) and raw_nc_id.strip():
                    nc_id = raw_nc_id.strip()
                    if "__" in nc_id or "/" in nc_id or "\\" in nc_id or ".." in nc_id:
                        issues.append(
                            ValidationIssue(
                                f"{nc_prefix}.id",
                                "G01_VALUE",
                                f"negative_controls id {nc_id!r} must not contain '__', '/', '\\\\', or '..'",
                            )
                        )
                    elif nc_id in seen_nc_ids:
                        issues.append(
                            ValidationIssue(
                                f"{nc_prefix}.id",
                                "G01_DUPLICATE",
                                f"duplicate negative_controls id {nc_id!r}",
                            )
                        )
                    seen_nc_ids.add(nc_id)

    if kind == "association":
        _require_fields(
            use, prefix, ("pairing_unit", "min_n", "interval", "threshold", "multiplicity"), issues
        )
        _require_nonempty_str_fields(use, prefix, ("pairing_unit", "multiplicity"), issues)
        min_n = use.get("min_n")
        if min_n is not None and (
            isinstance(min_n, bool) or not isinstance(min_n, int) or min_n < 3
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.min_n",
                    "G01_MIN_N",
                    f"association min_n must be integer >= 3, got {min_n!r}",
                )
            )
        mult = use.get("multiplicity")
        if mult is not None and mult not in MULTIPLICITY_VALUES:
            issues.append(
                ValidationIssue(
                    f"{prefix}.multiplicity",
                    "G01_ENUM",
                    f"multiplicity must be holm|none, got {mult!r}",
                )
            )
        athr = use.get("threshold")
        if athr is not None:
            raw_val = athr.get("value") if isinstance(athr, Mapping) else athr
            if (
                isinstance(raw_val, bool)
                or not isinstance(raw_val, (int, float))
                or not math.isfinite(float(raw_val))
                or not (-1.0 <= float(raw_val) <= 1.0)
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.threshold",
                        "G10_NON_FINITE_PARAMETER",
                        f"association threshold must be a finite float in [-1, 1], got {athr!r}",
                    )
                )
        a_alpha = use.get("alpha")
        if a_alpha is not None and (
            isinstance(a_alpha, bool)
            or not isinstance(a_alpha, (int, float))
            or not math.isfinite(float(a_alpha))
            or not (0.0 < float(a_alpha) < 1.0)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.alpha",
                    "G10_NON_FINITE_PARAMETER",
                    f"association alpha must be a finite float in (0, 1), got {a_alpha!r}",
                )
            )
    elif kind == "distributional":
        _require_fields(
            use, prefix, ("delta", "independent_unit", "procedure", "alpha", "multiplicity"), issues
        )
        _require_nonempty_str_fields(
            use, prefix, ("independent_unit", "procedure", "multiplicity"), issues
        )
        d_delta = use.get("delta")
        if d_delta is not None and (
            isinstance(d_delta, bool)
            or not isinstance(d_delta, (int, float))
            or not math.isfinite(float(d_delta))
            or float(d_delta) <= 0.0
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.delta",
                    "G10_NON_FINITE_PARAMETER",
                    f"distributional delta must be a finite float > 0, got {d_delta!r}",
                )
            )
        d_alpha = use.get("alpha")
        if d_alpha is not None and (
            isinstance(d_alpha, bool)
            or not isinstance(d_alpha, (int, float))
            or not math.isfinite(float(d_alpha))
            or not (0.0 < float(d_alpha) < 1.0)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.alpha",
                    "G10_NON_FINITE_PARAMETER",
                    f"distributional alpha must be a finite float in (0, 1), got {d_alpha!r}",
                )
            )
        if use.get("procedure") not in DISTRIBUTIONAL_PROCEDURES:
            issues.append(
                ValidationIssue(
                    f"{prefix}.procedure",
                    "G01_ENUM",
                    f"distributional procedure must be ci_within_margin|tost, got {use.get('procedure')!r}",
                )
            )
        if use.get("multiplicity") not in MULTIPLICITY_VALUES:
            issues.append(
                ValidationIssue(
                    f"{prefix}.multiplicity",
                    "G01_ENUM",
                    f"multiplicity must be holm|none, got {use.get('multiplicity')!r}",
                )
            )
    elif kind == "behavioural":
        _require_fields(use, prefix, ("decision_function", "threshold"), issues)
        _require_nonempty_str_fields(use, prefix, ("decision_function",), issues)
        df_spec = use.get("decision_function")
        if isinstance(df_spec, str) and df_spec.strip():
            _parsed_df, df_issues = parse_decision_function_spec(
                df_spec, prefix=f"{prefix}.decision_function"
            )
            issues.extend(df_issues)
        thr = use.get("threshold")
        if thr is not None and (
            isinstance(thr, bool)
            or not isinstance(thr, (int, float))
            or not math.isfinite(float(thr))
            or not (0.0 < float(thr) <= 1.0)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.threshold",
                    "G01_VALUE",
                    f"behavioural threshold must be in (0, 1], got {thr!r}",
                )
            )
    elif kind == "approximate":
        _require_fields(
            use,
            prefix,
            ("quality_metric", "quality_budget", "gained_quantity", "gained_measurement"),
            issues,
        )
        _require_nonempty_str_fields(
            use, prefix, ("quality_metric", "gained_quantity", "gained_measurement"), issues
        )
        qm = str(use.get("quality_metric") or "").strip()
        metric_tbl = use.get("metric")
        metric_id = (
            str(metric_tbl.get("id") or "").strip() if isinstance(metric_tbl, Mapping) else ""
        )
        if qm in {"exact_match_rate", "agreement_rate"} or metric_id in {
            "exact_match_rate",
            "agreement_rate",
        }:
            qb = use.get("quality_budget")
            raw_thr: Any = None
            if isinstance(qb, Mapping):
                for key in ("threshold", "min_agreement", "lower_bound"):
                    if qb.get(key) is not None:
                        raw_thr = qb.get(key)
                        break
            else:
                raw_thr = qb
            if (
                isinstance(raw_thr, bool)
                or not isinstance(raw_thr, (int, float))
                or not math.isfinite(float(raw_thr))
                or not (0.0 < float(raw_thr) <= 1.0)
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.quality_budget",
                        "G01_VALUE",
                        "agreement quality_budget must be a finite threshold in (0, 1], "
                        f"got {qb!r}",
                    )
                )

    if "rejects_with" in use and use["rejects_with"] is not None:
        rw = use["rejects_with"]
        if not isinstance(rw, list):
            issues.append(
                ValidationIssue(
                    f"{prefix}.rejects_with",
                    "G01_TYPE",
                    "rejects_with must be a list of exception names or non-zero integer exit statuses",
                )
            )
        else:
            for rw_idx, item in enumerate(rw):
                if isinstance(item, bool) or not isinstance(item, (str, int)):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.rejects_with[{rw_idx}]",
                            "G01_TYPE",
                            f"rejects_with entry must be non-empty str or non-zero int, got {item!r}",
                        )
                    )
                elif isinstance(item, str) and not item.strip():
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.rejects_with[{rw_idx}]",
                            "G01_EMPTY_FIELD",
                            "rejects_with string entry must be non-empty",
                        )
                    )
                elif isinstance(item, int) and item == 0:
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.rejects_with[{rw_idx}]",
                            "G01_VALUE",
                            "rejects_with exit status must be non-zero (0 indicates acceptance)",
                        )
                    )

    for opt_bool in ("report_in_scope_refused", "compare_refusal_codes", "stochastic"):
        if opt_bool in use and use[opt_bool] is not None and not isinstance(use[opt_bool], bool):
            issues.append(
                ValidationIssue(f"{prefix}.{opt_bool}", "G01_TYPE", f"{opt_bool} must be a boolean")
            )
    if use.get("stochastic") is True:
        has_interval = use.get("interval") is not None and (
            not isinstance(use.get("interval"), str) or bool(str(use.get("interval")).strip())
        )
        raw_min_n = use.get("min_n")
        has_min_n = (
            raw_min_n is not None
            and not isinstance(raw_min_n, bool)
            and isinstance(raw_min_n, int)
            and raw_min_n >= 2
        )
        if not has_interval and not has_min_n:
            issues.append(
                ValidationIssue(
                    f"{prefix}.stochastic",
                    "G01_MIN_N",
                    f"{prefix} with stochastic=true requires 'interval' or integer min_n >= 2",
                )
            )

    if "floor_multiple" in use:
        fm = use["floor_multiple"]
        if (
            isinstance(fm, bool)
            or not isinstance(fm, (int, float))
            or not math.isfinite(float(fm))
            or fm <= 0
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.floor_multiple", "G01_VALUE", "floor_multiple must be finite and > 0"
                )
            )
        if not _is_nonempty_str(use.get("judgement_id")):
            issues.append(
                ValidationIssue(
                    f"{prefix}.judgement_id",
                    "G01_MISSING_FIELD",
                    "per-use floor_multiple requires non-empty judgement_id",
                )
            )

    if "precedent" in use and use["precedent"] is not None:
        prec = use["precedent"]
        if not isinstance(prec, Mapping):
            issues.append(
                ValidationIssue(f"{prefix}.precedent", "G01_TYPE", "precedent must be a table")
            )
        else:
            unknown_p = sorted(set(prec) - {"followed", "departure_reason"})
            if unknown_p:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.precedent",
                        "G01_VALUE",
                        f"precedent has unknown field(s): {', '.join(unknown_p)}",
                    )
                )
            if "followed" in prec and (
                not isinstance(prec["followed"], list)
                or any(not isinstance(item, str) or not item.strip() for item in prec["followed"])
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.precedent.followed",
                        "G01_TYPE",
                        "precedent.followed must be a list of non-empty strings",
                    )
                )
            if "departure_reason" in prec and not isinstance(prec["departure_reason"], str):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.precedent.departure_reason",
                        "G01_TYPE",
                        "precedent.departure_reason must be a string",
                    )
                )

    if "precision_amplification" in use:
        pa = use["precision_amplification"]
        if kind not in ("bitwise", "within_tolerance"):
            issues.append(
                ValidationIssue(
                    f"{prefix}.precision_amplification",
                    "G01_PRECISION_AMP_HOST_KIND",
                    "precision_amplification is valid only on bitwise or within_tolerance uses",
                )
            )
        if not isinstance(pa, Mapping):
            issues.append(
                ValidationIssue(
                    f"{prefix}.precision_amplification",
                    "G01_TYPE",
                    "precision_amplification must be a table",
                )
            )
        else:
            _require_fields(
                pa,
                f"{prefix}.precision_amplification",
                ("fallback_use", "max_useful_tolerance"),
                issues,
            )
            if "fallback_use" in pa:
                _validate_use_entry(
                    pa["fallback_use"],
                    f"{prefix}.precision_amplification.fallback_use",
                    issues,
                    allow_fallback_only_kinds=True,
                    parity_mode=parity_mode,
                )
            mut = pa.get("max_useful_tolerance")
            if isinstance(mut, Mapping):
                for dtype_name, band in mut.items():
                    if not isinstance(band, Mapping):
                        issues.append(
                            ValidationIssue(
                                f"{prefix}.precision_amplification.max_useful_tolerance.{dtype_name}",
                                "G01_TYPE",
                                "max_useful_tolerance entry must have {atol, rtol}",
                            )
                        )
                    else:
                        _require_fields(
                            band,
                            f"{prefix}.precision_amplification.max_useful_tolerance.{dtype_name}",
                            ("atol", "rtol"),
                            issues,
                        )
                        for num_f in ("atol", "rtol"):
                            val = band.get(num_f)
                            if val is not None and (
                                isinstance(val, bool)
                                or not isinstance(val, (int, float))
                                or not math.isfinite(float(val))
                                or val < 0
                            ):
                                issues.append(
                                    ValidationIssue(
                                        f"{prefix}.precision_amplification.max_useful_tolerance.{dtype_name}.{num_f}",
                                        "G01_VALUE",
                                        f"{num_f} must be finite and >= 0",
                                    )
                                )
            elif mut is not None:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.precision_amplification.max_useful_tolerance",
                        "G01_TYPE",
                        "max_useful_tolerance must be a table keyed by dtype",
                    )
                )

    if use.get("shape_exceptions") is not None:
        _validate_shape_exceptions(use, prefix, issues)
    if "tensor_dtypes" in use and use["tensor_dtypes"] is not None:
        _validate_tensor_dtype_map(use["tensor_dtypes"], f"{prefix}.tensor_dtypes", issues)
    for bkey in ("allow_higher_precision_cast", "strict_tensor_keys"):
        if bkey in use and use[bkey] is not None and not isinstance(use[bkey], bool):
            issues.append(
                ValidationIssue(f"{prefix}.{bkey}", "G01_TYPE", f"{bkey} must be a boolean")
            )


def _validate_shape_exceptions(
    use: Mapping[str, Any], prefix: str, issues: list[ValidationIssue]
) -> None:
    where = f"{prefix}.shape_exceptions"
    entries = use["shape_exceptions"]
    if not isinstance(entries, list) or not all(isinstance(e, Mapping) for e in entries):
        issues.append(
            ValidationIssue(
                where, "G01_TYPE", "shape_exceptions must be a list of {output, reason} tables"
            )
        )
        return
    kind = use.get("parity_kind")
    metric = use.get("metric")
    impl = str(metric.get("impl") or "") if isinstance(metric, Mapping) else ""
    if entries and (
        kind in ("bitwise", "within_tolerance")
        or (kind == "approximate" and impl.startswith("bathos.parity.metrics:"))
    ):
        issues.append(
            ValidationIssue(
                where,
                "G01_VALUE",
                f"this {kind} use compares element by element, so its outputs need the "
                "reference's shape; bring them into that shape inside the recorded call",
            )
        )
    seen: set[str] = set()
    for idx, entry in enumerate(entries):
        _require_fields(entry, f"{where}[{idx}]", ("output", "reason"), issues)
        _require_nonempty_str_fields(entry, f"{where}[{idx}]", ("output", "reason"), issues)
        if unknown := sorted(set(entry) - {"output", "reason"}):
            issues.append(
                ValidationIssue(f"{where}[{idx}]", "G01_VALUE", f"unknown key(s) {unknown}")
            )
        if not all(
            re.sub(r"\s", " ", str(entry.get(k) or "")).isprintable()
            and len(str(entry.get(k) or "").splitlines()) <= 1
            and "\t" not in str(entry.get(k) or "")
            for k in ("output", "reason")
        ):
            issues.append(
                ValidationIssue(
                    f"{where}[{idx}]", "G01_VALUE", "output and reason must each be one line of text without tabs or control characters"
                )
            )
        output = str(entry.get("output"))
        if output in seen:
            issues.append(
                ValidationIssue(f"{where}[{idx}]", "G01_VALUE", f"output {output!r} is named twice")
            )
        seen.add(output)


def _norm_dtype_or_none(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    if raw == STRING_DTYPE:
        return STRING_DTYPE
    try:
        return normalize_dtype_str(raw)
    except ValueError:
        return None


def _validate_tensor_dtype_map(
    raw_map: Any,
    prefix: str,
    issues: list[ValidationIssue],
) -> dict[str, str]:
    if not isinstance(raw_map, Mapping):
        issues.append(ValidationIssue(prefix, "G01_TYPE", f"{prefix} must be a table"))
        return {}
    normalized: dict[str, str] = {}
    for k, v in raw_map.items():
        if (
            not isinstance(k, str)
            or not k.strip()
            or "\x00" in k
            or "/" in k
            or "\\" in k
            or ".." in k
            or k.endswith(".offsets")
            or k.endswith(".utf8")
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.{k!r}",
                    "G01_VALUE",
                    f"invalid tensor_dtypes key {k!r}: must be non-empty safe identifier without '/', '\\\\', '..', NUL, '.offsets', or '.utf8'",
                )
            )
            continue
        norm_dt = _norm_dtype_or_none(v)
        if norm_dt is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.{k}",
                    "G01_VALUE",
                    f"invalid dtype {v!r} for tensor key {k!r}",
                )
            )
            continue
        normalized[k] = norm_dt
    return normalized


_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{8,}\Z")
_HEX_SEQ_ASC = "0123456789abcdef" * 2
_HEX_SEQ_DESC = "fedcba9876543210" * 2
_SENTINEL_JDG_RE = re.compile(r"^jdg_0{12,}[0-9a-f]{0,4}\Z", re.IGNORECASE)
_SENTINEL_TOKEN_RE = re.compile(
    r"(?:^|[:/@._-])(pending|todo|tbd|fixme|changeme|placeholder|unknown)(?:$|[:/@._-])",
    re.IGNORECASE,
)
_ANGLE_PLACEHOLDER_RE = re.compile(r"<[^>]+>")
_RUN_ID_ZERO_RE = re.compile(r"^run_0+\Z", re.IGNORECASE)
_SCAFFOLD_URL_RE = re.compile(
    r"(?:^|[:/@.])(?:github\.com/example|example\.com|example\.org)(?:$|[:/?#\s])",
    re.IGNORECASE,
)

_PLACEHOLDER_HINT = " (replace before declare/amend, or pass --draft to bth parity validate)"


def _is_low_entropy_hex_digest(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    h = raw.strip().lower()
    if not _HEX_DIGEST_RE.match(h):
        return False
    if len(set(h)) == 1:
        return True
    if h.startswith("00000000") or h.endswith("00000000"):
        return True
    for unit_len in (2, 4, 8):
        if (
            len(h) >= unit_len * 2
            and len(h) % unit_len == 0
            and h == h[:unit_len] * (len(h) // unit_len)
        ):
            return True
    return any(
        h[i : i + 8] in _HEX_SEQ_ASC or h[i : i + 8] in _HEX_SEQ_DESC for i in range(len(h) - 7)
    )


def _has_sentinel_pin_token(raw: Any, *, is_run_id: bool = False) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if _SENTINEL_TOKEN_RE.search(s):
        return "sentinel token (pending/todo/tbd/fixme/changeme/placeholder/unknown)"
    if "@deadbeef" in s.lower():
        return "'@deadbeef' placeholder"
    if _ANGLE_PLACEHOLDER_RE.search(s):
        return "angle-bracket template placeholder"
    if _SCAFFOLD_URL_RE.search(s):
        return "scaffold example URL"
    if is_run_id and (_RUN_ID_ZERO_RE.match(s) or s.lower() == "synthetic"):
        return "synthetic/zero run_id placeholder"
    return None


def _check_hex_placeholder(val: Any, path: str, issues: list[ValidationIssue]) -> None:
    if _is_low_entropy_hex_digest(val):
        issues.append(
            ValidationIssue(
                path,
                "G01_PLACEHOLDER",
                f"low-entropy or sentinel hex digest in '{path}'{_PLACEHOLDER_HINT}",
            )
        )


def _check_pin_placeholder(
    val: Any, path: str, issues: list[ValidationIssue], *, is_run_id: bool = False
) -> None:
    reason = _has_sentinel_pin_token(val, is_run_id=is_run_id)
    if reason is not None:
        issues.append(
            ValidationIssue(
                path,
                "G01_PLACEHOLDER",
                f"{reason} in '{path}'{_PLACEHOLDER_HINT}",
            )
        )


def _check_jdg_placeholder(val: Any, path: str, issues: list[ValidationIssue]) -> None:
    if isinstance(val, str) and _SENTINEL_JDG_RE.match(val.strip()):
        issues.append(
            ValidationIssue(
                path,
                "G01_PLACEHOLDER",
                f"sentinel judgement id in '{path}'{_PLACEHOLDER_HINT}",
            )
        )


def _check_use_placeholders(use_obj: Any, prefix: str, issues: list[ValidationIssue]) -> None:
    if not isinstance(use_obj, Mapping):
        return
    _check_jdg_placeholder(use_obj.get("judgement_id"), f"{prefix}.judgement_id", issues)
    metric = use_obj.get("metric")
    if isinstance(metric, Mapping):
        _check_pin_placeholder(metric.get("impl"), f"{prefix}.metric.impl", issues)
    neg = use_obj.get("negative_control")
    if isinstance(neg, Mapping):
        _check_pin_placeholder(neg.get("impl"), f"{prefix}.negative_control.impl", issues)
    negs = use_obj.get("negative_controls")
    if isinstance(negs, list):
        for nc_idx, nc_item in enumerate(negs):
            if isinstance(nc_item, Mapping):
                _check_pin_placeholder(
                    nc_item.get("impl"), f"{prefix}.negative_controls[{nc_idx}].impl", issues
                )
    _check_pin_placeholder(use_obj.get("decision_function"), f"{prefix}.decision_function", issues)


def detect_placeholders(data: Mapping[str, Any]) -> list[ValidationIssue]:
    """Detect scaffold/sentinel placeholders in structured pin, digest, and judgement fields."""
    issues: list[ValidationIssue] = []

    parity = data.get("parity")
    if isinstance(parity, Mapping):
        sup = parity.get("supersedes")
        if isinstance(sup, str) and "@" in sup:
            _check_hex_placeholder(sup.rsplit("@", 1)[1], "parity.supersedes", issues)

    reg = data.get("registry")
    if isinstance(reg, Mapping):
        _check_hex_placeholder(reg.get("registry_id"), "registry.registry_id", issues)

    impl = data.get("implementation")
    if isinstance(impl, Mapping):
        _check_pin_placeholder(impl.get("repo"), "implementation.repo", issues)
        weights = impl.get("weights")
        if isinstance(weights, Mapping):
            for hf in (
                "artifact_sha256",
                "attested_source_checkpoint_sha256",
                "weights_lock_sha256",
                "source_leaf_hash",
                "conversion_script_sha256",
                "hf_revision",
            ):
                _check_hex_placeholder(weights.get(hf), f"implementation.weights.{hf}", issues)
            for pf in ("artifact_path", "attested_source_checkpoint", "hf_repo"):
                _check_pin_placeholder(weights.get(pf), f"implementation.weights.{pf}", issues)

    refs = data.get("reference")
    if isinstance(refs, list):
        for idx, ref in enumerate(refs):
            if not isinstance(ref, Mapping):
                continue
            _check_jdg_placeholder(
                ref.get("permitted_use_basis"), f"reference[{idx}].permitted_use_basis", issues
            )
            ident = ref.get("identity")
            if not isinstance(ident, Mapping):
                continue
            for hf in (
                "dump_sha256",
                "upstream_commit",
                "commit",
                "artifact_sha256",
                "dataset_sha256",
                "base_result_sha256",
                "weights_sha256",
            ):
                _check_hex_placeholder(ident.get(hf), f"reference[{idx}].identity.{hf}", issues)
            _check_hex_placeholder(ident.get("sha256"), f"reference[{idx}].identity.sha256", issues)
            for pf in (
                "producer_run_id",
                "producer_record_id",
                "transcription_run_id",
                "base_record",
                "commit",
                "upstream_commit",
                "repo",
                "package",
                "entrypoint",
            ):
                _check_pin_placeholder(
                    ident.get(pf),
                    f"reference[{idx}].identity.{pf}",
                    issues,
                    is_run_id=(pf in ("producer_run_id", "transcription_run_id")),
                )

    uses = data.get("use")
    if isinstance(uses, list):
        for idx, use in enumerate(uses):
            _check_use_placeholders(use, f"use[{idx}]", issues)
            if isinstance(use, Mapping):
                pa = use.get("precision_amplification")
                if isinstance(pa, Mapping):
                    _check_use_placeholders(
                        pa.get("fallback_use"),
                        f"use[{idx}].precision_amplification.fallback_use",
                        issues,
                    )

    tolerances = data.get("tolerance")
    if isinstance(tolerances, list):
        for idx, tol in enumerate(tolerances):
            if not isinstance(tol, Mapping):
                continue
            _check_jdg_placeholder(
                tol.get("judgement_id"), f"tolerance[{idx}].judgement_id", issues
            )
            be = tol.get("basis_evidence")
            if isinstance(be, Mapping):
                _check_hex_placeholder(
                    be.get("dump_sha256"), f"tolerance[{idx}].basis_evidence.dump_sha256", issues
                )
                _check_pin_placeholder(
                    be.get("run_id"),
                    f"tolerance[{idx}].basis_evidence.run_id",
                    issues,
                    is_run_id=True,
                )

    cell_plan = data.get("cell_plan")
    if isinstance(cell_plan, list):
        for idx, cell in enumerate(cell_plan):
            if not isinstance(cell, Mapping):
                continue
            _check_hex_placeholder(
                cell.get("corpus_sha256"), f"cell_plan[{idx}].corpus_sha256", issues
            )
            incompat = cell.get("incompatibility")
            if isinstance(incompat, Mapping):
                fb = incompat.get("fallback_use")
                if fb is not None:
                    _check_use_placeholders(
                        fb,
                        f"cell_plan[{idx}].incompatibility.fallback_use",
                        issues,
                    )
                _check_pin_placeholder(
                    incompat.get("discrepancy_id"),
                    f"cell_plan[{idx}].incompatibility.discrepancy_id",
                    issues,
                )
            _check_pin_placeholder(
                cell.get("discrepancy_id"), f"cell_plan[{idx}].discrepancy_id", issues
            )
            disc_ids = cell.get("discrepancy_ids")
            if isinstance(disc_ids, list):
                for j, did in enumerate(disc_ids):
                    _check_pin_placeholder(did, f"cell_plan[{idx}].discrepancy_ids[{j}]", issues)

    waivers = data.get("waiver")
    if isinstance(waivers, list):
        for idx, w in enumerate(waivers):
            if isinstance(w, Mapping):
                _check_jdg_placeholder(w.get("judgement_id"), f"waiver[{idx}].judgement_id", issues)

    am = data.get("amendment")
    if isinstance(am, Mapping):
        _check_jdg_placeholder(am.get("judgement_id"), "amendment.judgement_id", issues)

    ref_set = data.get("reference_set")
    if isinstance(ref_set, Mapping):
        _check_jdg_placeholder(
            ref_set.get("authority_judgement"), "reference_set.authority_judgement", issues
        )

    checks = data.get("check")
    if isinstance(checks, list):
        for idx, chk in enumerate(checks):
            if not isinstance(chk, Mapping):
                continue
            _check_pin_placeholder(chk.get("impl"), f"check[{idx}].impl", issues)
            _check_jdg_placeholder(chk.get("proposed_by"), f"check[{idx}].proposed_by", issues)
            for ctrl_key in ("positive_control", "negative_control"):
                ctrl = chk.get(ctrl_key)
                if isinstance(ctrl, Mapping):
                    _check_pin_placeholder(
                        ctrl.get("impl"), f"check[{idx}].{ctrl_key}.impl", issues
                    )

    rng = data.get("rng")
    if isinstance(rng, Mapping):
        _check_hex_placeholder(rng.get("stream_bundle_sha256"), "rng.stream_bundle_sha256", issues)
        uses_rng = rng.get("uses")
        if isinstance(uses_rng, Mapping):
            for uid, entry in uses_rng.items():
                if isinstance(entry, Mapping):
                    _check_hex_placeholder(
                        entry.get("stream_bundle_sha256"),
                        f"rng.uses.{uid}.stream_bundle_sha256",
                        issues,
                    )
        for key, val in rng.items():
            if key not in (
                "strategy",
                "draw_sites",
                "scheme_mapping",
                "stream_bundle_sha256",
                "uses",
            ) and isinstance(val, Mapping):
                _check_hex_placeholder(
                    val.get("stream_bundle_sha256"), f"rng.{key}.stream_bundle_sha256", issues
                )

    prov = data.get("provenance")
    if isinstance(prov, Mapping):
        _check_hex_placeholder(
            prov.get("deny_policy_sha256"), "provenance.deny_policy_sha256", issues
        )
        _check_hex_placeholder(
            prov.get("verifier_only_toml_sha256"), "provenance.verifier_only_toml_sha256", issues
        )
        specs = prov.get("spec_sha256")
        if isinstance(specs, list):
            for idx, ssha in enumerate(specs):
                _check_hex_placeholder(ssha, f"provenance.spec_sha256[{idx}]", issues)
        for mod_path, mod_entry in _iter_provenance_modules(prov):
            if isinstance(mod_entry, Mapping):
                _check_hex_placeholder(mod_entry.get("revision"), f"{mod_path}.revision", issues)
                _check_pin_placeholder(mod_entry.get("revision"), f"{mod_path}.revision", issues)
                _check_pin_placeholder(mod_entry.get("upstream"), f"{mod_path}.upstream", issues)

    shared_stages = data.get("shared_stage")
    if isinstance(shared_stages, list):
        for idx, st in enumerate(shared_stages):
            if isinstance(st, Mapping):
                _check_pin_placeholder(st.get("version"), f"shared_stage[{idx}].version", issues)

    return issues


def _iter_provenance_modules(prov: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """Collect ``(path, entry)`` pairs for module entries inside ``[provenance]``."""
    out: list[tuple[str, Any]] = []
    mods = prov.get("modules")
    if isinstance(mods, list):
        for idx, entry in enumerate(mods):
            out.append((f"provenance.modules[{idx}]", entry))
    elif isinstance(mods, Mapping):
        for name, entry in mods.items():
            out.append((f"provenance.modules.{name}", entry))
    for key, val in prov.items():
        if key not in _PROVENANCE_TOP_KEYS and isinstance(val, Mapping):
            out.append((f"provenance.{key}", val))
    return out


def _is_clean_room_provenance(prov: Any) -> bool:
    if not isinstance(prov, Mapping):
        return False
    if any(k in prov for k in _CLEANROOM_FIELDS):
        return True
    return any(
        isinstance(entry, Mapping) and entry.get("relationship") == "clean_room"
        for _path, entry in _iter_provenance_modules(prov)
    )


def _validate_seam_table(seam: Any, prefix: str, issues: list[ValidationIssue]) -> None:
    if not isinstance(seam, Mapping):
        issues.append(ValidationIssue(prefix, "G01_TYPE", f"{prefix} must be a table"))
        return
    _require_nonempty_str_fields(seam, prefix, ("adapter",), issues)
    if "locator" not in seam or seam["locator"] is None:
        issues.append(
            ValidationIssue(
                f"{prefix}.locator",
                "G01_MISSING_FIELD",
                f"missing required field '{prefix}.locator'",
            )
        )
    elif not isinstance(seam["locator"], str):
        issues.append(
            ValidationIssue(f"{prefix}.locator", "G01_TYPE", f"'{prefix}.locator' must be a string")
        )
    if (
        "allow_constant" in seam
        and seam["allow_constant"] is not None
        and not isinstance(seam["allow_constant"], bool)
    ):
        issues.append(
            ValidationIssue(
                f"{prefix}.allow_constant", "G01_TYPE", "allow_constant must be a boolean"
            )
        )


def _validate_component_tree(
    components: Any,
    issues: list[ValidationIssue],
    *,
    is_clean_room: bool,
) -> set[str]:
    comp_ids: set[str] = set()
    if not isinstance(components, list):
        issues.append(
            ValidationIssue("component", "G01_TYPE", "[[component]] must be an array of tables")
        )
        return comp_ids
    if not components:
        issues.append(
            ValidationIssue(
                "component", "G01_EMPTY", "[[component]] must not be empty when declared"
            )
        )
        return comp_ids

    parents: dict[str, str] = {}
    has_root = False
    for idx, comp in enumerate(components):
        prefix = f"component[{idx}]"
        if not isinstance(comp, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "component entry must be a table"))
            continue
        _require_nonempty_str_fields(comp, prefix, ("id", "kind"), issues)
        if "parent" not in comp or comp["parent"] is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.parent",
                    "G01_MISSING_FIELD",
                    f"missing required field '{prefix}.parent'",
                )
            )
        elif not isinstance(comp["parent"], str):
            issues.append(
                ValidationIssue(
                    f"{prefix}.parent", "G01_TYPE", f"'{prefix}.parent' must be a string"
                )
            )
        elif comp["parent"] == "":
            has_root = True

        cid = comp.get("id")
        if _is_nonempty_str(cid):
            cid_s = str(cid)
            if cid_s in comp_ids:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.id", "G01_DUPLICATE", f"duplicate component id {cid_s!r}"
                    )
                )
            else:
                comp_ids.add(cid_s)
                if isinstance(comp.get("parent"), str):
                    parents[cid_s] = comp["parent"]

        ckind = comp.get("kind")
        if ckind is not None and ckind not in COMPONENT_KINDS:
            issues.append(
                ValidationIssue(f"{prefix}.kind", "G01_ENUM", f"invalid component kind {ckind!r}")
            )

        if "seam" not in comp or comp["seam"] is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.seam", "G01_MISSING_FIELD", f"missing required field '{prefix}.seam'"
                )
            )
        else:
            _validate_seam_table(comp["seam"], f"{prefix}.seam", issues)

        if "order" in comp and comp["order"] is not None:
            order_val = comp["order"]
            if isinstance(order_val, bool) or not isinstance(order_val, int) or order_val < 0:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.order", "G01_VALUE", "order must be a non-negative integer"
                    )
                )

        if (
            "track_node_graph" in comp
            and comp["track_node_graph"] is not None
            and not isinstance(comp["track_node_graph"], bool)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.track_node_graph",
                    "G01_TYPE",
                    "track_node_graph must be a boolean",
                )
            )

        if "reference_seam" in comp and comp["reference_seam"] is not None:
            if is_clean_room:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.reference_seam",
                        "G01_FORBIDDEN_FIELD",
                        "[[component]].reference_seam is verifier-only in clean_room records and must be stored in the sha256-referenced verifier-only TOML (D3)",
                    )
                )
            else:
                _validate_seam_table(comp["reference_seam"], f"{prefix}.reference_seam", issues)

        if "precision_partition" in comp and comp["precision_partition"] is not None:
            pp = comp["precision_partition"]
            pp_prefix = f"{prefix}.precision_partition"
            if not isinstance(pp, Mapping):
                issues.append(
                    ValidationIssue(pp_prefix, "G01_TYPE", "precision_partition must be a table")
                )
            else:
                _require_fields(pp, pp_prefix, ("target_dtype", "rationale"), issues)
                _require_nonempty_str_fields(pp, pp_prefix, ("target_dtype", "rationale"), issues)
                td = pp.get("target_dtype")
                if _is_nonempty_str(td):
                    try:
                        normalize_dtype_str(str(td))
                    except ValueError:
                        issues.append(
                            ValidationIssue(
                                f"{pp_prefix}.target_dtype",
                                "G01_VALUE",
                                f"invalid target_dtype {td!r}",
                            )
                        )
                if "preserve_dtypes" in pp and pp["preserve_dtypes"] is not None:
                    _validate_tensor_dtype_map(
                        pp["preserve_dtypes"], f"{pp_prefix}.preserve_dtypes", issues
                    )

        if "precision_qualification" in comp and comp["precision_qualification"] is not None:
            pq = comp["precision_qualification"]
            pq_prefix = f"{prefix}.precision_qualification"
            if not isinstance(pq, Mapping):
                issues.append(
                    ValidationIssue(
                        pq_prefix, "G01_TYPE", "precision_qualification must be a table"
                    )
                )
            else:
                _require_fields(
                    pq,
                    pq_prefix,
                    ("baseline_use_id", "max_output_degradation_rtol"),
                    issues,
                )
                _require_nonempty_str_fields(pq, pq_prefix, ("baseline_use_id",), issues)
                rtol_val = pq.get("max_output_degradation_rtol")
                if rtol_val is not None and (
                    isinstance(rtol_val, bool)
                    or not isinstance(rtol_val, (int, float))
                    or not math.isfinite(float(rtol_val))
                    or not (0.0 <= float(rtol_val) < 1.0)
                ):
                    issues.append(
                        ValidationIssue(
                            f"{pq_prefix}.max_output_degradation_rtol",
                            "G01_VALUE",
                            f"max_output_degradation_rtol must be a finite float in [0.0, 1.0), got {rtol_val!r}",
                        )
                    )
                if (
                    "max_output_degradation_atol" in pq
                    and pq["max_output_degradation_atol"] is not None
                ):
                    atol_val = pq["max_output_degradation_atol"]
                    if (
                        isinstance(atol_val, bool)
                        or not isinstance(atol_val, (int, float))
                        or not math.isfinite(float(atol_val))
                        or float(atol_val) < 0.0
                    ):
                        issues.append(
                            ValidationIssue(
                                f"{pq_prefix}.max_output_degradation_atol",
                                "G01_VALUE",
                                f"max_output_degradation_atol must be a finite float >= 0.0, got {atol_val!r}",
                            )
                        )
                if "qualification_status" in pq and pq["qualification_status"] is not None:
                    qs = pq["qualification_status"]
                    if not isinstance(qs, str) or qs not in PRECISION_QUALIFICATION_STATUSES:
                        issues.append(
                            ValidationIssue(
                                f"{pq_prefix}.qualification_status",
                                "G01_ENUM",
                                f"qualification_status must be 'qualified' or 'unqualified', got {qs!r}",
                            )
                        )

    if comp_ids and not has_root:
        issues.append(
            ValidationIssue(
                "component",
                "G01_MISSING_ROOT",
                "[[component]] must declare at least one root with parent = ''",
            )
        )

    for cid_s, parent_id in parents.items():
        if parent_id and parent_id not in comp_ids:
            issues.append(
                ValidationIssue(
                    "component",
                    "G01_UNKNOWN_COMPONENT",
                    f"component {cid_s!r} references unknown parent {parent_id!r}",
                )
            )
    # Cycle detection
    for cid_s in parents:
        seen: set[str] = set()
        cur = cid_s
        while cur:
            if cur in seen:
                issues.append(
                    ValidationIssue(
                        "component",
                        "G01_COMPONENT_CYCLE",
                        f"component parent cycle involving {cur!r}",
                    )
                )
                break
            seen.add(cur)
            cur = parents.get(cur, "")

    return comp_ids


def _validate_rng_entry(entry: Any, prefix: str, issues: list[ValidationIssue]) -> None:
    if not isinstance(entry, Mapping):
        issues.append(ValidationIssue(prefix, "G01_TYPE", f"{prefix} must be a table"))
        return
    _require_nonempty_str_fields(entry, prefix, ("strategy",), issues)
    strat = entry.get("strategy")
    if isinstance(strat, str) and strat.strip() and strat not in RNG_STRATEGIES:
        issues.append(
            ValidationIssue(f"{prefix}.strategy", "G01_ENUM", f"invalid rng strategy {strat!r}")
        )
    if isinstance(strat, str) and strat.strip() == "injected_stream":
        sites = entry.get("draw_sites")
        if not isinstance(sites, list) or not sites:
            issues.append(
                ValidationIssue(
                    f"{prefix}.draw_sites",
                    "G01_MISSING_FIELD",
                    "injected_stream requires a non-empty draw_sites list",
                )
            )
        sbs = entry.get("stream_bundle_sha256")
        if not isinstance(sbs, str) or not is_sha256_hex(sbs):
            issues.append(
                ValidationIssue(
                    f"{prefix}.stream_bundle_sha256",
                    "G01_MISSING_FIELD",
                    "injected_stream requires a 64-hex stream_bundle_sha256",
                )
            )

    if "stream_bundle_sha256" in entry and entry["stream_bundle_sha256"] is not None:
        sbs = entry["stream_bundle_sha256"]
        if not isinstance(sbs, str) or not is_sha256_hex(sbs):
            issues.append(
                ValidationIssue(
                    f"{prefix}.stream_bundle_sha256",
                    "G01_VALUE",
                    "stream_bundle_sha256 must be 64-hex sha256",
                )
            )

    if "draw_sites" in entry and entry["draw_sites"] is not None:
        sites = entry["draw_sites"]
        if not isinstance(sites, list):
            issues.append(
                ValidationIssue(
                    f"{prefix}.draw_sites", "G01_TYPE", "draw_sites must be a list of tables"
                )
            )
        else:
            seen_sites: set[str] = set()
            for idx, site in enumerate(sites):
                sp = f"{prefix}.draw_sites[{idx}]"
                if not isinstance(site, Mapping):
                    issues.append(ValidationIssue(sp, "G01_TYPE", "draw_site must be a table"))
                    continue
                _require_fields(site, sp, ("id", "distribution", "shape", "dtype"), issues)
                _require_nonempty_str_fields(site, sp, ("id", "distribution", "dtype"), issues)
                sid = site.get("id")
                if _is_nonempty_str(sid):
                    if sid in seen_sites:
                        issues.append(
                            ValidationIssue(
                                f"{sp}.id", "G01_DUPLICATE", f"duplicate draw_site id {sid!r}"
                            )
                        )
                    seen_sites.add(str(sid))
                shp = site.get("shape")
                if shp is not None and (
                    not isinstance(shp, list)
                    or any(
                        isinstance(dim, bool) or not isinstance(dim, int) or dim < 0 for dim in shp
                    )
                ):
                    issues.append(
                        ValidationIssue(
                            f"{sp}.shape",
                            "G01_VALUE",
                            "draw_site shape must be list of non-negative ints",
                        )
                    )

    if "scheme_mapping" in entry and entry["scheme_mapping"] is not None:
        mappings = entry["scheme_mapping"]
        if not isinstance(mappings, list):
            issues.append(
                ValidationIssue(
                    f"{prefix}.scheme_mapping",
                    "G01_TYPE",
                    "scheme_mapping must be a list of tables",
                )
            )
        else:
            for idx, mp in enumerate(mappings):
                mp_p = f"{prefix}.scheme_mapping[{idx}]"
                if not isinstance(mp, Mapping):
                    issues.append(
                        ValidationIssue(mp_p, "G01_TYPE", "scheme_mapping entry must be a table")
                    )
                    continue
                _require_nonempty_str_fields(
                    mp, mp_p, ("reference_site", "our_site", "transform"), issues
                )
                tf = mp.get("transform")
                if isinstance(tf, str) and tf.strip() and tf not in RNG_TRANSFORMS:
                    issues.append(
                        ValidationIssue(
                            f"{mp_p}.transform", "G01_ENUM", f"invalid rng transform {tf!r}"
                        )
                    )


def _validate_rng_block(
    rng: Any,
    uses_by_id: Mapping[str, Mapping[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(rng, Mapping):
        issues.append(ValidationIssue("rng", "G01_TYPE", "[rng] must be a table"))
        return
    if not rng:
        issues.append(
            ValidationIssue(
                "rng.strategy", "G01_MISSING_FIELD", "missing required field 'rng.strategy'"
            )
        )
        return
    if "strategy" in rng:
        _validate_rng_entry(rng, "rng", issues)
    uses_tbl = rng.get("uses")
    if uses_tbl is not None:
        if not isinstance(uses_tbl, Mapping) or not uses_tbl:
            issues.append(
                ValidationIssue(
                    "rng.uses", "G01_TYPE", "rng.uses must be a non-empty table keyed by use_id"
                )
            )
        else:
            for uid, entry in uses_tbl.items():
                if uses_by_id and uid not in uses_by_id:
                    issues.append(
                        ValidationIssue(
                            f"rng.uses.{uid}", "G01_UNKNOWN_USE", f"unknown use_id {uid!r}"
                        )
                    )
                _validate_rng_entry(entry, f"rng.uses.{uid}", issues)
    per_use_keys = [
        k
        for k in rng
        if k not in ("strategy", "draw_sites", "scheme_mapping", "stream_bundle_sha256", "uses")
    ]
    if "strategy" not in rng and uses_tbl is None and not per_use_keys:
        issues.append(
            ValidationIssue(
                "rng.strategy", "G01_MISSING_FIELD", "missing required field 'rng.strategy'"
            )
        )
        return
    for uid in per_use_keys:
        if uses_by_id and uid not in uses_by_id:
            issues.append(
                ValidationIssue(f"rng.{uid}", "G01_UNKNOWN_USE", f"unknown use_id {uid!r}")
            )
        _validate_rng_entry(rng[uid], f"rng.{uid}", issues)


def _validate_checks_block(checks: Any, issues: list[ValidationIssue]) -> None:
    if not isinstance(checks, list):
        issues.append(ValidationIssue("check", "G01_TYPE", "[[check]] must be an array of tables"))
        return
    seen_ids: set[str] = set()
    for idx, chk in enumerate(checks):
        prefix = f"check[{idx}]"
        if not isinstance(chk, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "check entry must be a table"))
            continue
        _require_fields(
            chk,
            prefix,
            ("id", "status", "kind", "impl", "targets", "positive_control", "negative_control"),
            issues,
        )
        _require_nonempty_str_fields(chk, prefix, ("id", "status", "kind", "impl"), issues)
        cid = chk.get("id")
        if _is_nonempty_str(cid):
            if cid in seen_ids:
                issues.append(
                    ValidationIssue(f"{prefix}.id", "G01_DUPLICATE", f"duplicate check id {cid!r}")
                )
            seen_ids.add(str(cid))
        st = chk.get("status")
        if st is not None and st not in CHECK_STATUSES:
            issues.append(
                ValidationIssue(f"{prefix}.status", "G01_ENUM", f"invalid check status {st!r}")
            )
        kd = chk.get("kind")
        if kd is not None and kd not in CHECK_KINDS:
            issues.append(
                ValidationIssue(f"{prefix}.kind", "G01_ENUM", f"invalid check kind {kd!r}")
            )
        targets = chk.get("targets")
        if targets is not None and (
            not isinstance(targets, list)
            or not targets
            or any(not _is_nonempty_str(t) for t in targets)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.targets", "G01_VALUE", "targets must be a non-empty list of strings"
                )
            )
        pos = chk.get("positive_control")
        if pos is not None:
            if not isinstance(pos, Mapping):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.positive_control", "G01_TYPE", "positive_control must be a table"
                    )
                )
            else:
                _require_nonempty_str_fields(
                    pos, f"{prefix}.positive_control", ("kind", "impl"), issues
                )
        neg = chk.get("negative_control")
        if neg is not None:
            if not isinstance(neg, Mapping):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.negative_control", "G01_TYPE", "negative_control must be a table"
                    )
                )
            else:
                _require_nonempty_str_fields(
                    neg, f"{prefix}.negative_control", ("kind", "impl", "expect"), issues
                )
        if "proposed_by" in chk and chk["proposed_by"] is not None:
            _require_nonempty_str_fields(chk, prefix, ("proposed_by",), issues)


def _validate_provenance_block(prov: Any, issues: list[ValidationIssue]) -> bool:
    if not isinstance(prov, Mapping):
        issues.append(ValidationIssue("provenance", "G01_TYPE", "[provenance] must be a table"))
        return False
    if not prov:
        issues.append(ValidationIssue("provenance", "G01_EMPTY", "[provenance] must not be empty"))
        return False

    for forbidden in ("verifier_sessions", "live_reference"):
        if forbidden in prov:
            issues.append(
                ValidationIssue(
                    f"provenance.{forbidden}",
                    "G01_FORBIDDEN_FIELD",
                    f"provenance.{forbidden} is verifier-only and must live in the separate sha256-referenced verifier-only TOML (D3)",
                )
            )

    modules = _iter_provenance_modules(prov)
    if "modules" in prov:
        mods_raw = prov["modules"]
        if isinstance(mods_raw, list) and not mods_raw:
            issues.append(
                ValidationIssue(
                    "provenance.modules", "G01_EMPTY", "provenance.modules must not be empty"
                )
            )
        elif not isinstance(mods_raw, (list, Mapping)):
            issues.append(
                ValidationIssue(
                    "provenance.modules", "G01_TYPE", "provenance.modules must be a list or table"
                )
            )

    for mod_path, entry in modules:
        if not isinstance(entry, Mapping):
            issues.append(ValidationIssue(mod_path, "G01_TYPE", f"{mod_path} must be a table"))
            continue
        if mod_path.startswith("provenance.modules["):
            _require_nonempty_str_fields(entry, mod_path, ("module",), issues)
        _require_nonempty_str_fields(entry, mod_path, ("upstream", "relationship"), issues)
        rel = entry.get("relationship")
        if isinstance(rel, str) and rel.strip() and rel not in PROVENANCE_RELATIONSHIPS:
            issues.append(
                ValidationIssue(
                    f"{mod_path}.relationship",
                    "G01_ENUM",
                    f"invalid provenance relationship {rel!r}; expected one of {sorted(PROVENANCE_RELATIONSHIPS)}",
                )
            )
        has_waiver = _is_nonempty_str(entry.get("waiver_reason"))
        if not has_waiver:
            _require_nonempty_str_fields(entry, mod_path, ("revision", "licence"), issues)
        else:
            for opt_k in ("revision", "licence"):
                if opt_k in entry and entry[opt_k] is not None:
                    _require_nonempty_str_fields(entry, mod_path, (opt_k,), issues)

    is_clean_room = _is_clean_room_provenance(prov)
    if is_clean_room:
        _require_fields(prov, "provenance", _CLEANROOM_FIELDS, issues)
        _require_nonempty_str_fields(
            prov,
            "provenance",
            ("spec_author", "deny_policy_sha256", "level_claimed", "verifier_only_toml_sha256"),
            issues,
        )
        specs = prov.get("spec_sha256")
        if specs is not None:
            if not isinstance(specs, list) or not specs:
                issues.append(
                    ValidationIssue(
                        "provenance.spec_sha256",
                        "G01_VALUE",
                        "spec_sha256 must be a non-empty list of 64-hex sha256 strings",
                    )
                )
            else:
                seen_specs: set[str] = set()
                for idx, ssha in enumerate(specs):
                    if not isinstance(ssha, str) or not is_sha256_hex(ssha):
                        issues.append(
                            ValidationIssue(
                                f"provenance.spec_sha256[{idx}]",
                                "G01_VALUE",
                                "spec_sha256 entries must be 64-char lowercase hex sha256",
                            )
                        )
                    elif ssha in seen_specs:
                        issues.append(
                            ValidationIssue(
                                f"provenance.spec_sha256[{idx}]",
                                "G01_DUPLICATE",
                                f"duplicate spec_sha256 entry {ssha!r}",
                            )
                        )
                    else:
                        seen_specs.add(ssha)

        for sha_key in ("deny_policy_sha256", "verifier_only_toml_sha256"):
            sval = prov.get(sha_key)
            if isinstance(sval, str) and sval.strip() and not is_sha256_hex(sval):
                issues.append(
                    ValidationIssue(
                        f"provenance.{sha_key}",
                        "G01_VALUE",
                        f"{sha_key} must be a 64-char lowercase hex sha256",
                    )
                )

        lvl = prov.get("level_claimed")
        if isinstance(lvl, str) and lvl.strip() and lvl not in CLEAN_ROOM_LEVELS:
            issues.append(
                ValidationIssue(
                    "provenance.level_claimed",
                    "G01_ENUM",
                    f"invalid level_claimed {lvl!r}; expected one of {sorted(CLEAN_ROOM_LEVELS)}",
                )
            )

        impl_sessions = prov.get("implementer_sessions")
        impl_set: set[str] = set()
        if impl_sessions is not None:
            if (
                not isinstance(impl_sessions, list)
                or not impl_sessions
                or any(not _is_nonempty_str(s) for s in impl_sessions)
            ):
                issues.append(
                    ValidationIssue(
                        "provenance.implementer_sessions",
                        "G01_VALUE",
                        "implementer_sessions must be a non-empty list of session strings",
                    )
                )
            else:
                for idx, sess in enumerate(impl_sessions):
                    if sess in impl_set:
                        issues.append(
                            ValidationIssue(
                                f"provenance.implementer_sessions[{idx}]",
                                "G01_DUPLICATE",
                                f"duplicate implementer session {sess!r}",
                            )
                        )
                    impl_set.add(sess)

        spec_author = prov.get("spec_author")
        if isinstance(spec_author, str) and spec_author.strip() and spec_author in impl_set:
            issues.append(
                ValidationIssue(
                    "provenance.spec_author",
                    "G01_CLEANROOM_ACTOR_CONFLICT",
                    f"spec_author {spec_author!r} must differ from every implementer_sessions entry (§5.1)",
                )
            )

        if "verifier_only_toml_path" in prov and prov["verifier_only_toml_path"] is not None:
            _require_nonempty_str_fields(prov, "provenance", ("verifier_only_toml_path",), issues)

    return is_clean_room


def _validate_shared_stages_block(stages: Any, issues: list[ValidationIssue]) -> None:
    if not isinstance(stages, list):
        issues.append(
            ValidationIssue(
                "shared_stage", "G01_TYPE", "[[shared_stage]] must be an array of tables"
            )
        )
        return
    seen_ids: set[str] = set()
    for idx, st in enumerate(stages):
        prefix = f"shared_stage[{idx}]"
        if not isinstance(st, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "shared_stage entry must be a table"))
            continue
        _require_fields(st, prefix, ("id", "name", "library", "version", "produces"), issues)
        _require_nonempty_str_fields(
            st, prefix, ("id", "name", "library", "version", "produces"), issues
        )
        sid = st.get("id")
        if _is_nonempty_str(sid):
            if sid in seen_ids:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.id", "G01_DUPLICATE", f"duplicate shared_stage id {sid!r}"
                    )
                )
            seen_ids.add(str(sid))


def validate_verifier_only_toml(
    data: Mapping[str, Any],
    *,
    raw_bytes: bytes | None = None,
    expected_sha256: str | None = None,
    implementer_sessions: Sequence[str] = (),
    spec_author: str | None = None,
    component_ids: Sequence[str] | frozenset[str] | set[str] | None = None,
) -> list[ValidationIssue]:
    """Validate a D3 separate verifier-only TOML document and optional SHA-256 binding (§5.1, D3)."""
    issues: list[ValidationIssue] = []
    if expected_sha256 is not None:
        if not is_sha256_hex(expected_sha256):
            issues.append(
                ValidationIssue(
                    "verifier_only.sha256",
                    "G01_VALUE",
                    f"expected_sha256 must be a 64-char lowercase hex sha256, got {expected_sha256!r}",
                )
            )
        elif raw_bytes is None:
            issues.append(
                ValidationIssue(
                    "verifier_only.sha256",
                    "G01_MISSING_FIELD",
                    "raw_bytes is required to verify expected_sha256",
                )
            )
        else:
            actual = hashlib.sha256(raw_bytes).hexdigest()
            if actual != expected_sha256:
                issues.append(
                    ValidationIssue(
                        "verifier_only.sha256",
                        "G01_SHA256_MISMATCH",
                        f"verifier-only TOML sha256 {actual} does not match expected {expected_sha256}",
                    )
                )

    if not isinstance(data, Mapping):
        issues.append(
            ValidationIssue("verifier_only", "G01_TYPE", "verifier-only TOML must be a table")
        )
        return issues

    _require_fields(data, "verifier_only", ("verifier_sessions",), issues)
    vsess = data.get("verifier_sessions")
    impl_set = {s for s in implementer_sessions if isinstance(s, str) and s.strip()}
    if vsess is not None:
        if not isinstance(vsess, list) or not vsess or any(not _is_nonempty_str(s) for s in vsess):
            issues.append(
                ValidationIssue(
                    "verifier_only.verifier_sessions",
                    "G01_VALUE",
                    "verifier_sessions must be a non-empty list of session strings",
                )
            )
        else:
            seen_v: set[str] = set()
            for idx, sess in enumerate(vsess):
                if sess in seen_v:
                    issues.append(
                        ValidationIssue(
                            f"verifier_only.verifier_sessions[{idx}]",
                            "G01_DUPLICATE",
                            f"duplicate verifier session {sess!r}",
                        )
                    )
                seen_v.add(sess)
                if sess in impl_set:
                    issues.append(
                        ValidationIssue(
                            f"verifier_only.verifier_sessions[{idx}]",
                            "G01_CLEANROOM_ACTOR_CONFLICT",
                            f"verifier session {sess!r} must not also appear in implementer_sessions (§5.1)",
                        )
                    )
                if spec_author and sess == spec_author:
                    issues.append(
                        ValidationIssue(
                            f"verifier_only.verifier_sessions[{idx}]",
                            "G01_CLEANROOM_ACTOR_CONFLICT",
                            f"verifier session {sess!r} must differ from spec_author",
                        )
                    )

    if "live_reference" in data and data["live_reference"] is not None:
        lr = data["live_reference"]
        if not isinstance(lr, Mapping) or not lr:
            issues.append(
                ValidationIssue(
                    "verifier_only.live_reference",
                    "G01_TYPE",
                    "live_reference must be a non-empty table",
                )
            )

    comp_set = set(component_ids) if component_ids is not None else None
    if "reference_seam" in data and data["reference_seam"] is not None:
        rseam = data["reference_seam"]
        if not isinstance(rseam, Mapping) or not rseam:
            issues.append(
                ValidationIssue(
                    "verifier_only.reference_seam",
                    "G01_TYPE",
                    "reference_seam must be a non-empty table",
                )
            )
        elif "adapter" in rseam or "locator" in rseam:
            _validate_seam_table(rseam, "verifier_only.reference_seam", issues)
        else:
            for cid, seam_tbl in rseam.items():
                if comp_set is not None and cid not in comp_set:
                    issues.append(
                        ValidationIssue(
                            f"verifier_only.reference_seam.{cid}",
                            "G01_UNKNOWN_COMPONENT",
                            f"reference_seam component {cid!r} is not declared in [[component]]",
                        )
                    )
                _validate_seam_table(seam_tbl, f"verifier_only.reference_seam.{cid}", issues)

    if "component" in data and data["component"] is not None:
        vcomps = data["component"]
        if not isinstance(vcomps, list):
            issues.append(
                ValidationIssue(
                    "verifier_only.component",
                    "G01_TYPE",
                    "verifier_only.component must be a list of tables",
                )
            )
        else:
            for idx, vc in enumerate(vcomps):
                vp = f"verifier_only.component[{idx}]"
                if not isinstance(vc, Mapping):
                    issues.append(
                        ValidationIssue(
                            vp, "G01_TYPE", "verifier_only.component entry must be a table"
                        )
                    )
                    continue
                _require_nonempty_str_fields(vc, vp, ("id",), issues)
                cid = vc.get("id")
                if comp_set is not None and isinstance(cid, str) and cid not in comp_set:
                    issues.append(
                        ValidationIssue(
                            f"{vp}.id", "G01_UNKNOWN_COMPONENT", f"unknown component {cid!r}"
                        )
                    )
                if "reference_seam" not in vc or vc["reference_seam"] is None:
                    issues.append(
                        ValidationIssue(
                            f"{vp}.reference_seam",
                            "G01_MISSING_FIELD",
                            f"missing '{vp}.reference_seam'",
                        )
                    )
                else:
                    _validate_seam_table(vc["reference_seam"], f"{vp}.reference_seam", issues)

    return issues


def load_verifier_only_toml(
    path: Path | str,
    *,
    expected_sha256: str,
    implementer_sessions: Sequence[str] = (),
    spec_author: str | None = None,
    component_ids: Sequence[str] | frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Load and validate a D3 verifier-only TOML file against *expected_sha256*."""
    fpath = Path(path)
    if not fpath.is_file():
        raise ParityValidationError(
            [
                ValidationIssue(
                    "verifier_only", "G01_MISSING_FILE", f"verifier-only TOML not found: {fpath}"
                )
            ]
        )
    raw_bytes = fpath.read_bytes()
    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityValidationError(
            [
                ValidationIssue(
                    "verifier_only",
                    "G01_TOML_PARSE",
                    f"malformed verifier-only TOML {fpath}: {exc}",
                )
            ]
        ) from exc
    issues = validate_verifier_only_toml(
        parsed,
        raw_bytes=raw_bytes,
        expected_sha256=expected_sha256,
        implementer_sessions=implementer_sessions,
        spec_author=spec_author,
        component_ids=component_ids,
    )
    if issues:
        raise ParityValidationError(issues)
    return parsed


def extract_declaration_parity_store(data: Mapping[str, Any]) -> str | None:
    """Return the declared ``parity_store`` path string from top-level or ``[parity]``, or ``None``."""
    top_present = "parity_store" in data and data.get("parity_store") is not None
    parity_tbl = data.get("parity")
    sec_present = (
        isinstance(parity_tbl, Mapping)
        and "parity_store" in parity_tbl
        and parity_tbl.get("parity_store") is not None
    )
    top_val: str | None = None
    sec_val: str | None = None
    if top_present:
        raw_top = data.get("parity_store")
        if not isinstance(raw_top, str) or not raw_top.strip() or raw_top.strip().lower() == "none":
            raise ValueError(
                f"declaration parity_store must be a non-empty path string, got {raw_top!r}"
            )
        top_val = raw_top.strip()
    if sec_present and isinstance(parity_tbl, Mapping):
        raw_sec = parity_tbl.get("parity_store")
        if not isinstance(raw_sec, str) or not raw_sec.strip() or raw_sec.strip().lower() == "none":
            raise ValueError(
                f"declaration [parity].parity_store must be a non-empty path string, got {raw_sec!r}"
            )
        sec_val = raw_sec.strip()
    if top_val is not None and sec_val is not None and top_val != sec_val:
        raise ValueError(
            f"declaration top-level parity_store {top_val!r} disagrees with [parity].parity_store {sec_val!r}"
        )
    return top_val if top_val is not None else sec_val


def _validate_reference_settings(
    ref_settings: Any,
    issues: list[ValidationIssue],
) -> set[str]:
    """Validate optional top-level ``[reference_settings.<id>]`` rows (#7096 P1)."""
    setting_ids: set[str] = set()
    if not isinstance(ref_settings, Mapping):
        issues.append(
            ValidationIssue(
                "reference_settings",
                "G01_TYPE",
                "[reference_settings] must be a table keyed by setting_id",
            )
        )
        return setting_ids
    for sid, row in ref_settings.items():
        if not isinstance(sid, str) or not sid.strip():
            issues.append(
                ValidationIssue(
                    "reference_settings",
                    "G01_VALUE",
                    "reference_settings key must be a non-empty string",
                )
            )
            continue
        sid_s = sid.strip()
        prefix = f"reference_settings.{sid_s}"
        if not isinstance(row, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", f"[{prefix}] must be a table"))
            continue
        setting_ids.add(sid_s)
        if "formula" in row and row["formula"] is not None and not isinstance(row["formula"], str):
            issues.append(
                ValidationIssue(f"{prefix}.formula", "G01_TYPE", "formula must be a string")
            )
        if (
            "parameters" in row
            and row["parameters"] is not None
            and not isinstance(row["parameters"], Mapping)
        ):
            issues.append(
                ValidationIssue(f"{prefix}.parameters", "G01_TYPE", "parameters must be a table")
            )
        if "setting_sha256" in row and row["setting_sha256"] is not None:
            ssha = row["setting_sha256"]
            if not isinstance(ssha, str) or not is_sha256_hex(ssha.strip()):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.setting_sha256",
                        "G01_VALUE",
                        f"setting_sha256 must be 64-hex sha256, got {ssha!r}",
                    )
                )
    return setting_ids


def _validate_component_precision_bindings(
    *,
    components: Any,
    uses_by_id: Mapping[str, Mapping[str, Any]],
    cell_plan: Any,
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(components, list):
        return
    plan_list = cell_plan if isinstance(cell_plan, list) else []
    for comp_idx, comp in enumerate(components):
        if not isinstance(comp, Mapping):
            continue
        comp_id = comp.get("id")
        comp_id_s = str(comp_id) if _is_nonempty_str(comp_id) else ""
        pq = comp.get("precision_qualification")
        if isinstance(pq, Mapping):
            b_uid = pq.get("baseline_use_id")
            if _is_nonempty_str(b_uid):
                b_uid_s = str(b_uid)
                if b_uid_s not in uses_by_id:
                    issues.append(
                        ValidationIssue(
                            f"component[{comp_idx}].precision_qualification.baseline_use_id",
                            "G01_UNKNOWN_USE",
                            f"unknown baseline_use_id {b_uid_s!r}",
                        )
                    )
                if comp_id_s and plan_list:
                    bound_cells = [
                        c
                        for c in plan_list
                        if isinstance(c, Mapping) and str(c.get("component_id", "")) == comp_id_s
                    ]
                    if bound_cells and all(
                        str(c.get("use_id", "")) == b_uid_s for c in bound_cells
                    ):
                        issues.append(
                            ValidationIssue(
                                f"component[{comp_idx}].precision_qualification.baseline_use_id",
                                "G01_VALUE",
                                f"precision_qualification.baseline_use_id {b_uid_s!r} must differ from the evaluated cell's use_id",
                            )
                        )

        pp = comp.get("precision_partition")
        preserve = (
            pp.get("preserve_dtypes")
            if isinstance(pp, Mapping) and isinstance(pp.get("preserve_dtypes"), Mapping)
            else None
        )
        if not preserve or not comp_id_s or not plan_list:
            continue
        for cell_idx, cell in enumerate(plan_list):
            if not isinstance(cell, Mapping) or str(cell.get("component_id", "")) != comp_id_s:
                continue
            c_uid = str(cell.get("use_id", ""))
            candidate_uses: list[tuple[str, Mapping[str, Any]]] = []
            if c_uid in uses_by_id:
                candidate_uses.append((f"cell_plan[{cell_idx}]", uses_by_id[c_uid]))
            incompat = cell.get("incompatibility")
            if isinstance(incompat, Mapping) and isinstance(incompat.get("fallback_use"), Mapping):
                candidate_uses.append(
                    (
                        f"cell_plan[{cell_idx}].incompatibility.fallback_use",
                        incompat["fallback_use"],
                    )
                )
            for u_label, u_map in candidate_uses:
                td = u_map.get("tensor_dtypes")
                if not isinstance(td, Mapping):
                    continue
                for pk, pv in preserve.items():
                    if pk not in td:
                        continue
                    p_norm = _norm_dtype_or_none(pv)
                    u_norm = _norm_dtype_or_none(td[pk])
                    if p_norm is None or u_norm is None or u_norm == p_norm:
                        continue
                    if (
                        p_norm in FLOATING_WIDTH_RANK
                        and u_norm in FLOATING_WIDTH_RANK
                        and FLOATING_WIDTH_RANK[u_norm] > FLOATING_WIDTH_RANK[p_norm]
                    ):
                        continue
                    issues.append(
                        ValidationIssue(
                            u_label,
                            "G01_CONFLICTING_FIELDS",
                            f"tensor_dtypes[{pk!r}]={u_norm!r} conflicts with component {comp_id_s!r} preserve_dtypes[{pk!r}]={p_norm!r}",
                        )
                    )


def validate_declaration(
    data: Mapping[str, Any], *, allow_draft: bool = False
) -> list[ValidationIssue]:
    """Validate a parsed parity declaration TOML dict for WP03a + WP03b (G01 + G02 + §3.15.4)."""
    issues: list[ValidationIssue] = []

    # Required top-level sections (D blocks)
    if "results_seen" in data:
        issues.append(
            ValidationIssue(
                "results_seen",
                "G01_FORBIDDEN_FIELD",
                "results_seen is derived, never declared (§3.17.1)",
            )
        )
    for req_section in (
        "parity",
        "implementation",
        "reference",
        "registry",
        "use",
        "cell_plan",
        "environment",
    ):
        if req_section not in data:
            issues.append(
                ValidationIssue(
                    req_section, "G01_MISSING_SECTION", f"missing required section [{req_section}]"
                )
            )

    # [parity]
    parity = data.get("parity")
    mode: str | None = None
    if isinstance(parity, Mapping):
        _require_fields(
            parity,
            "parity",
            (
                "schema_version",
                "record_id",
                "prong",
                "layer_under_test",
                "instrumentation",
                "mode",
                "strictness",
                "prior_runs",
                "badge_min_tier",
            ),
            issues,
        )
        _require_nonempty_str_fields(
            parity,
            "parity",
            (
                "schema_version",
                "record_id",
                "prong",
                "layer_under_test",
                "instrumentation",
                "mode",
                "strictness",
                "badge_min_tier",
            ),
            issues,
        )
        sv = parity.get("schema_version")
        if sv is not None:
            if not isinstance(sv, str) or not _SEMVER_RE.match(sv):
                issues.append(
                    ValidationIssue(
                        "parity.schema_version",
                        "G01_SCHEMA_VERSION",
                        f"schema_version must match MAJOR.MINOR.PATCH, got {sv!r}",
                    )
                )
            else:
                sv_res = check_schema_version(sv)
                if sv_res.status == "unknown_newer_major":
                    issues.append(
                        ValidationIssue(
                            "parity.schema_version",
                            "G01_UNSUPPORTED_SCHEMA_MAJOR",
                            sv_res.warning or f"unsupported newer major schema_version {sv!r}",
                        )
                    )
                elif sv_res.status == "newer_minor_warning":
                    warnings.warn(
                        sv_res.warning or f"newer minor schema_version {sv!r}",
                        UserWarning,
                        stacklevel=2,
                    )
                elif sv_res.status == "older_major_upgrade_needed":
                    warnings.warn(
                        f"[{sv_res.label}] {sv_res.warning or f'older major schema_version {sv!r}'}",
                        UserWarning,
                        stacklevel=2,
                    )
        rid = parity.get("record_id")
        if rid is not None and (not isinstance(rid, str) or not _RECORD_ID_RE.match(rid)):
            issues.append(
                ValidationIssue(
                    "parity.record_id",
                    "G01_RECORD_ID",
                    f"invalid record_id {rid!r}",
                )
            )
        if parity.get("prong") is not None and parity.get("prong") not in PRONGS:
            issues.append(
                ValidationIssue(
                    "parity.prong", "G01_ENUM", f"invalid prong {parity.get('prong')!r}"
                )
            )
        if (
            parity.get("layer_under_test") is not None
            and parity.get("layer_under_test") not in LAYERS_UNDER_TEST
        ):
            issues.append(
                ValidationIssue(
                    "parity.layer_under_test",
                    "G01_ENUM",
                    f"invalid layer_under_test {parity.get('layer_under_test')!r}",
                )
            )
        if (
            parity.get("instrumentation") is not None
            and parity.get("instrumentation") not in INSTRUMENTATIONS
        ):
            issues.append(
                ValidationIssue(
                    "parity.instrumentation",
                    "G01_ENUM",
                    f"invalid instrumentation {parity.get('instrumentation')!r}",
                )
            )
        mode = parity.get("mode") if isinstance(parity.get("mode"), str) else None
        if parity.get("mode") is not None and mode not in MODES:
            issues.append(
                ValidationIssue("parity.mode", "G01_ENUM", f"invalid mode {parity.get('mode')!r}")
            )
        if (
            parity.get("strictness") is not None
            and parity.get("strictness") not in STRICTNESS_VALUES
        ):
            issues.append(
                ValidationIssue(
                    "parity.strictness",
                    "G01_ENUM",
                    f"invalid strictness {parity.get('strictness')!r}",
                )
            )
        elif parity.get("strictness") == "inconclusive_allowed":
            warnings.warn(
                'parity.strictness = "inconclusive_allowed" has no effect: an inconclusive cell '
                "always keeps its clause from PASSES",
                UserWarning,
                stacklevel=2,
            )
        if (
            parity.get("badge_min_tier") is not None
            and parity.get("badge_min_tier") not in DATA_TIERS
        ):
            issues.append(
                ValidationIssue(
                    "parity.badge_min_tier",
                    "G01_ENUM",
                    f"invalid badge_min_tier {parity.get('badge_min_tier')!r}",
                )
            )
        if "prior_runs" in parity:
            pr_list = parity["prior_runs"]
            if not isinstance(pr_list, list) or any(not isinstance(item, str) for item in pr_list):
                issues.append(
                    ValidationIssue(
                        "parity.prior_runs", "G01_TYPE", "prior_runs must be a list of strings"
                    )
                )
        if "control" in parity and not isinstance(parity["control"], bool):
            issues.append(
                ValidationIssue("parity.control", "G01_TYPE", "control must be a boolean")
            )
        if "results_seen" in parity:
            issues.append(
                ValidationIssue(
                    "parity.results_seen",
                    "G01_FORBIDDEN_FIELD",
                    "results_seen is derived, never declared (§3.17.1)",
                )
            )
        sup = parity.get("supersedes")
        if sup not in (None, ""):
            if not isinstance(sup, str) or not _SUPERSEDES_RE.match(sup):
                issues.append(
                    ValidationIssue(
                        "parity.supersedes",
                        "G01_SUPERSEDES",
                        f"supersedes must match '<record_id>@<12-hex>', got {sup!r}",
                    )
                )
            if not isinstance(data.get("amendment"), Mapping):
                issues.append(
                    ValidationIssue(
                        "amendment",
                        "G01_MISSING_SECTION",
                        "[amendment] is required when parity.supersedes is set (§3.2)",
                    )
                )
        if "parity_store" in parity:
            raw_ps = parity.get("parity_store")
            if (
                not isinstance(raw_ps, str)
                or not raw_ps.strip()
                or raw_ps.strip().lower() == "none"
            ):
                issues.append(
                    ValidationIssue(
                        "parity.parity_store",
                        "G01_TYPE",
                        "parity_store must be a non-empty path string",
                    )
                )
    elif parity is not None:
        issues.append(ValidationIssue("parity", "G01_TYPE", "[parity] must be a table"))

    if "parity_store" in data:
        raw_top_ps = data.get("parity_store")
        if (
            not isinstance(raw_top_ps, str)
            or not raw_top_ps.strip()
            or raw_top_ps.strip().lower() == "none"
        ):
            issues.append(
                ValidationIssue(
                    "parity_store",
                    "G01_TYPE",
                    "parity_store must be a non-empty path string",
                )
            )
        elif (
            isinstance(parity, Mapping)
            and isinstance(parity.get("parity_store"), str)
            and parity["parity_store"].strip()
            and raw_top_ps.strip() != parity["parity_store"].strip()
        ):
            issues.append(
                ValidationIssue(
                    "parity_store",
                    "G01_CONFLICT",
                    "top-level parity_store disagrees with parity.parity_store",
                )
            )

    # [implementation]
    impl = data.get("implementation")
    if isinstance(impl, Mapping):
        _require_nonempty_str_fields(impl, "implementation", ("name", "repo", "licence"), issues)
        if "revision" in impl:
            issues.append(
                ValidationIssue(
                    "implementation.revision",
                    "G01_FORBIDDEN_FIELD",
                    "[implementation] must not declare 'revision' (recorded per run under G06)",
                )
            )
        loads_trained = False
        if "loads_trained_parameters" in impl and impl["loads_trained_parameters"] is not None:
            ltp = impl["loads_trained_parameters"]
            if not isinstance(ltp, bool):
                issues.append(
                    ValidationIssue(
                        "implementation.loads_trained_parameters",
                        "G01_TYPE",
                        "loads_trained_parameters must be a boolean",
                    )
                )
            else:
                loads_trained = ltp
        weights = impl.get("weights")
        if loads_trained and ("weights" not in impl or weights is None):
            issues.append(
                ValidationIssue(
                    "implementation.weights",
                    "G01_MISSING_SECTION",
                    "[implementation.weights] is required when implementation.loads_trained_parameters is true",
                )
            )
        elif "weights" in impl and weights is not None:
            _validate_implementation_weights(weights, "implementation.weights", issues)
        if "paths" in impl:
            _validate_implementation_paths(impl["paths"], issues)
    elif impl is not None:
        issues.append(
            ValidationIssue("implementation", "G01_TYPE", "[implementation] must be a table")
        )

    # [[reference]] and [reference_set] (§3.14.1)
    refs = data.get("reference")
    refs_by_id: dict[str, Mapping[str, Any]] = {}
    has_comparator = False
    if isinstance(refs, list):
        if not refs:
            issues.append(
                ValidationIssue(
                    "reference", "G01_EMPTY", "at least one [[reference]] entry is required"
                )
            )
        else:
            for idx, ref in enumerate(refs):
                prefix = f"reference[{idx}]"
                if not isinstance(ref, Mapping):
                    issues.append(ValidationIssue(prefix, "G01_TYPE", f"{prefix} must be a table"))
                    continue
                if "authoritative" in ref:
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.authoritative",
                            "G01_FORBIDDEN_FIELD",
                            "'authoritative' on [[reference]] is forbidden; use scalar [reference_set].authoritative = '<source_id>' (§3.14.1)",
                        )
                    )
                _require_fields(ref, prefix, ("id", "role", "kind", "identity", "licence"), issues)
                _require_nonempty_str_fields(ref, prefix, ("id", "role", "kind", "licence"), issues)
                rid = ref.get("id")
                if _is_nonempty_str(rid):
                    if rid in refs_by_id:
                        issues.append(
                            ValidationIssue(
                                f"{prefix}.id", "G01_DUPLICATE", f"duplicate reference id {rid!r}"
                            )
                        )
                    else:
                        refs_by_id[str(rid)] = ref
                role = ref.get("role")
                if role is not None and role not in REFERENCE_ROLES:
                    issues.append(
                        ValidationIssue(f"{prefix}.role", "G01_ENUM", f"invalid role {role!r}")
                    )
                rkind = ref.get("kind")
                if role == "specification":
                    if rkind is not None:
                        if rkind not in SPECIFICATION_KINDS:
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.kind",
                                    "G01_ENUM",
                                    f"invalid specification kind {rkind!r}; expected one of {sorted(SPECIFICATION_KINDS)}",
                                )
                            )
                        elif "identity" in ref:
                            _validate_specification_identity(ref["identity"], prefix, issues)
                else:
                    if role == "comparator":
                        has_comparator = True
                    if rkind is not None:
                        if rkind not in REFERENCE_KINDS:
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.kind",
                                    "G01_ENUM",
                                    f"invalid reference kind {rkind!r}",
                                )
                            )
                        elif "identity" in ref:
                            _validate_reference_identity(rkind, ref["identity"], prefix, issues)
                if _is_nonempty_str(ref.get("use_restriction")) and not _is_nonempty_str(
                    ref.get("permitted_use_basis")
                ):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.permitted_use_basis",
                            "G01_MISSING_FIELD",
                            "permitted_use_basis is required when use_restriction is non-empty",
                        )
                    )
                if "in_house" in ref and ref["in_house"] is not None:
                    ih = ref["in_house"]
                    if not isinstance(ih, bool):
                        issues.append(
                            ValidationIssue(
                                f"{prefix}.in_house", "G01_TYPE", "in_house must be a boolean"
                            )
                        )
                    elif ih:
                        if role == "specification":
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.in_house",
                                    "G02_IN_HOUSE_FORBIDDEN",
                                    "in_house=true is forbidden for specification references",
                                )
                            )
                        elif rkind in {
                            "published_values",
                            "experimental_data",
                            "own_prior_version",
                            "chained_record",
                        }:
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.in_house",
                                    "G02_IN_HOUSE_FORBIDDEN",
                                    f"in_house=true is forbidden for reference kind {rkind!r}",
                                )
                            )
                        elif (
                            rkind == "upstream_live"
                            and isinstance(ref.get("identity"), Mapping)
                            and _is_upstream_release_form(ref["identity"])
                        ):
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.in_house",
                                    "G02_IN_HOUSE_FORBIDDEN",
                                    "in_house=true is forbidden for release-form upstream_live references",
                                )
                            )
            if refs and not has_comparator:
                issues.append(
                    ValidationIssue(
                        "reference",
                        "G01_MISSING_COMPARATOR",
                        "at least one [[reference]] with role='comparator' is required",
                    )
                )
    elif refs is not None:
        issues.append(
            ValidationIssue("reference", "G01_TYPE", "[[reference]] must be an array of tables")
        )

    # [reference_set] (§3.14.1)
    ref_set = data.get("reference_set")
    if isinstance(refs, list) and len(refs) > 1 and "reference_set" not in data:
        issues.append(
            ValidationIssue(
                "reference_set",
                "G01_MISSING_SECTION",
                "[reference_set] with authoritative and authority_judgement is required when len(reference) > 1 (§3.14.1)",
            )
        )
    if "reference_set" in data:
        if not isinstance(ref_set, Mapping):
            issues.append(
                ValidationIssue("reference_set", "G01_TYPE", "[reference_set] must be a table")
            )
        else:
            _require_fields(
                ref_set, "reference_set", ("authoritative", "authority_judgement"), issues
            )
            auth_val = ref_set.get("authoritative")
            if auth_val is not None and not isinstance(auth_val, str):
                issues.append(
                    ValidationIssue(
                        "reference_set.authoritative",
                        "G01_TYPE",
                        "reference_set.authoritative must be a scalar source id string (§3.14.1)",
                    )
                )
            elif isinstance(auth_val, str) and auth_val.strip():
                if auth_val not in refs_by_id:
                    issues.append(
                        ValidationIssue(
                            "reference_set.authoritative",
                            "G01_UNKNOWN_REFERENCE",
                            f"authoritative source {auth_val!r} does not match any [[reference]] id",
                        )
                    )
                elif refs_by_id[auth_val].get("role") != "comparator":
                    issues.append(
                        ValidationIssue(
                            "reference_set.authoritative",
                            "G01_INVALID_AUTHORITATIVE_ROLE",
                            f"authoritative source {auth_val!r} must have role='comparator', got {refs_by_id[auth_val].get('role')!r}",
                        )
                    )
            _require_nonempty_str_fields(ref_set, "reference_set", ("authority_judgement",), issues)

    auth_ref_kind: str | None = None
    try:
        auth_ref = resolve_authoritative_reference(data)
        if auth_ref.get("role") == "comparator" and isinstance(auth_ref.get("kind"), str):
            auth_ref_kind = auth_ref["kind"]
    except ValueError:
        auth_ref_kind = None

    # [registry]
    reg = data.get("registry")
    if isinstance(reg, Mapping):
        _require_fields(reg, "registry", ("registry_id", "drift_status_max_age_days"), issues)
        _require_nonempty_str_fields(reg, "registry", ("registry_id",), issues)
        reg_id = reg.get("registry_id")
        if isinstance(reg_id, str) and reg_id.strip() and not _SHA256_HEX_RE.match(reg_id.strip()):
            issues.append(
                ValidationIssue(
                    "registry.registry_id",
                    "G01_VALUE",
                    f"registry_id must be 64-hex sha256, got {reg_id!r}",
                )
            )
        age = reg.get("drift_status_max_age_days")
        if age is not None and (isinstance(age, bool) or not isinstance(age, int) or age < 0):
            issues.append(
                ValidationIssue(
                    "registry.drift_status_max_age_days", "G01_TYPE", "must be non-negative int"
                )
            )
    elif reg is not None:
        issues.append(ValidationIssue("registry", "G01_TYPE", "[registry] must be a table"))

    # [provenance] (§5.1, D3)
    is_clean_room = False
    if "provenance" in data:
        is_clean_room = _validate_provenance_block(data["provenance"], issues)

    # [[component]] (§3.5)
    declared_component_ids: set[str] = set()
    if "component" in data:
        declared_component_ids = _validate_component_tree(
            data["component"],
            issues,
            is_clean_room=is_clean_room,
        )

    # [reference_settings.*] (#7096 P1)
    if "reference_settings" in data and data["reference_settings"] is not None:
        _validate_reference_settings(data["reference_settings"], issues)

    # [[shared_stage]] (§3.14.5)
    if "shared_stage" in data:
        _validate_shared_stages_block(data["shared_stage"], issues)

    # [[use]]
    parity_mode = (
        str((data.get("parity") or {}).get("mode", "confirmatory")).strip()
        if isinstance(data.get("parity"), Mapping)
        else "confirmatory"
    )
    uses_by_id: dict[str, Mapping[str, Any]] = {}
    uses = data.get("use")
    any_within_tol = False
    if isinstance(uses, list):
        if not uses:
            issues.append(ValidationIssue("use", "G01_EMPTY", "at least one [[use]] is required"))
        for idx, use in enumerate(uses):
            _validate_use_entry(use, f"use[{idx}]", issues, parity_mode=parity_mode)
            if isinstance(use, Mapping):
                uid = use.get("id")
                if _is_nonempty_str(uid):
                    if uid in uses_by_id:
                        issues.append(
                            ValidationIssue(
                                f"use[{idx}].id", "G01_DUPLICATE", f"duplicate use id {uid!r}"
                            )
                        )
                    uses_by_id[str(uid)] = use
                if use.get("parity_kind") == "within_tolerance":
                    any_within_tol = True
    elif uses is not None:
        issues.append(ValidationIssue("use", "G01_TYPE", "[[use]] must be an array of tables"))

    if "rng" in data:
        _validate_rng_block(data["rng"], uses_by_id, issues)

    if "check" in data:
        _validate_checks_block(data["check"], issues)

    # [[tolerance]]
    tolerances = data.get("tolerance", [])
    if tolerances is not None and not isinstance(tolerances, list):
        issues.append(
            ValidationIssue("tolerance", "G01_TYPE", "[[tolerance]] must be an array of tables")
        )
        tolerances = []
    for idx, tol in enumerate(tolerances):
        prefix = f"tolerance[{idx}]"
        if not isinstance(tol, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "tolerance entry must be a table"))
            continue
        _require_fields(tol, prefix, ("id", "dtype", "applies_to", "atol", "rtol", "basis"), issues)
        _require_nonempty_str_fields(tol, prefix, ("id", "dtype", "basis"), issues)
        applies = tol.get("applies_to")
        if applies is not None and (
            not isinstance(applies, list)
            or not applies
            or any(not _is_nonempty_str(item) for item in applies)
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.applies_to",
                    "G01_VALUE",
                    "applies_to must be a non-empty list of strings",
                )
            )
        for num_f in ("atol", "rtol"):
            val = tol.get(num_f)
            if val is not None and (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
                or val < 0
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.{num_f}", "G01_VALUE", f"{num_f} must be finite and >= 0"
                    )
                )
        basis = tol.get("basis")
        if basis is not None and basis not in TOLERANCE_BASES:
            issues.append(
                ValidationIssue(f"{prefix}.basis", "G01_ENUM", f"invalid tolerance basis {basis!r}")
            )
        if basis == "decomposition_floor":
            _require_fields(tol, prefix, ("floor_multiple", "basis_evidence"), issues)
            fm = tol.get("floor_multiple")
            if fm is not None and (
                isinstance(fm, bool)
                or not isinstance(fm, (int, float))
                or not math.isfinite(float(fm))
                or fm <= 0
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.floor_multiple", "G01_VALUE", "must be finite and > 0"
                    )
                )
            be = tol.get("basis_evidence")
            if isinstance(be, Mapping):
                _require_fields(
                    be,
                    f"{prefix}.basis_evidence",
                    ("run_id", "data_tier", "shapes", "dtypes"),
                    issues,
                )
                _require_nonempty_str_fields(
                    be, f"{prefix}.basis_evidence", ("run_id", "data_tier"), issues
                )
                if be.get("data_tier") is not None and be.get("data_tier") not in DATA_TIERS:
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.basis_evidence.data_tier",
                            "G01_ENUM",
                            f"invalid data_tier {be.get('data_tier')!r}",
                        )
                    )
        if basis == "owner_stated" and not _is_nonempty_str(tol.get("judgement_id")):
            issues.append(
                ValidationIssue(
                    f"{prefix}.judgement_id",
                    "G01_MISSING_FIELD",
                    "owner_stated tolerance requires non-empty judgement_id",
                )
            )

    # [[cell_plan]]
    cell_plan = data.get("cell_plan")
    badge_min_tier = parity.get("badge_min_tier") if isinstance(parity, Mapping) else None
    badge_min_rank = DATA_TIER_RANK.get(badge_min_tier, 0) if isinstance(badge_min_tier, str) else 0
    required_cell_count = 0
    has_confirmatory_prod = False

    if isinstance(cell_plan, list):
        if not cell_plan:
            issues.append(
                ValidationIssue(
                    "cell_plan",
                    "G01_ZERO_REQUIRED_CELLS",
                    "cell_plan must declare at least one required cell",
                )
            )
        seen_cell_ids: set[str] = set()
        for idx, cell in enumerate(cell_plan):
            prefix = f"cell_plan[{idx}]"
            if not isinstance(cell, Mapping):
                issues.append(
                    ValidationIssue(prefix, "G01_TYPE", "cell_plan entry must be a table")
                )
                continue
            _require_fields(
                cell,
                prefix,
                (
                    "use_id",
                    "component_id",
                    "knob_setting",
                    "axis_value",
                    "data_tier",
                    "pairing",
                    "pooling_rule",
                ),
                issues,
            )
            _require_nonempty_str_fields(
                cell,
                prefix,
                ("use_id", "component_id", "data_tier", "pairing", "pooling_rule"),
                issues,
            )
            uid = cell.get("use_id")
            use_obj = uses_by_id.get(uid) if isinstance(uid, str) else None
            if uid is not None and use_obj is None:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.use_id", "G01_UNKNOWN_USE", f"unknown use_id {uid!r}"
                    )
                )

            dt = cell.get("data_tier")
            if dt is not None and dt not in DATA_TIERS:
                issues.append(
                    ValidationIssue(f"{prefix}.data_tier", "G01_ENUM", f"invalid data_tier {dt!r}")
                )
            pairing = cell.get("pairing")
            if pairing is not None and pairing not in PAIRINGS:
                issues.append(
                    ValidationIssue(f"{prefix}.pairing", "G01_ENUM", f"invalid pairing {pairing!r}")
                )
            pr = cell.get("pooling_rule")
            if pr is not None and pr not in POOLING_RULES:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.pooling_rule", "G01_ENUM", f"invalid pooling_rule {pr!r}"
                    )
                )
            ic = cell.get("input_class")
            if ic is not None and (not isinstance(ic, str) or ic not in INPUT_CLASSES):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.input_class", "G01_ENUM", f"invalid input_class {ic!r}"
                    )
                )
            if "input_assertion" in cell and cell["input_assertion"] is not None:
                _validate_input_assertion(
                    cell["input_assertion"], f"{prefix}.input_assertion", issues
                )

            if "dump_keys" in cell:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.dump_keys",
                        "G01_FORBIDDEN_FIELD",
                        "dump_keys is forbidden; use reference_members = { ours_key = 'dump_member_key' }",
                    )
                )
            if "reference_members" in cell:
                rm = cell["reference_members"]
                if not isinstance(rm, Mapping) or not rm:
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.reference_members",
                            "G01_VALUE",
                            "reference_members must be a non-empty table mapping ours_key -> dump_member_key",
                        )
                    )
                else:
                    for ok, rk in rm.items():
                        if not _is_nonempty_str(ok) or not _is_nonempty_str(rk):
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.reference_members",
                                    "G01_VALUE",
                                    "reference_members keys and values must be non-empty strings",
                                )
                            )

            # G02 checks on (reference_kind, parity_kind) and (reference_kind, pairing)
            eff_kind = use_obj.get("parity_kind") if use_obj else None
            eff_use = use_obj
            incompat = cell.get("incompatibility")
            if incompat is not None:
                if not isinstance(incompat, Mapping):
                    issues.append(
                        ValidationIssue(f"{prefix}.incompatibility", "G01_TYPE", "must be a table")
                    )
                else:
                    icls = incompat.get("class")
                    if icls == "reference_defect":
                        _require_fields(incompat, f"{prefix}.incompatibility", ("class",), issues)
                        _require_nonempty_str_fields(
                            incompat, f"{prefix}.incompatibility", ("class",), issues
                        )
                        if "evidence" in incompat and incompat["evidence"] is not None:
                            _require_nonempty_str_fields(
                                incompat, f"{prefix}.incompatibility", ("evidence",), issues
                            )
                        if "discrepancy_id" in incompat and incompat["discrepancy_id"] is not None:
                            _require_nonempty_str_fields(
                                incompat, f"{prefix}.incompatibility", ("discrepancy_id",), issues
                            )
                        beh = incompat.get("behaviour")
                        if beh is not None and beh not in ("bug_compatible", "corrected"):
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.incompatibility.behaviour",
                                    "G01_ENUM",
                                    f"invalid reference_defect behaviour {beh!r}; expected 'bug_compatible' or 'corrected'",
                                )
                            )
                        if "known_from" in incompat and incompat["known_from"] is not None:
                            _validate_known_from_ref(
                                incompat["known_from"],
                                f"{prefix}.incompatibility.known_from",
                                issues,
                            )
                    else:
                        _require_fields(
                            incompat,
                            f"{prefix}.incompatibility",
                            ("class", "evidence", "fallback_use"),
                            issues,
                        )
                        _require_nonempty_str_fields(
                            incompat, f"{prefix}.incompatibility", ("class", "evidence"), issues
                        )
                        if "known_from" in incompat and incompat["known_from"] is not None:
                            issues.append(
                                ValidationIssue(
                                    f"{prefix}.incompatibility.known_from",
                                    "G01_FORBIDDEN_FIELD",
                                    "known_from is only valid on incompatibility.class='reference_defect'",
                                )
                            )
                    if icls is not None and (
                        not isinstance(icls, str)
                        or (icls not in INCOMPATIBILITY_CLASSES and not icls.startswith("other:"))
                    ):
                        issues.append(
                            ValidationIssue(
                                f"{prefix}.incompatibility.class",
                                "G01_ENUM",
                                f"invalid incompatibility class {icls!r}",
                            )
                        )
                    fb = incompat.get("fallback_use")
                    if fb is not None:
                        _validate_use_entry(
                            fb,
                            f"{prefix}.incompatibility.fallback_use",
                            issues,
                            parity_mode=parity_mode,
                        )
                        if isinstance(fb, Mapping) and fb.get("parity_kind") in PARITY_KINDS:
                            eff_kind = fb.get("parity_kind")
                            eff_use = fb
                            if eff_kind == "within_tolerance":
                                any_within_tol = True

            if "discrepancy_id" in cell and cell["discrepancy_id"] is not None:
                _require_nonempty_str_fields(cell, prefix, ("discrepancy_id",), issues)
            if "discrepancy_ids" in cell and cell["discrepancy_ids"] is not None:
                dids = cell["discrepancy_ids"]
                if not isinstance(dids, list) or any(not _is_nonempty_str(x) for x in dids):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.discrepancy_ids",
                            "G01_VALUE",
                            "discrepancy_ids must be a list of non-empty strings",
                        )
                    )

            # WP59 (§3.4): per_input corpus cell validation (allowed kinds, corpus_sha256, min_n, multiplicity)
            for opt_bool in ("report_in_scope_refused", "compare_refusal_codes"):
                if (
                    opt_bool in cell
                    and cell[opt_bool] is not None
                    and not isinstance(cell[opt_bool], bool)
                ):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.{opt_bool}", "G01_TYPE", f"{opt_bool} must be a boolean"
                        )
                    )
            if pr == "per_input":
                if (
                    isinstance(eff_kind, str)
                    and eff_kind in PARITY_KINDS
                    and eff_kind not in ("bitwise", "within_tolerance", "behavioural")
                ):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.pooling_rule",
                            "G10_PER_INPUT_KIND",
                            f"pooling_rule='per_input' is only valid for bitwise, within_tolerance, or behavioural uses, got {eff_kind!r}",
                        )
                    )
                csha = cell.get("corpus_sha256")
                if not _is_nonempty_str(csha):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.corpus_sha256",
                            "G01_MISSING_FIELD",
                            "pooling_rule='per_input' requires non-empty corpus_sha256 (§3.4)",
                        )
                    )
                elif not is_sha256_hex(str(csha).strip()):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.corpus_sha256",
                            "G01_VALUE",
                            f"corpus_sha256 must be 64-hex sha256, got {csha!r}",
                        )
                    )
                if isinstance(eff_use, Mapping):
                    min_n_val = eff_use.get("min_n")
                    if (
                        min_n_val is None
                        or isinstance(min_n_val, bool)
                        or not isinstance(min_n_val, int)
                        or min_n_val < 1
                    ):
                        issues.append(
                            ValidationIssue(
                                f"{prefix}.use_id",
                                "G01_MIN_N",
                                f"per_input cell use {uid!r} requires integer min_n >= 1, got {min_n_val!r}",
                            )
                        )
                    if eff_kind == "behavioural":
                        thr_val = eff_use.get("threshold")
                        if (
                            isinstance(thr_val, (int, float))
                            and not isinstance(thr_val, bool)
                            and math.isfinite(float(thr_val))
                            and float(thr_val) < 1.0
                        ):
                            mult_val = eff_use.get("multiplicity")
                            if mult_val not in MULTIPLICITY_VALUES:
                                issues.append(
                                    ValidationIssue(
                                        f"{prefix}.use_id",
                                        "G01_MISSING_FIELD",
                                        f"behavioural corpus use {uid!r} with threshold < 1 requires multiplicity in {sorted(MULTIPLICITY_VALUES)}",
                                    )
                                )

            if (
                auth_ref_kind in REFERENCE_KINDS
                and isinstance(eff_kind, str)
                and eff_kind in PARITY_KINDS
                and eff_kind not in SUPPORT_MATRIX[auth_ref_kind]
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.use_id",
                        "G02_UNSUPPORTED_KIND",
                        f"reference kind {auth_ref_kind!r} cannot support parity_kind {eff_kind!r}",
                    )
                )
            if (
                pairing == "live"
                and auth_ref_kind in REFERENCE_KINDS
                and auth_ref_kind not in LIVE_PAIRING_ALLOWED_REFS
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.pairing",
                        "G02_LIVE_PAIRING_FORBIDDEN",
                        f"pairing='live' is not valid for reference kind {auth_ref_kind!r}",
                    )
                )
            if (
                declared_component_ids
                and _is_nonempty_str(cell.get("component_id"))
                and str(cell["component_id"]) not in declared_component_ids
            ):
                issues.append(
                    ValidationIssue(
                        f"{prefix}.component_id",
                        "G01_UNKNOWN_COMPONENT",
                        f"unknown component_id {cell['component_id']!r}",
                    )
                )

            exploratory_flag = bool(cell.get("exploratory", False))
            if (
                isinstance(dt, str)
                and dt in DATA_TIER_RANK
                and DATA_TIER_RANK[dt] >= badge_min_rank
                and not exploratory_flag
            ):
                required_cell_count += 1
            if dt == "production_shape" and mode == "confirmatory" and not exploratory_flag:
                has_confirmatory_prod = True

            if (
                all(
                    k in cell
                    for k in (
                        "component_id",
                        "use_id",
                        "knob_setting",
                        "axis_value",
                        "data_tier",
                        "pairing",
                    )
                )
                and isinstance(dt, str)
                and isinstance(pairing, str)
            ):
                cid = compute_cell_id(
                    str(cell["component_id"]),
                    str(cell["use_id"]),
                    cell["knob_setting"],
                    cell["axis_value"],
                    dt,
                    pairing,
                )
                if cid in seen_cell_ids:
                    issues.append(
                        ValidationIssue(prefix, "G01_DUPLICATE_CELL", f"duplicate cell_id {cid}")
                    )
                seen_cell_ids.add(cid)

        if required_cell_count == 0:
            issues.append(
                ValidationIssue(
                    "cell_plan",
                    "G01_ZERO_REQUIRED_CELLS",
                    "plan has zero required cells at or above badge_min_tier",
                )
            )
    elif cell_plan is not None:
        issues.append(
            ValidationIssue("cell_plan", "G01_TYPE", "[[cell_plan]] must be an array of tables")
        )

    if isinstance(uses, list) and isinstance(cell_plan, list):
        from bathos.parity.selectors import (
            SelectorEmptyMatchError,
            SelectorSchemaError,
            resolve_cell_selector,
        )

        for u_idx, u_item in enumerate(uses):
            if not isinstance(u_item, Mapping) or not _is_nonempty_str(u_item.get("id")):
                continue
            uid_s = str(u_item["id"])
            use_cells = [
                c for c in cell_plan if isinstance(c, Mapping) and str(c.get("use_id", "")) == uid_s
            ]
            nc_items: list[tuple[str, Any]] = []
            if isinstance(u_item.get("negative_control"), Mapping):
                nc_items.append((f"use[{u_idx}].negative_control", u_item["negative_control"]))
            if isinstance(u_item.get("negative_controls"), list):
                for nc_idx, nc_sub in enumerate(u_item["negative_controls"]):
                    if isinstance(nc_sub, Mapping):
                        nc_items.append((f"use[{u_idx}].negative_controls[{nc_idx}]", nc_sub))
            for nc_p, nc_obj in nc_items:
                ec = nc_obj.get("expect_cells")
                if isinstance(ec, list) and ec:
                    try:
                        resolve_cell_selector(ec, use_cells, allow_domain_scope=True)
                    except (SelectorSchemaError, SelectorEmptyMatchError) as exc:
                        issues.append(
                            ValidationIssue(
                                f"{nc_p}.expect_cells", "G01_SELECTOR_INVALID", str(exc)
                            )
                        )

    _validate_component_precision_bindings(
        components=data.get("component"),
        uses_by_id=uses_by_id,
        cell_plan=cell_plan,
        issues=issues,
    )

    if any_within_tol and not tolerances:
        issues.append(
            ValidationIssue(
                "tolerance",
                "G01_MISSING_SECTION",
                "[[tolerance]] is required when any use or fallback_use declares within_tolerance",
            )
        )

    # [[waiver]]
    waivers = data.get("waiver", [])
    if waivers is not None and not isinstance(waivers, list):
        issues.append(
            ValidationIssue("waiver", "G01_TYPE", "[[waiver]] must be an array of tables")
        )
        waivers = []
    for idx, w in enumerate(waivers):
        prefix = f"waiver[{idx}]"
        if not isinstance(w, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "waiver entry must be a table"))
            continue
        _require_fields(
            w, prefix, ("cell_selector", "reason_code", "reason_text", "judgement_id"), issues
        )
        _require_nonempty_str_fields(
            w, prefix, ("reason_code", "reason_text", "judgement_id"), issues
        )
        rc = w.get("reason_code")
        if rc is not None and rc not in WAIVER_REASON_CODES:
            issues.append(
                ValidationIssue(
                    f"{prefix}.reason_code", "G01_ENUM", f"invalid waiver reason_code {rc!r}"
                )
            )

    # [[assumption]] (§3.16)
    assumptions = data.get("assumption", [])
    if assumptions is not None and not isinstance(assumptions, list):
        issues.append(
            ValidationIssue("assumption", "G01_TYPE", "[[assumption]] must be an array of tables")
        )
        assumptions = []
    if has_confirmatory_prod and not assumptions:
        issues.append(
            ValidationIssue(
                "assumption",
                "G01_ASSUMPTIONS_REQUIRED",
                "[[assumption]] must be non-empty when any confirmatory production_shape cell is declared (§3.16)",
            )
        )
    for idx, a in enumerate(assumptions):
        prefix = f"assumption[{idx}]"
        if not isinstance(a, Mapping):
            issues.append(ValidationIssue(prefix, "G01_TYPE", "assumption entry must be a table"))
            continue
        _require_fields(a, prefix, ("id", "text", "load_bearing", "status"), issues)
        _require_nonempty_str_fields(a, prefix, ("id", "text", "status"), issues)
        st = a.get("status")
        if st == "probed" and not _is_nonempty_str(a.get("evidence")):
            issues.append(
                ValidationIssue(
                    f"{prefix}.evidence",
                    "G01_MISSING_FIELD",
                    "probed assumption requires 'evidence'",
                )
            )
        elif st == "unprobed" and not _is_nonempty_str(a.get("probe")):
            issues.append(
                ValidationIssue(
                    f"{prefix}.probe", "G01_MISSING_FIELD", "unprobed assumption requires 'probe'"
                )
            )
        elif st is not None and st not in ("probed", "unprobed"):
            issues.append(ValidationIssue(f"{prefix}.status", "G01_ENUM", f"invalid status {st!r}"))

    # [environment]
    env = data.get("environment")
    if isinstance(env, Mapping):
        _require_fields(env, "environment", ("pool_critical", "frameworks"), issues)
        if "pool_critical" in env:
            pc = env["pool_critical"]
            if not isinstance(pc, list) or any(not isinstance(item, str) for item in pc):
                issues.append(
                    ValidationIssue(
                        "environment.pool_critical", "G01_TYPE", "must be a list of strings"
                    )
                )
        fw = env.get("frameworks")
        if isinstance(fw, Mapping):
            _require_fields(fw, "environment.frameworks", ("ours", "reference"), issues)
            for side in ("ours", "reference"):
                if side in fw and (
                    not isinstance(fw[side], list) or any(not isinstance(s, str) for s in fw[side])
                ):
                    issues.append(
                        ValidationIssue(
                            f"environment.frameworks.{side}",
                            "G01_TYPE",
                            f"{side} must be a list of strings",
                        )
                    )
        elif fw is not None:
            issues.append(
                ValidationIssue("environment.frameworks", "G01_TYPE", "frameworks must be a table")
            )
    elif env is not None:
        issues.append(ValidationIssue("environment", "G01_TYPE", "[environment] must be a table"))

    # [amendment]
    if "amendment" in data:
        am = data["amendment"]
        if not isinstance(am, Mapping):
            issues.append(ValidationIssue("amendment", "G01_TYPE", "[amendment] must be a table"))
        else:
            if "results_seen" in am:
                issues.append(
                    ValidationIssue(
                        "amendment.results_seen",
                        "G01_FORBIDDEN_FIELD",
                        "results_seen is derived, never declared (§3.17.1)",
                    )
                )
            phase = am.get("phase")
            if phase is not None and phase not in AMENDMENT_PHASES:
                issues.append(
                    ValidationIssue(
                        "amendment.phase",
                        "G01_ENUM",
                        f"invalid amendment phase {phase!r}; expected one of {sorted(AMENDMENT_PHASES)}",
                    )
                )
            if mode == "exploratory" or phase == "pre_results":
                _require_nonempty_str_fields(am, "amendment", ("reason",), issues)
                for opt_f in ("judgement_id", "derived_from_observation"):
                    if opt_f in am and am[opt_f] is not None:
                        _require_nonempty_str_fields(am, "amendment", (opt_f,), issues)
            else:
                _require_nonempty_str_fields(
                    am, "amendment", ("reason", "judgement_id", "derived_from_observation"), issues
                )

    # [holdout]
    if "holdout" in data:
        ho = data["holdout"]
        if not isinstance(ho, Mapping):
            issues.append(ValidationIssue("holdout", "G01_TYPE", "[holdout] must be a table"))
        else:
            _require_fields(ho, "holdout", ("pool", "permutation", "floor"), issues)

    if not allow_draft:
        issues.extend(detect_placeholders(data))

    return issues


_FULL_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")


#: The environment fields of a result and of a report (spec §3.11 and §9.3.3, revision 11): where the
#: grader ran (the parity store's path and layer) and which library did the comparing (numpy). Grade verify
#: and report verify both take these from this one definition. Every other field is content.
ENVIRONMENT_STORE_KEYS: tuple[str, ...] = ("path", "layer")
ENVIRONMENT_BACKEND_KEYS: tuple[str, ...] = ("numpy_version", "scipy_version")


def split_store_environment(store: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split a ``parity_store`` object into ``(environment fields, content fields)``.

    Environment is the keys in ``ENVIRONMENT_STORE_KEYS``; every other key is content and is returned in the
    second mapping, so a caller that compares content fails on an extra key.
    """
    env = {key: store[key] for key in ENVIRONMENT_STORE_KEYS if key in store}
    content = {key: value for key, value in store.items() if key not in ENVIRONMENT_STORE_KEYS}
    return env, content


#: Keys an ``evidence_runs[]`` entry must carry to be counted (revision 11). An entry without them was
#: written by a grader that predates them; the spec gives no migration rule, so it is refused, not guessed.
EVIDENCE_RUN_COUNT_KEYS = ("git_hash", "git_provenance_source", "cited_by_counted_cell")


def missing_evidence_run_fields(entry: Mapping[str, Any]) -> list[str]:
    """Return the revision 11 fields an ``evidence_runs[]`` entry lacks (empty when complete)."""
    return [key for key in EVIDENCE_RUN_COUNT_KEYS if key not in entry]


def revision11_missing_fields(result: Mapping[str, Any]) -> list[str]:
    """Return every revision 11 dirty-run field a stored result lacks, as dotted names (empty when complete).

    Covers each ``evidence_runs[]`` entry's ``git_hash``, ``git_provenance_source`` and
    ``cited_by_counted_cell``, and ``cell_counts.dirty_runs``. A result written before revision 11 lacks
    some of them; the grader's verify and the report builder both use this one detection.
    """
    missing: list[str] = []
    for idx, entry in enumerate(result.get("evidence_runs", []) or []):
        if isinstance(entry, Mapping):
            missing.extend(
                f"evidence_runs[{idx}].{key}" for key in missing_evidence_run_fields(entry)
            )
    counts = result.get("cell_counts")
    if not (isinstance(counts, Mapping) and "dirty_runs" in counts):
        missing.append("cell_counts.dirty_runs")
    return missing


def evidence_run_counts_as_dirty(entry: Mapping[str, Any]) -> bool:
    """Return True when an ``evidence_runs[]`` entry counts toward ``dirty runs (k)`` (spec §3.11.2).

    A run counts when it is cited by a counted cell of the graded declaration, is not hidden
    (superseded), and either its tree was dirty (``git_dirty``) or it has no usable git state:
    ``git_hash`` is not a 40-hex sha, ``git_provenance_source`` is ``"none"``, or the env blob's
    git group status (``git_group_status``) starts with ``"failed:"``. A run cited by a counted
    cell whose catalog row is missing has ``git_hash = None`` here and counts: the badge cannot
    say the tree was clean when nothing recorded it. The grader, the report and the badge validator all
    use this one predicate.

    Raises ValueError when the entry predates the revision 11 fields.
    """
    missing = missing_evidence_run_fields(entry)
    if missing:
        raise ValueError(
            f"evidence_runs entry {entry.get('run_id')!r} has no {missing}: it was recorded before "
            "the revision 11 fields existed; regenerate the result with `bth parity grade`"
        )
    if entry.get("is_hidden") or not entry.get("cited_by_counted_cell"):
        return False
    if bool(entry.get("git_dirty")):
        return True
    git_group_status = entry.get("git_group_status")
    if isinstance(git_group_status, str) and git_group_status.startswith("failed:"):
        return True
    git_hash = entry.get("git_hash")
    if not isinstance(git_hash, str) or not _FULL_GIT_SHA_RE.fullmatch(git_hash):
        return True
    return entry.get("git_provenance_source") == "none"


def implementation_revision_record(
    evidence_runs: Sequence[Mapping[str, Any]],
    declared_commit: str,
    instrumentation: str = "instrumented",
) -> dict[str, Any]:
    """Return which commit the counted evidence on our side ran on (debt 4325).

    ``declared_commit`` is the commit checked out at ``declare``; it says nothing about what was
    measured. The runs that decide are those cited by a counted cell, not hidden, and holding cell
    evidence; a run a cell only names measured nothing on our side. ``status`` is one of:

    - ``observed``: all ran on one clean commit, read from the checkout (``commit`` is set);
    - ``stated``: the same, but at least one commit came from a standalone bundle, where the adapter
      manifest states it and no tree is read (``commit`` is set);
    - ``dirty``: one commit, but a tree had uncommitted changes (``commit`` is the one it sat on);
    - ``mixed``: the commits differ;
    - ``undetermined``: a run has no usable git state, or no run is counted, or the record is
      ``black_box`` and a commit was read from the run script's checkout, which need not be the code
      behind the box.

    ``commit`` is ``None`` for ``mixed`` and ``undetermined``. ``commit_source`` says where ``commit``
    came from: ``implementation_checkout`` (every counted run imported the implementation from an
    editable checkout, whose commit this is), ``run_script_checkout`` (the repository holding the run
    script, not confirmed to be the implementation's), ``adapter_manifest`` (stated), or ``None``. An all-zero ``declared_commit`` is the
    placeholder ``parity ingest`` writes when nothing was declared, so it reads as not recorded.
    """

    def _commit(value: Any) -> str | None:
        if isinstance(value, str) and _FULL_GIT_SHA_RE.fullmatch(value):
            return value
        return None

    counted = [
        e
        for e in evidence_runs
        if isinstance(e, Mapping)
        and e.get("cited_by_counted_cell")
        and not e.get("is_hidden")
        and not e.get("no_cell_evidence")
    ]
    commits: set[str] = set()
    missing = not counted
    dirty = False
    n_own = 0
    static = False
    for entry in counted:
        own = entry.get("implementation_checkout")
        if (
            isinstance(own, Mapping)
            and own.get("imported") is True
            and instrumentation != "black_box"
        ):
            # The implementation is an editable install from another repository and import resolves
            # into it: that checkout is the code under test, and the run script's commit is not.
            n_own += 1
            static = static or own.get("import_check") != "loaded_files"
            commit = _commit(own.get("commit"))
            if commit is None or not isinstance(own.get("dirty"), bool):
                missing = True
            else:
                commits.add(commit)
                dirty = dirty or own["dirty"]
            continue
        # A dirty installed implementation checkout is reported even when it was not confirmed.
        dirty = dirty or bool(entry.get("git_dirty"))
        dirty = dirty or (isinstance(own, Mapping) and own.get("dirty") is True)
        commit = _commit(entry.get("git_hash"))
        group_status = entry.get("git_group_status")
        if (
            commit is None
            or (
                instrumentation == "black_box"
                and entry.get("git_provenance_source") != "standalone"
            )
            or entry.get("git_provenance_source") == "none"
            or (isinstance(group_status, str) and group_status.startswith("failed:"))
        ):
            missing = True
        else:
            commits.add(commit)
    if missing:
        status = "undetermined"
    elif len(commits) > 1:
        status = "mixed"
    elif dirty:
        status = "dirty"
    elif any(e.get("git_provenance_source") == "standalone" for e in counted):
        status = "stated"
    else:
        status = "observed"
    if status == "stated":
        commit_source: str | None = "adapter_manifest"
    elif status in ("observed", "dirty") and n_own == len(counted):
        commit_source = "implementation_checkout"
    elif status in ("observed", "dirty"):
        # ``bth run`` records the checkout that holds the run script, which is not checked to be the
        # implementation's own repository, so this commit may not be the code under test.
        commit_source = "run_script_checkout"
    else:
        commit_source = None
    record = {
        "status": status,
        "commit": next(iter(commits)) if status in ("observed", "stated", "dirty") else None,
        "commit_source": commit_source,
        "declared_commit": _commit(declared_commit) if str(declared_commit).strip("0") else None,
        "evidence_commits": sorted(commits),
    }
    if commit_source == "implementation_checkout":
        record["import_check"] = "static" if static else "loaded_files"
    return record


def implementation_revision_block(result: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The result's ``grade_inputs.implementation_revision``; ``None`` on a result without the field."""
    gi = result.get("grade_inputs")
    block = gi.get("implementation_revision") if isinstance(gi, Mapping) else None
    return block if isinstance(block, Mapping) else None


def measured_revision_token(block: Mapping[str, Any]) -> str:
    """The measured commit, or the status word (at most 12 characters) when there is none."""
    return str(block.get("commit") or block.get("status") or "undetermined")


def validate_result_structure(result: Mapping[str, Any]) -> list[ValidationIssue]:
    """Validate structural conformance of a parity result object against WP03a/§3.2 result schema."""
    issues: list[ValidationIssue] = []
    required_top = (
        "schema_version",
        "standard_version",
        "record_id",
        "record_sha256",
        "grader_version",
        "grade_inputs",
        "evidence_runs",
        "cells",
        "components",
        "supplementary",
        "checks_admissibility",
        "cell_counts",
        "clauses",
        "gates",
        "amendments",
        "prior_records_on_pair",
    )
    _require_fields(result, "result", required_top, issues)
    _require_nonempty_str_fields(
        result,
        "result",
        ("schema_version", "standard_version", "record_id", "record_sha256", "grader_version"),
        issues,
    )
    if "bundle_sha256" not in result:
        issues.append(
            ValidationIssue(
                "result.bundle_sha256",
                "G01_MISSING_FIELD",
                "missing required field 'result.bundle_sha256'",
            )
        )
    if result.get("schema_version") not in (None, "parity_result.v1"):
        issues.append(
            ValidationIssue(
                "result.schema_version",
                "RESULT_SCHEMA",
                "schema_version must be 'parity_result.v1'",
            )
        )
    sv = result.get("standard_version")
    if isinstance(sv, str) and not _SEMVER_RE.match(sv):
        issues.append(
            ValidationIssue("result.standard_version", "RESULT_SCHEMA", f"invalid semver {sv!r}")
        )
    if "probe_contract_version" in result and result.get("probe_contract_version") is not None:
        pcv = result.get("probe_contract_version")
        if not isinstance(pcv, str) or not PROBE_CONTRACT_VERSION_RE.match(pcv):
            issues.append(
                ValidationIssue(
                    "result.probe_contract_version",
                    "RESULT_SCHEMA",
                    f"invalid probe_contract_version {pcv!r}",
                )
            )
    rsha = result.get("record_sha256")
    if isinstance(rsha, str) and not _SHA256_HEX_RE.match(rsha):
        issues.append(
            ValidationIssue(
                "result.record_sha256", "RESULT_SCHEMA", f"invalid record_sha256 {rsha!r}"
            )
        )
    prp = result.get("prior_records_on_pair")
    if prp is not None and (isinstance(prp, bool) or not isinstance(prp, int) or prp < 0):
        issues.append(
            ValidationIssue(
                "result.prior_records_on_pair", "RESULT_TYPE", "must be non-negative int"
            )
        )

    gi = result.get("grade_inputs")
    if isinstance(gi, Mapping):
        for k in (
            "as_of",
            "target_revisions",
            "drift_run_id",
            "ledger_high_water_mark",
            "gate_stages",
            "comparison_backend",
        ):
            if k not in gi:
                issues.append(
                    ValidationIssue(
                        f"result.grade_inputs.{k}",
                        "RESULT_MISSING_FIELD",
                        f"missing grade_inputs.{k}",
                    )
                )
        if "parity_store" in gi and gi["parity_store"] is not None:
            ps = gi["parity_store"]
            if (
                not isinstance(ps, Mapping)
                or not _is_nonempty_str(ps.get("path"))
                or not _is_nonempty_str(ps.get("layer"))
            ):
                issues.append(
                    ValidationIssue(
                        "result.grade_inputs.parity_store",
                        "RESULT_TYPE",
                        "parity_store must have non-empty path and layer",
                    )
                )
        if "evidence_run_ids_filter" in gi and gi["evidence_run_ids_filter"] is not None:
            erf = gi["evidence_run_ids_filter"]
            if not isinstance(erf, list) or any(not isinstance(x, str) for x in erf):
                issues.append(
                    ValidationIssue(
                        "result.grade_inputs.evidence_run_ids_filter",
                        "RESULT_TYPE",
                        "evidence_run_ids_filter must be list of strings or null",
                    )
                )
        if "overlay_hooks" in gi and gi["overlay_hooks"] is not None:
            oh = gi["overlay_hooks"]
            if not isinstance(oh, list) or any(not isinstance(x, str) for x in oh):
                issues.append(
                    ValidationIssue(
                        "result.grade_inputs.overlay_hooks",
                        "RESULT_TYPE",
                        "overlay_hooks must be list of strings",
                    )
                )
    elif gi is not None:
        issues.append(
            ValidationIssue("result.grade_inputs", "RESULT_TYPE", "grade_inputs must be an object")
        )

    if "parity_store" in result and result["parity_store"] is not None:
        ps = result["parity_store"]
        if (
            not isinstance(ps, Mapping)
            or not _is_nonempty_str(ps.get("path"))
            or not _is_nonempty_str(ps.get("layer"))
        ):
            issues.append(
                ValidationIssue(
                    "result.parity_store",
                    "RESULT_TYPE",
                    "parity_store must have non-empty path and layer",
                )
            )

    ev_runs = result.get("evidence_runs")
    if isinstance(ev_runs, list):
        for idx, er in enumerate(ev_runs):
            if not isinstance(er, Mapping):
                issues.append(
                    ValidationIssue(
                        f"result.evidence_runs[{idx}]", "RESULT_TYPE", "must be an object"
                    )
                )
                continue
            for k in (
                "run_id",
                "outcome",
                "validity_state",
                "env_blob_sha256",
                "declaration_blob_sha256",
                *EVIDENCE_RUN_COUNT_KEYS,
            ):
                if k not in er:
                    issues.append(
                        ValidationIssue(
                            f"result.evidence_runs[{idx}].{k}",
                            "RESULT_MISSING_FIELD",
                            f"missing {k}",
                        )
                    )
            if "git_dirty" in er and not isinstance(er["git_dirty"], bool):
                issues.append(
                    ValidationIssue(
                        f"result.evidence_runs[{idx}].git_dirty",
                        "RESULT_TYPE",
                        "git_dirty must be boolean",
                    )
                )
            for str_or_null_key in (
                "git_hash",
                "git_provenance_source",
                "git_group_status",
                "env_blob_sha256",
            ):
                if (
                    str_or_null_key in er
                    and er[str_or_null_key] is not None
                    and not isinstance(er[str_or_null_key], str)
                ):
                    issues.append(
                        ValidationIssue(
                            f"result.evidence_runs[{idx}].{str_or_null_key}",
                            "RESULT_TYPE",
                            f"{str_or_null_key} must be a string or null",
                        )
                    )
            if "cited_by_counted_cell" in er and not isinstance(er["cited_by_counted_cell"], bool):
                issues.append(
                    ValidationIssue(
                        f"result.evidence_runs[{idx}].cited_by_counted_cell",
                        "RESULT_TYPE",
                        "cited_by_counted_cell must be boolean",
                    )
                )

    if "has_dirty_evidence_run" in result and not isinstance(
        result["has_dirty_evidence_run"], bool
    ):
        issues.append(
            ValidationIssue(
                "result.has_dirty_evidence_run",
                "RESULT_TYPE",
                "has_dirty_evidence_run must be boolean",
            )
        )
    if "dirty_evidence_run_ids" in result:
        drids = result["dirty_evidence_run_ids"]
        if not isinstance(drids, list) or any(not isinstance(x, str) for x in drids):
            issues.append(
                ValidationIssue(
                    "result.dirty_evidence_run_ids",
                    "RESULT_TYPE",
                    "dirty_evidence_run_ids must be list of strings",
                )
            )
    if "implementation_weights" in result and result["implementation_weights"] is not None:
        _validate_implementation_weights(
            result["implementation_weights"],
            "result.implementation_weights",
            issues,
            code_prefix="RESULT",
            allowed_statuses=WEIGHTS_CHECKPOINT_STATUSES_GRADABLE,
        )

    cells = result.get("cells")
    required_cell_keys = (
        "cell_id",
        "verdict",
        "overlays",
        "achieved_kinds",
        "declared_kind",
        "metric_values",
        "n",
        "tolerance_ref",
        "evidence_run_ids",
        "pooling_rule",
        "cell_evidence_sha256",
        "input_sha256",
        "pin_set",
        "nondegeneracy",
        "evidence_level",
        "flags",
    )
    if isinstance(cells, list):
        for idx, cell in enumerate(cells):
            if not isinstance(cell, Mapping):
                issues.append(
                    ValidationIssue(f"result.cells[{idx}]", "RESULT_TYPE", "must be an object")
                )
                continue
            for ck in required_cell_keys:
                if ck not in cell:
                    issues.append(
                        ValidationIssue(
                            f"result.cells[{idx}].{ck}", "RESULT_MISSING_FIELD", f"missing {ck}"
                        )
                    )
            if cell.get("verdict") not in VERDICTS:
                issues.append(
                    ValidationIssue(
                        f"result.cells[{idx}].verdict",
                        "RESULT_VERDICT",
                        f"invalid verdict {cell.get('verdict')!r}",
                    )
                )
            if (
                "reference_source" in cell
                and cell["reference_source"] is not None
                and not isinstance(cell["reference_source"], str)
            ):
                issues.append(
                    ValidationIssue(
                        f"result.cells[{idx}].reference_source",
                        "RESULT_TYPE",
                        "reference_source must be a string or null",
                    )
                )
            if "known_from" in cell and cell["known_from"] is not None:
                _validate_known_from_ref(
                    cell["known_from"],
                    f"result.cells[{idx}].known_from",
                    issues,
                    code_prefix="RESULT",
                )

    counts = result.get("cell_counts")
    if isinstance(counts, Mapping):
        for ck in (
            "required",
            "passing",
            "by_kind",
            "not_covered",
            "waived",
            "not_run",
            "declared_deviations",
            "registry_knobs_non_excluded",
            "registry_knobs_covered",
            "unplanned_knobs",
            "dirty_runs",
        ):
            if ck not in counts:
                issues.append(
                    ValidationIssue(
                        f"result.cell_counts.{ck}", "RESULT_MISSING_FIELD", f"missing {ck}"
                    )
                )
        if "dirty_runs" in counts:
            dr = counts["dirty_runs"]
            if isinstance(dr, bool) or not isinstance(dr, int) or dr < 0:
                issues.append(
                    ValidationIssue(
                        "result.cell_counts.dirty_runs",
                        "RESULT_TYPE",
                        "dirty_runs must be non-negative int",
                    )
                )
        if "known_defect_deviations" in counts and counts["known_defect_deviations"] is not None:
            kd = counts["known_defect_deviations"]
            if isinstance(kd, bool) or not isinstance(kd, int) or kd < 0:
                issues.append(
                    ValidationIssue(
                        "result.cell_counts.known_defect_deviations",
                        "RESULT_TYPE",
                        "known_defect_deviations must be non-negative int",
                    )
                )

    clauses = result.get("clauses")
    if isinstance(clauses, list):
        for idx, clause in enumerate(clauses):
            if not isinstance(clause, Mapping):
                issues.append(
                    ValidationIssue(f"result.clauses[{idx}]", "RESULT_TYPE", "must be an object")
                )
                continue
            _require_fields(
                clause,
                f"result.clauses[{idx}]",
                ("clause_id", "kinds", "passing", "required", "axes"),
                issues,
            )
            axes = clause.get("axes")
            if not isinstance(axes, Mapping):
                issues.append(
                    ValidationIssue(f"result.clauses[{idx}].axes", "RESULT_AXES", "axes missing")
                )
            else:
                _require_fields(
                    axes,
                    f"result.clauses[{idx}].axes",
                    ("result", "coverage", "assurance", "freshness", "registration"),
                    issues,
                )

    gates = result.get("gates")
    if isinstance(gates, list):
        for idx, g in enumerate(gates):
            if not isinstance(g, Mapping) or "code" not in g or "stage" not in g:
                issues.append(
                    ValidationIssue(
                        f"result.gates[{idx}]", "RESULT_GATES", "gate must have code and stage"
                    )
                )

    badge = result.get("badge")
    if badge is not None:
        if not isinstance(badge, Mapping):
            issues.append(
                ValidationIssue("result.badge", "RESULT_TYPE", "badge must be an object or null")
            )
        else:
            _require_nonempty_str_fields(
                badge, "result.badge", ("t0", "t1", "t1_sha256", "t2_sha256"), issues
            )

    return issues


def render_declaration_scaffold(
    record_id: str,
    *,
    impl_name: str = "my-tool",
    impl_repo: str = "https://github.com/example/my-tool",
    impl_licence: str = "MIT",
) -> str:
    """Render a commented Ring-0-valid ``*.parity.bth.toml`` scaffold template."""
    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    return f'''[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
prior_runs = []
control = false
badge_min_tier = "toy"

[implementation]
name = "{impl_name}"
repo = "{impl_repo}"
licence = "{impl_licence}"
third_party = false

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "sealed_dump"
identity = {{ dump_sha256 = "0000000000000000000000000000000000000000000000000000000000000000", producer_run_id = "run_0000", upstream_commit = "0000000000000000000000000000000000000000" }}
licence = "MIT"

[registry]
registry_id = "0000000000000000000000000000000000000000000000000000000000000000"
drift_status_max_age_days = 30

[[use]]
id = "score-main"
purpose = "Reproduce reference model scores"
output_type = "scores"
quantity = "Per-residue model score tensor"
parity_kind = "within_tolerance"
metric = {{ id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }}
negative_control = {{ kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@deadbeef", expect = "fail" }}
judgement_id = "jdg_0000000000000001"
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[[tolerance]]
id = "f32-owner"
dtype = "float32"
applies_to = ["model"]
atol = 1e-4
rtol = 1e-4
basis = "owner_stated"
judgement_id = "jdg_0000000000000002"

[[cell_plan]]
use_id = "score-main"
component_id = "model"
knob_setting = {{}}
axis_value = {{ input = "example" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "f32-owner"

[environment]
pool_critical = [{pool_str}]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
'''


# ---------------------------------------------------------------------------
# Independent schema-layer validator (WP32: two-validator agreement contract)
# ---------------------------------------------------------------------------

_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}


def _load_published_schema(schema_name: str) -> dict[str, Any]:
    cached = _SCHEMA_CACHE.get(schema_name)
    if cached is not None:
        return cached
    from cisternal_core.schemas import load_schema

    loaded = load_schema(schema_name)
    _SCHEMA_CACHE[schema_name] = loaded
    return loaded


def _schema_json_equal(lhs: Any, rhs: Any) -> bool:
    if isinstance(lhs, bool) or isinstance(rhs, bool):
        return type(lhs) is type(rhs) and lhs == rhs
    if isinstance(lhs, (int, float)) and isinstance(rhs, (int, float)):
        return lhs == rhs
    if isinstance(lhs, Mapping) and isinstance(rhs, Mapping):
        return set(lhs.keys()) == set(rhs.keys()) and all(
            _schema_json_equal(lhs[k], rhs[k]) for k in lhs
        )
    if isinstance(lhs, list) and isinstance(rhs, list):
        return len(lhs) == len(rhs) and all(
            _schema_json_equal(x, y) for x, y in zip(lhs, rhs, strict=True)
        )
    return type(lhs) is type(rhs) and lhs == rhs


def _schema_type_matches(val: Any, kind: str) -> bool:
    if kind == "null":
        return val is None
    if kind == "boolean":
        return isinstance(val, bool)
    if kind == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if kind == "number":
        return (
            isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(float(val))
        )
    if kind == "string":
        return isinstance(val, str)
    if kind == "array":
        return isinstance(val, list)
    if kind == "object":
        return isinstance(val, Mapping)
    return True


def _compile_ecma_regex(pattern: str) -> re.Pattern[str]:
    buf: list[str] = []
    in_bracket = False
    idx = 0
    total = len(pattern)
    while idx < total:
        ch = pattern[idx]
        if ch == "\\" and idx + 1 < total:
            buf.append(ch)
            buf.append(pattern[idx + 1])
            idx += 2
            continue
        if ch == "[" and not in_bracket:
            in_bracket = True
        elif ch == "]" and in_bracket:
            in_bracket = False
        elif not in_bracket and ch == "^":
            buf.append(r"\A")
            idx += 1
            continue
        elif not in_bracket and ch == "$":
            buf.append(r"\Z")
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    try:
        return re.compile("".join(buf))
    except re.error:
        return re.compile(pattern)


def _resolve_schema_ref(root: Mapping[str, Any], ref: str) -> Mapping[str, Any]:
    from urllib.parse import unquote

    if not ref.startswith("#"):
        raise ValueError(f"Unsupported external schema $ref: {ref!r}")
    if ref == "#":
        return root
    parts = ref[2:].split("/") if ref.startswith("#/") else ref[1:].split("/")
    node: Any = root
    for raw_seg in parts:
        seg = unquote(raw_seg).replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and seg in node:
            node = node[seg]
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes)):
            node = node[int(seg)]
        else:
            raise KeyError(f"Unresolvable schema $ref {ref!r} segment {seg!r}")
    if not isinstance(node, Mapping):
        raise ValueError(f"Schema $ref {ref!r} resolved to non-object")
    return node


def _eval_schema_node(
    instance: Any,
    schema: Mapping[str, Any] | bool,
    root: Mapping[str, Any],
    path: str,
    issues: list[ValidationIssue],
) -> None:
    if isinstance(schema, bool):
        if not schema:
            issues.append(ValidationIssue(path, "SCHEMA_FALSE", "disallowed by false schema"))
        return

    if "$ref" in schema:
        _eval_schema_node(
            instance, _resolve_schema_ref(root, str(schema["$ref"])), root, path, issues
        )

    if "type" in schema:
        spec = schema["type"]
        allowed = (spec,) if isinstance(spec, str) else tuple(spec)
        if not any(_schema_type_matches(instance, t) for t in allowed):
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_TYPE",
                    f"expected {spec!r}, got {type(instance).__name__}",
                )
            )
            return

    if "const" in schema and not _schema_json_equal(instance, schema["const"]):
        issues.append(
            ValidationIssue(
                path,
                "SCHEMA_CONST",
                f"expected constant {schema['const']!r}, got {instance!r}",
            )
        )

    if "enum" in schema and not any(_schema_json_equal(instance, opt) for opt in schema["enum"]):
        issues.append(
            ValidationIssue(
                path,
                "SCHEMA_ENUM",
                f"value {instance!r} not in {schema['enum']!r}",
            )
        )

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_MIN_LENGTH",
                    f"length {len(instance)} < minLength {schema['minLength']}",
                )
            )
        if "pattern" in schema:
            pat = str(schema["pattern"])
            if _compile_ecma_regex(pat).search(instance) is None:
                issues.append(
                    ValidationIssue(
                        path,
                        "SCHEMA_PATTERN",
                        f"value {instance!r} does not match pattern {pat!r}",
                    )
                )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_MINIMUM",
                    f"value {instance!r} < minimum {schema['minimum']!r}",
                )
            )
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_EXCLUSIVE_MINIMUM",
                    f"value {instance!r} <= exclusiveMinimum {schema['exclusiveMinimum']!r}",
                )
            )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_MIN_ITEMS",
                    f"array length {len(instance)} < minItems {schema['minItems']}",
                )
            )
        if "items" in schema:
            item_schema = schema["items"]
            for idx, item in enumerate(instance):
                _eval_schema_node(item, item_schema, root, f"{path}[{idx}]", issues)

    if isinstance(instance, Mapping):
        if "minProperties" in schema and len(instance) < int(schema["minProperties"]):
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_MIN_PROPERTIES",
                    f"object property count {len(instance)} < minProperties {schema['minProperties']}",
                )
            )
        if "required" in schema:
            for req in schema["required"]:
                if req not in instance:
                    issues.append(
                        ValidationIssue(
                            f"{path}.{req}",
                            "SCHEMA_REQUIRED",
                            f"missing required property {req!r}",
                        )
                    )
        if "propertyNames" in schema:
            pname = schema["propertyNames"]
            for key in instance:
                _eval_schema_node(key, pname, root, f"{path}.<key:{key}>", issues)

        props = schema.get("properties")
        prop_map = props if isinstance(props, Mapping) else {}
        for key, val in instance.items():
            sub_path = f"{path}.{key}"
            if key in prop_map:
                _eval_schema_node(val, prop_map[key], root, sub_path, issues)
            elif "additionalProperties" in schema:
                ap = schema["additionalProperties"]
                if ap is False:
                    issues.append(
                        ValidationIssue(
                            sub_path,
                            "SCHEMA_ADDITIONAL_PROPERTIES",
                            f"unexpected property {key!r}",
                        )
                    )
                elif isinstance(ap, Mapping):
                    _eval_schema_node(val, ap, root, sub_path, issues)

    if "allOf" in schema:
        for sub in schema["allOf"]:
            _eval_schema_node(instance, sub, root, path, issues)

    if "anyOf" in schema:
        matched = False
        for sub in schema["anyOf"]:
            sub_issues: list[ValidationIssue] = []
            _eval_schema_node(instance, sub, root, path, sub_issues)
            if not sub_issues:
                matched = True
                break
        if not matched:
            issues.append(
                ValidationIssue(path, "SCHEMA_ANY_OF", "matched none of the anyOf subschemas")
            )

    if "oneOf" in schema:
        match_count = 0
        for sub in schema["oneOf"]:
            sub_issues = []
            _eval_schema_node(instance, sub, root, path, sub_issues)
            if not sub_issues:
                match_count += 1
        if match_count != 1:
            issues.append(
                ValidationIssue(
                    path,
                    "SCHEMA_ONE_OF",
                    f"expected exactly 1 matching oneOf subschema, got {match_count}",
                )
            )

    if "not" in schema:
        not_issues: list[ValidationIssue] = []
        _eval_schema_node(instance, schema["not"], root, path, not_issues)
        if not not_issues:
            issues.append(ValidationIssue(path, "SCHEMA_NOT", "matched forbidden 'not' subschema"))

    if "if" in schema and ("then" in schema or "else" in schema):
        if_issues: list[ValidationIssue] = []
        _eval_schema_node(instance, schema["if"], root, path, if_issues)
        if not if_issues:
            if "then" in schema:
                _eval_schema_node(instance, schema["then"], root, path, issues)
        elif "else" in schema:
            _eval_schema_node(instance, schema["else"], root, path, issues)


def validate_schema_layer(
    data: Any,
    schema_name: str = "parity_declaration.v1.json",
) -> list[ValidationIssue]:
    """Validate *data* strictly against a published JSON Schema in ``cisternal_core.schemas``."""
    schema = _load_published_schema(schema_name)
    issues: list[ValidationIssue] = []
    _eval_schema_node(data, schema, schema, "$", issues)
    return issues


def validate_declaration_schema_layer(data: Any) -> list[ValidationIssue]:
    """Validate declaration payload strictly at the ``parity_declaration.v1.json`` schema layer."""
    return validate_schema_layer(data, "parity_declaration.v1.json")


def validate_cell_evidence_schema_layer(data: Any) -> list[ValidationIssue]:
    """Validate cell evidence payload strictly at the ``cell_evidence.v1.json`` schema layer."""
    return validate_schema_layer(data, "cell_evidence.v1.json")


def validate_result_schema_layer(data: Any) -> list[ValidationIssue]:
    """Validate parity result payload strictly at the ``parity_result.v1.json`` schema layer."""
    return validate_schema_layer(data, "parity_result.v1.json")


def validate_report_schema_layer(data: Any) -> list[ValidationIssue]:
    """Validate parity report payload strictly at the ``parity_report.v1.json`` schema layer."""
    return validate_schema_layer(data, "parity_report.v1.json")
