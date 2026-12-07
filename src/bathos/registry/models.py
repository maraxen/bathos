"""Canonical data models and identity hashing for the knob & axis registry (spec §4.1–§4.4)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bathos.parity.schema import DATA_TIERS, canonical_json, is_sha256_hex

EQUIVALENCES = frozenset({"identical", "semantic", "divergence", "exclusion", "extension"})
ALIAS_KINDS = frozenset({"semantics", "inert", "refused"})
VALID_DRIFT_STATUSES = frozenset({"pass", "drift(pinned)", "upstream_moved", "not_run"})
AXIS_KINDS = frozenset(
    {
        "structure_class",
        "sequence_length",
        "length_bin",
        "batch_size",
        "dtype",
        "device_class",
        "backend",
        "custom",
    }
)


def _require_nonempty_str(val: Any, field_name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {val!r}")
    return val


def _require_nonneg_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{field_name} must be a non-negative int (not bool), got {val!r}")
    return val


def normalize_equivalence(raw: str) -> str:
    """Normalize ``aminx_extension`` to ``extension`` and validate vocabulary."""
    val = str(raw).strip()
    if val == "aminx_extension":
        return "extension"
    if val not in EQUIVALENCES:
        raise ValueError(f"Invalid equivalence {raw!r}; expected one of {sorted(EQUIVALENCES)}")
    return val


@dataclass(frozen=True)
class KnobEntry:
    """One extracted or manual reference knob entry (§4.1)."""

    repo: str
    ref: str
    type: str
    default_repr: str | None
    source: str
    line: int
    resolved: bool
    unresolved_reason: str = ""
    slug: str = ""
    dest: str = ""
    class_name: str = ""
    type_comment: str = ""
    help_text: str = ""
    is_manual: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.repo, "KnobEntry.repo")
        _require_nonempty_str(self.ref, "KnobEntry.ref")
        _require_nonempty_str(self.type, "KnobEntry.type")
        if self.default_repr is not None and not isinstance(self.default_repr, str):
            raise ValueError(
                f"KnobEntry.default_repr must be str or None, got {type(self.default_repr).__name__}"
            )
        if not isinstance(self.source, str):
            raise ValueError(f"KnobEntry.source must be str, got {type(self.source).__name__}")
        _require_nonneg_int(self.line, "KnobEntry.line")
        if not isinstance(self.resolved, bool):
            raise ValueError(f"KnobEntry.resolved must be bool, got {self.resolved!r}")
        if not isinstance(self.is_manual, bool):
            raise ValueError(f"KnobEntry.is_manual must be bool, got {self.is_manual!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-compatible mapping."""
        return {
            "repo": self.repo,
            "ref": self.ref,
            "type": self.type,
            "default_repr": self.default_repr,
            "source": self.source,
            "line": self.line,
            "resolved": self.resolved,
            "unresolved_reason": self.unresolved_reason,
            "slug": self.slug,
            "dest": self.dest,
            "class_name": self.class_name,
            "type_comment": self.type_comment,
            "help_text": self.help_text,
            "is_manual": self.is_manual,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> KnobEntry:
        """Deserialize from a mapping."""
        default_repr = data.get("default_repr")
        return cls(
            repo=str(data["repo"]),
            ref=str(data["ref"]),
            type=str(data["type"]),
            default_repr=None if default_repr is None else str(default_repr),
            source=str(data.get("source", "")),
            line=int(data.get("line", 0)),
            resolved=bool(data["resolved"]),
            unresolved_reason=str(data.get("unresolved_reason", "")),
            slug=str(data.get("slug", "")),
            dest=str(data.get("dest", "")),
            class_name=str(data.get("class_name", "")),
            type_comment=str(data.get("type_comment", "")),
            help_text=str(data.get("help_text", "")),
            is_manual=bool(data.get("is_manual", False)),
        )


@dataclass(frozen=True)
class ReferenceSurface:
    """Canonical ``reference_surface.json`` representation (§4.1)."""

    commits: dict[str, str]
    knobs: tuple[KnobEntry, ...]
    extractor: str = "python_ast"
    extractor_sha256: str = ""
    schema_version: str = "1.0.0"
    unresolved: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.commits, Mapping):
            raise ValueError("ReferenceSurface.commits must be a mapping")
        sorted_commits = {str(k): str(v) for k, v in sorted(self.commits.items())}
        object.__setattr__(self, "commits", sorted_commits)

        sorted_knobs = tuple(sorted(self.knobs, key=lambda k: (k.repo, k.ref)))
        seen_refs: set[str] = set()
        for knob in sorted_knobs:
            if knob.ref in seen_refs:
                raise ValueError(f"Duplicate knob ref in ReferenceSurface: {knob.ref!r}")
            seen_refs.add(knob.ref)
        object.__setattr__(self, "knobs", sorted_knobs)

        sorted_unresolved = tuple(sorted({str(u) for u in self.unresolved}))
        object.__setattr__(self, "unresolved", sorted_unresolved)

        if self.extractor_sha256 and not is_sha256_hex(self.extractor_sha256):
            raise ValueError(
                f"ReferenceSurface.extractor_sha256 must be 64-hex or empty, got {self.extractor_sha256!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-compatible mapping."""
        return {
            "schema_version": self.schema_version,
            "extractor": self.extractor,
            "extractor_sha256": self.extractor_sha256,
            "commits": dict(sorted(self.commits.items())),
            "knobs": [k.to_dict() for k in self.knobs],
            "unresolved": list(self.unresolved),
        }

    def to_canonical_json(self) -> str:
        """Return canonical JSON representation."""
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReferenceSurface:
        """Deserialize from a mapping."""
        raw_commits = data.get("commits", {})
        if not isinstance(raw_commits, Mapping):
            raise ValueError("ReferenceSurface.commits must be a mapping")
        raw_knobs = data.get("knobs", ())
        knobs = tuple(KnobEntry.from_dict(k) for k in raw_knobs)
        raw_unresolved = data.get("unresolved", ())
        return cls(
            schema_version=str(data.get("schema_version", "1.0.0")),
            extractor=str(data.get("extractor", "python_ast")),
            extractor_sha256=str(data.get("extractor_sha256", "")),
            commits={str(k): str(v) for k, v in raw_commits.items()},
            knobs=knobs,
            unresolved=tuple(str(u) for u in raw_unresolved),
        )


@dataclass(frozen=True)
class AliasEntry:
    """One canonical alias-map row (§4.3)."""

    ref: str
    targets: tuple[str, ...] = ()
    equivalence: str = "exclusion"
    reason: str = ""
    parity_test_ids: tuple[str, ...] = ()
    note: str = ""
    upstream: bool = True
    kind: str = "semantics"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.ref, "AliasEntry.ref")
        eq = normalize_equivalence(self.equivalence)
        object.__setattr__(self, "equivalence", eq)
        object.__setattr__(self, "targets", tuple(str(t) for t in self.targets))
        object.__setattr__(self, "parity_test_ids", tuple(str(p) for p in self.parity_test_ids))
        if not isinstance(self.upstream, bool):
            raise ValueError(f"AliasEntry.upstream must be bool, got {self.upstream!r}")
        if self.kind not in ALIAS_KINDS:
            raise ValueError(
                f"Invalid AliasEntry.kind {self.kind!r}; expected one of {sorted(ALIAS_KINDS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-compatible mapping."""
        return {
            "ref": self.ref,
            "targets": list(self.targets),
            "equivalence": self.equivalence,
            "reason": self.reason,
            "parity_test_ids": list(self.parity_test_ids),
            "note": self.note,
            "upstream": self.upstream,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AliasEntry:
        """Deserialize from a mapping (normalizing ``aminx_extension`` -> ``extension``)."""
        return cls(
            ref=str(data["ref"]),
            targets=tuple(str(t) for t in data.get("targets", ())),
            equivalence=normalize_equivalence(str(data.get("equivalence", "exclusion"))),
            reason=str(data.get("reason", "")),
            parity_test_ids=tuple(str(p) for p in data.get("parity_test_ids", ())),
            note=str(data.get("note", "")),
            upstream=bool(data.get("upstream", True)),
            kind=str(data.get("kind", "semantics")),
        )


@dataclass(frozen=True)
class AxisBounds:
    """Shape-class bounds for ``production_shape`` G19 verification (§4.1, §3.15.6)."""

    shapes: dict[str, tuple[int, int]] = field(default_factory=dict)
    padding_bins: tuple[int, ...] = ()
    batch_sizes: tuple[int, ...] = ()
    dataset_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.shapes, Mapping):
            raise ValueError("AxisBounds.shapes must be a mapping of dim -> (min, max)")
        norm_shapes: dict[str, tuple[int, int]] = {}
        for dim in sorted(self.shapes):
            dim_name = _require_nonempty_str(dim, "AxisBounds.shapes key")
            bounds = self.shapes[dim]
            if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
                raise ValueError(
                    f"AxisBounds.shapes[{dim_name!r}] must be a 2-tuple (min, max), got {bounds!r}"
                )
            lo = _require_nonneg_int(bounds[0], f"AxisBounds.shapes[{dim_name!r}][0]")
            hi = _require_nonneg_int(bounds[1], f"AxisBounds.shapes[{dim_name!r}][1]")
            if lo > hi:
                raise ValueError(
                    f"AxisBounds.shapes[{dim_name!r}] has min > max ({lo} > {hi})"
                )
            norm_shapes[dim_name] = (lo, hi)
        object.__setattr__(self, "shapes", norm_shapes)

        norm_bins = tuple(
            sorted(
                {
                    _require_nonneg_int(b, "AxisBounds.padding_bins[]")
                    for b in self.padding_bins
                }
            )
        )
        object.__setattr__(self, "padding_bins", norm_bins)

        norm_batches = tuple(
            sorted(
                {
                    _require_nonneg_int(b, "AxisBounds.batch_sizes[]")
                    for b in self.batch_sizes
                }
            )
        )
        for b in norm_batches:
            if b < 1:
                raise ValueError(f"AxisBounds.batch_sizes must be >= 1, got {b}")
        object.__setattr__(self, "batch_sizes", norm_batches)

        if self.dataset_sha256 and not is_sha256_hex(self.dataset_sha256):
            raise ValueError(
                f"AxisBounds.dataset_sha256 must be 64-hex sha256 or empty, got {self.dataset_sha256!r}"
            )

    def is_populated(self) -> bool:
        """Return True iff at least one shape-class bound or dataset pin is declared."""
        return bool(self.shapes or self.padding_bins or self.batch_sizes or self.dataset_sha256)

    def validate_input_shapes(
        self,
        input_shapes: Mapping[str, Any],
        *,
        dataset_sha256: str = "",
    ) -> list[str]:
        """Return human-readable G19 violation messages if *input_shapes* fall outside bounds."""
        violations: list[str] = []
        if not self.is_populated():
            return ["AxisBounds has no populated shape-class bounds"]

        if self.dataset_sha256:
            if not dataset_sha256:
                violations.append("missing dataset_sha256 required by AxisBounds")
            elif dataset_sha256.lower() != self.dataset_sha256:
                violations.append(
                    f"dataset_sha256 mismatch: expected {self.dataset_sha256}, got {dataset_sha256}"
                )

        for dim, (lo, hi) in self.shapes.items():
            if dim not in input_shapes:
                violations.append(f"missing shape dimension {dim!r} in input_shapes")
                continue
            val = input_shapes[dim]
            if isinstance(val, bool) or not isinstance(val, int):
                violations.append(f"input_shapes[{dim!r}] must be int, got {val!r}")
                continue
            if val < lo or val > hi:
                violations.append(
                    f"input_shapes[{dim!r}]={val} outside bounds [{lo}, {hi}]"
                )

        if self.padding_bins:
            pad_bin = input_shapes.get("padding_bin")
            if pad_bin is None:
                violations.append("missing 'padding_bin' in input_shapes")
            elif isinstance(pad_bin, bool) or not isinstance(pad_bin, int) or pad_bin not in self.padding_bins:
                violations.append(
                    f"padding_bin {pad_bin!r} not in allowed padding_bins {list(self.padding_bins)}"
                )

        if self.batch_sizes:
            batch_size = input_shapes.get("batch_size")
            if batch_size is None:
                violations.append("missing 'batch_size' in input_shapes")
            elif (
                isinstance(batch_size, bool)
                or not isinstance(batch_size, int)
                or batch_size not in self.batch_sizes
            ):
                violations.append(
                    f"batch_size {batch_size!r} not in allowed batch_sizes {list(self.batch_sizes)}"
                )

        return violations

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-compatible mapping."""
        return {
            "shapes": {k: [v[0], v[1]] for k, v in sorted(self.shapes.items())},
            "padding_bins": list(self.padding_bins),
            "batch_sizes": list(self.batch_sizes),
            "dataset_sha256": self.dataset_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AxisBounds:
        """Deserialize from a mapping."""
        raw_shapes = data.get("shapes", {})
        if not isinstance(raw_shapes, Mapping):
            raise ValueError("AxisBounds.shapes must be a mapping")
        shapes = {str(k): (v[0], v[1]) for k, v in raw_shapes.items()}
        return cls(
            shapes=shapes,
            padding_bins=tuple(data.get("padding_bins", ())),
            batch_sizes=tuple(data.get("batch_sizes", ())),
            dataset_sha256=str(data.get("dataset_sha256", "")),
        )


@dataclass(frozen=True)
class AxisEntry:
    """One declared axis entry in the registry (§4.1)."""

    name: str
    kind: str
    values: tuple[Any, ...] = ()
    tier: str = ""
    bounds: AxisBounds | None = None
    judgement_id: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.name, "AxisEntry.name")
        _require_nonempty_str(self.kind, "AxisEntry.kind")
        if self.kind not in AXIS_KINDS:
            raise ValueError(
                f"Invalid AxisEntry.kind {self.kind!r}; expected one of {sorted(AXIS_KINDS)}"
            )
        if self.tier and self.tier not in DATA_TIERS:
            raise ValueError(
                f"Invalid AxisEntry.tier {self.tier!r}; expected empty or one of {sorted(DATA_TIERS)}"
            )
        object.__setattr__(self, "values", tuple(self.values))
        if self.tier == "production_shape" and (
            self.bounds is None or not self.bounds.is_populated()
        ):
            raise ValueError(
                f"AxisEntry {self.name!r} at tier='production_shape' requires populated AxisBounds (G19)"
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical JSON-compatible mapping."""
        return {
            "name": self.name,
            "kind": self.kind,
            "values": list(self.values),
            "tier": self.tier,
            "bounds": self.bounds.to_dict() if self.bounds is not None else None,
            "judgement_id": self.judgement_id,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AxisEntry:
        """Deserialize from a mapping."""
        raw_bounds = data.get("bounds")
        bounds = AxisBounds.from_dict(raw_bounds) if isinstance(raw_bounds, Mapping) else None
        return cls(
            name=str(data["name"]),
            kind=str(data["kind"]),
            values=tuple(data.get("values", ())),
            tier=str(data.get("tier", "")),
            bounds=bounds,
            judgement_id=str(data.get("judgement_id", "")),
            note=str(data.get("note", "")),
        )


def canonicalize_alias_map(
    alias_map: Sequence[AliasEntry | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Convert *alias_map* rows into a deterministically sorted canonical JSON-ready list."""
    entries: list[AliasEntry] = [
        item if isinstance(item, AliasEntry) else AliasEntry.from_dict(item)
        for item in alias_map
    ]
    entries.sort(key=lambda e: e.ref)
    seen: set[str] = set()
    for entry in entries:
        if entry.ref in seen:
            raise ValueError(f"Duplicate alias_map ref: {entry.ref!r}")
        seen.add(entry.ref)
    return [e.to_dict() for e in entries]


def canonicalize_axes(
    axes: Sequence[AxisEntry | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Convert *axes* entries into a deterministically sorted canonical JSON-ready list."""
    entries: list[AxisEntry] = [
        item if isinstance(item, AxisEntry) else AxisEntry.from_dict(item)
        for item in axes
    ]
    entries.sort(key=lambda e: (e.name, e.tier, e.kind))
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        key = (entry.name, entry.tier)
        if key in seen:
            raise ValueError(f"Duplicate AxisEntry (name, tier): {key!r}")
        seen.add(key)
    return [e.to_dict() for e in entries]


def compute_registry_id(
    surface: ReferenceSurface | Mapping[str, Any],
    alias_map: Sequence[AliasEntry | Mapping[str, Any]] = (),
    axes: Sequence[AxisEntry | Mapping[str, Any]] = (),
) -> str:
    """Compute canonical ``registry_id = sha256(canonical(surface) || canonical(alias_map) || canonical(axes))`` (§4.2).

    Independent of timestamps, store paths, and Python list/tuple representation.
    """
    norm_surface = (
        surface if isinstance(surface, ReferenceSurface) else ReferenceSurface.from_dict(surface)
    )
    surface_json = norm_surface.to_canonical_json()
    alias_json = canonical_json(canonicalize_alias_map(alias_map))
    axes_json = canonical_json(canonicalize_axes(axes))
    payload = f"{surface_json}\n{alias_json}\n{axes_json}".encode()
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class RegistrySnapshot:
    """Complete immutable registry snapshot stored under ``<store>/registries/<registry_id>/``."""

    registry_id: str
    surface: ReferenceSurface
    alias_map: tuple[AliasEntry, ...] = ()
    axes: tuple[AxisEntry, ...] = ()
    family: str = ""
    schema_version: str = "1.0.0"
    created_at: str = ""

    def __post_init__(self) -> None:
        norm_alias = tuple(sorted(self.alias_map, key=lambda e: e.ref))
        norm_axes = tuple(sorted(self.axes, key=lambda e: (e.name, e.tier, e.kind)))
        object.__setattr__(self, "alias_map", norm_alias)
        object.__setattr__(self, "axes", norm_axes)
        expected = compute_registry_id(self.surface, norm_alias, norm_axes)
        if not is_sha256_hex(self.registry_id):
            raise ValueError(f"RegistrySnapshot.registry_id must be 64-hex, got {self.registry_id!r}")
        if self.registry_id != expected:
            raise ValueError(
                f"RegistrySnapshot.registry_id mismatch: got {self.registry_id}, expected {expected}"
            )

    @classmethod
    def build(
        cls,
        surface: ReferenceSurface,
        alias_map: Sequence[AliasEntry | Mapping[str, Any]] = (),
        axes: Sequence[AxisEntry | Mapping[str, Any]] = (),
        *,
        family: str = "",
        created_at: str = "",
    ) -> RegistrySnapshot:
        """Construct a :class:`RegistrySnapshot` computing ``registry_id`` canonically."""
        norm_alias = tuple(
            e if isinstance(e, AliasEntry) else AliasEntry.from_dict(e) for e in alias_map
        )
        norm_axes = tuple(
            e if isinstance(e, AxisEntry) else AxisEntry.from_dict(e) for e in axes
        )
        reg_id = compute_registry_id(surface, norm_alias, norm_axes)
        return cls(
            registry_id=reg_id,
            surface=surface,
            alias_map=norm_alias,
            axes=norm_axes,
            family=family,
            created_at=created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize full snapshot for display/export."""
        return {
            "schema_version": self.schema_version,
            "registry_id": self.registry_id,
            "family": self.family,
            "created_at": self.created_at,
            "surface": self.surface.to_dict(),
            "alias_map": canonicalize_alias_map(self.alias_map),
            "axes": canonicalize_axes(self.axes),
        }


@dataclass(frozen=True)
class DriftRecord:
    """Immutable drift-check record persisted at ``<store>/drifts/<drift_run_id>.json`` (§4.4)."""

    drift_run_id: str
    registry_id: str
    status: str
    status_detail: str
    n_added: int = 0
    n_removed: int = 0
    n_changed: int = 0
    reason: str = ""
    added_refs: tuple[str, ...] = ()
    removed_refs: tuple[str, ...] = ()
    changed_refs: tuple[str, ...] = ()
    pinned_commits: dict[str, str] = field(default_factory=dict)
    checked_commits: dict[str, str] = field(default_factory=dict)
    bth_run_id: str = ""
    host: str = ""
    timestamp: str = ""
    extractor_sha256: str = ""
    schema_version: str = "1.0.0"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.drift_run_id, "DriftRecord.drift_run_id")
        if not is_sha256_hex(self.registry_id):
            raise ValueError(f"DriftRecord.registry_id must be 64-hex, got {self.registry_id!r}")
        if self.status not in VALID_DRIFT_STATUSES:
            raise ValueError(
                f"Invalid DriftRecord.status {self.status!r}; expected one of {sorted(VALID_DRIFT_STATUSES)}"
            )
        _require_nonempty_str(self.status_detail, "DriftRecord.status_detail")
        _require_nonneg_int(self.n_added, "DriftRecord.n_added")
        _require_nonneg_int(self.n_removed, "DriftRecord.n_removed")
        _require_nonneg_int(self.n_changed, "DriftRecord.n_changed")
        object.__setattr__(self, "added_refs", tuple(sorted(self.added_refs)))
        object.__setattr__(self, "removed_refs", tuple(sorted(self.removed_refs)))
        object.__setattr__(self, "changed_refs", tuple(sorted(self.changed_refs)))
        object.__setattr__(
            self, "pinned_commits", {str(k): str(v) for k, v in sorted(self.pinned_commits.items())}
        )
        object.__setattr__(
            self, "checked_commits", {str(k): str(v) for k, v in sorted(self.checked_commits.items())}
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "drift_run_id": self.drift_run_id,
            "registry_id": self.registry_id,
            "status": self.status,
            "status_detail": self.status_detail,
            "n_added": self.n_added,
            "n_removed": self.n_removed,
            "n_changed": self.n_changed,
            "reason": self.reason,
            "added_refs": list(self.added_refs),
            "removed_refs": list(self.removed_refs),
            "changed_refs": list(self.changed_refs),
            "pinned_commits": dict(self.pinned_commits),
            "checked_commits": dict(self.checked_commits),
            "bth_run_id": self.bth_run_id,
            "host": self.host,
            "timestamp": self.timestamp,
            "extractor_sha256": self.extractor_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftRecord:
        """Deserialize from a mapping."""
        return cls(
            schema_version=str(data.get("schema_version", "1.0.0")),
            drift_run_id=str(data["drift_run_id"]),
            registry_id=str(data["registry_id"]),
            status=str(data["status"]),
            status_detail=str(data["status_detail"]),
            n_added=int(data.get("n_added", 0)),
            n_removed=int(data.get("n_removed", 0)),
            n_changed=int(data.get("n_changed", 0)),
            reason=str(data.get("reason", "")),
            added_refs=tuple(str(r) for r in data.get("added_refs", ())),
            removed_refs=tuple(str(r) for r in data.get("removed_refs", ())),
            changed_refs=tuple(str(r) for r in data.get("changed_refs", ())),
            pinned_commits={
                str(k): str(v) for k, v in dict(data.get("pinned_commits", {})).items()
            },
            checked_commits={
                str(k): str(v) for k, v in dict(data.get("checked_commits", {})).items()
            },
            bth_run_id=str(data.get("bth_run_id", "")),
            host=str(data.get("host", "")),
            timestamp=str(data.get("timestamp", "")),
            extractor_sha256=str(data.get("extractor_sha256", "")),
        )
