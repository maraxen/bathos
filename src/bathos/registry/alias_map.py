"""Alias map v1 loader, bijection/evidence/safeguard lints, and refusal waivers (spec §4.3, §3.10, WP10b)."""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.parity.schema import canonical_json
from bathos.registry.aminx_adapter import AMINO_FAMILY_SPECS, normalize_family_name
from bathos.registry.models import (
    ALIAS_KINDS,
    EQUIVALENCES,
    AliasEntry,
    ReferenceSurface,
    canonicalize_alias_map,
    normalize_equivalence,
)

EXCLUSION_REASONS = frozenset(
    {
        "io_only",
        "device",
        "checkpoint_derived",
        "visualization",
        "training_only",
        "internal",
        "no_op",
        "duplicate",
    }
)

SEMANTICS_TEST_PREFIX = "test_knob_semantics_"
INERT_TEST_PREFIX = "test_knob_inert_"


class AliasMapLintError(ValueError):
    """Raised when strict alias-map linting fails."""


@dataclass(frozen=True)
class AliasLintIssue:
    """One structured lint diagnostic for an alias-map row or surface bijection."""

    code: str
    ref: str
    message: str
    severity: str = "error"

    def to_dict(self) -> dict[str, str]:
        """Serialize to JSON-compatible dict."""
        return {
            "code": self.code,
            "ref": self.ref,
            "message": self.message,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class RefusalWaiver:
    """Waiver emitted for a ``kind = 'refused'`` knob backed by a passing proving test (§3.10, §4.3)."""

    ref: str
    targets: tuple[str, ...]
    cell_selector: str
    reason_code: str = "refused_by_design"
    label: str = "refused by design"
    reason_text: str = ""
    parity_test_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ref": self.ref,
            "targets": list(self.targets),
            "cell_selector": self.cell_selector,
            "reason_code": self.reason_code,
            "label": self.label,
            "reason_text": self.reason_text,
            "parity_test_ids": list(self.parity_test_ids),
        }


@dataclass(frozen=True)
class AliasLintResult:
    """Complete outcome of :func:`lint_alias_map`."""

    ok: bool
    issues: tuple[AliasLintIssue, ...]
    counts: dict[str, int]
    waivers: tuple[RefusalWaiver, ...]
    not_covered: tuple[str, ...]
    missing_upstream_refs: tuple[str, ...] = ()
    unexpected_upstream_refs: tuple[str, ...] = ()
    shadowed_non_upstream_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ok": self.ok,
            "issues": [issue.to_dict() for issue in self.issues],
            "counts": dict(self.counts),
            "waivers": [w.to_dict() for w in self.waivers],
            "not_covered": list(self.not_covered),
            "missing_upstream_refs": list(self.missing_upstream_refs),
            "unexpected_upstream_refs": list(self.unexpected_upstream_refs),
            "shadowed_non_upstream_refs": list(self.shadowed_non_upstream_refs),
        }


def is_valid_exclusion_reason(
    reason: str,
    *,
    deferred_ids: AbstractSet[str] | None = None,
) -> bool:
    """Return True iff *reason* is in :data:`EXCLUSION_REASONS` or a valid ``deferred:<id>``."""
    val = str(reason).strip()
    if val in EXCLUSION_REASONS:
        return True
    if val.startswith("deferred:"):
        deferred_id = val[len("deferred:") :].strip()
        if not deferred_id:
            return False
        if deferred_ids is not None:
            return deferred_id in deferred_ids
        return True
    return False


def load_not_plumbed_allowlist(path: Path | str) -> frozenset[str]:
    """Load ``not_plumbed`` field names from a TOML or JSON allowlist file."""
    resolved = Path(path).resolve()
    text = resolved.read_text(encoding="utf-8")
    raw = json.loads(text) if resolved.suffix.lower() == ".json" else tomllib.loads(text)

    if isinstance(raw, list):
        return frozenset(str(x) for x in raw if str(x).strip())
    if not isinstance(raw, Mapping):
        raise ValueError(f"{resolved}: allowlist must be a mapping or list")
    if "not_plumbed" in raw and isinstance(raw["not_plumbed"], list):
        return frozenset(str(x) for x in raw["not_plumbed"] if str(x).strip())

    entries = raw.get("entries", [])
    if not isinstance(entries, list):
        raise ValueError(f"{resolved}: 'entries' must be an array of tables")
    fields: set[str] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValueError(f"{resolved}: entries[{idx}] must be a table")
        reason = str(entry.get("reason", "not_plumbed")).strip()
        if reason != "not_plumbed":
            continue
        field_name = str(entry.get("field", "")).strip()
        if not field_name:
            raise ValueError(f"{resolved}: entries[{idx}] missing non-empty 'field'")
        fields.add(field_name)
    return frozenset(fields)


def load_deferred_ids(path: Path | str) -> frozenset[str]:
    """Load valid ``deferred:<id>`` identifiers from a newline-delimited text, TOML, or JSON file."""
    resolved = Path(path).resolve()
    text = resolved.read_text(encoding="utf-8")
    suffix = resolved.suffix.lower()
    if suffix == ".json":
        raw = json.loads(text)
        items = raw.get("deferred_ids", raw) if isinstance(raw, Mapping) else raw
        if not isinstance(items, list):
            raise ValueError(f"{resolved}: expected JSON list of deferred IDs")
        return frozenset(str(x).strip() for x in items if str(x).strip())
    if suffix == ".toml":
        raw = tomllib.loads(text)
        items = raw.get("deferred_ids", [])
        if not isinstance(items, list):
            raise ValueError(f"{resolved}: expected TOML list 'deferred_ids'")
        return frozenset(str(x).strip() for x in items if str(x).strip())
    ids = {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    return frozenset(ids)


def _validate_raw_row(raw: Any, *, idx: int, source_label: str) -> AliasEntry:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{source_label}: row[{idx}] must be a table/object")
    ref = raw.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"{source_label}: row[{idx}] missing non-empty 'ref'")
    if "equivalence" not in raw or not isinstance(raw["equivalence"], str):
        raise ValueError(f"{source_label}: row[{idx}] ({ref}) missing string 'equivalence'")
    eq = normalize_equivalence(raw["equivalence"])

    raw_targets = raw.get("targets", ())
    if not isinstance(raw_targets, (list, tuple)) or any(
        not isinstance(t, str) or not t.strip() for t in raw_targets
    ):
        raise ValueError(f"{source_label}: row[{idx}] ({ref}) 'targets' must be a list of strings")

    raw_tests = raw.get("parity_test_ids", ())
    if not isinstance(raw_tests, (list, tuple)) or any(
        not isinstance(p, str) or not p.strip() for p in raw_tests
    ):
        raise ValueError(
            f"{source_label}: row[{idx}] ({ref}) 'parity_test_ids' must be a list of strings"
        )

    upstream = raw.get("upstream", True)
    if not isinstance(upstream, bool):
        raise ValueError(f"{source_label}: row[{idx}] ({ref}) 'upstream' must be a bool")

    kind = raw.get("kind", "semantics")
    if not isinstance(kind, str) or kind not in ALIAS_KINDS:
        raise ValueError(
            f"{source_label}: row[{idx}] ({ref}) invalid kind {kind!r}; expected one of {sorted(ALIAS_KINDS)}"
        )

    note = raw.get("note", "")
    if not isinstance(note, str):
        raise ValueError(f"{source_label}: row[{idx}] ({ref}) 'note' must be a string")

    reason = raw.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError(f"{source_label}: row[{idx}] ({ref}) 'reason' must be a string")

    return AliasEntry(
        ref=ref,
        targets=tuple(t for t in raw_targets),
        equivalence=eq,
        reason=reason,
        parity_test_ids=tuple(p for p in raw_tests),
        note=note,
        upstream=upstream,
        kind=kind,
    )


def _parse_rows_payload(
    raw: Any,
    *,
    source_label: str,
    family: str | None = None,
    upstream_refs: AbstractSet[str] | None = None,
) -> tuple[AliasEntry, ...]:
    if isinstance(raw, Mapping):
        if "row" in raw:
            raw_rows = raw["row"]
        elif "alias_map" in raw:
            raw_rows = raw["alias_map"]
        else:
            raw_rows = []
    elif isinstance(raw, list):
        raw_rows = raw
    else:
        raise ValueError(f"{source_label}: expected mapping with [[row]] or list")

    if not isinstance(raw_rows, list):
        raise ValueError(f"{source_label}: 'row' must be an array of tables")

    target_family = normalize_family_name(family) if family else None
    spec = AMINO_FAMILY_SPECS.get(target_family) if target_family else None

    entries: list[AliasEntry] = []
    seen_refs: set[str] = set()
    for idx, row in enumerate(raw_rows):
        entry = _validate_raw_row(row, idx=idx, source_label=source_label)
        if entry.ref in seen_refs:
            raise ValueError(f"{source_label}: duplicate alias ref {entry.ref!r}")
        seen_refs.add(entry.ref)

        if target_family is not None:
            if spec is not None:
                if entry.upstream:
                    if upstream_refs is not None:
                        if entry.ref not in upstream_refs:
                            continue
                    elif not entry.ref.startswith(spec.ref_prefixes):
                        continue
                elif not entry.ref.startswith(spec.extension_prefixes):
                    continue
            elif entry.upstream and upstream_refs is not None and entry.ref not in upstream_refs:
                continue
        elif upstream_refs is not None and entry.upstream and entry.ref not in upstream_refs:
            continue

        entries.append(entry)

    entries.sort(key=lambda e: e.ref)
    return tuple(entries)


def parse_alias_map_toml(
    text: str,
    *,
    family: str | None = None,
    upstream_refs: AbstractSet[str] | None = None,
    source_label: str = "<string>",
) -> tuple[AliasEntry, ...]:
    """Parse TOML v1 alias-map text structurally (preserving empty notes per D5)."""
    data = tomllib.loads(text)
    return _parse_rows_payload(
        data,
        source_label=source_label,
        family=family,
        upstream_refs=upstream_refs,
    )


def load_alias_map(
    path: Path | str,
    *,
    family: str | None = None,
    upstream_refs: AbstractSet[str] | None = None,
) -> tuple[AliasEntry, ...]:
    """Load a TOML v1 or JSON alias map without policy linting (D5)."""
    resolved = Path(path).resolve()
    text = resolved.read_text(encoding="utf-8")
    if resolved.suffix.lower() == ".json":
        raw = json.loads(text)
        return _parse_rows_payload(
            raw,
            source_label=str(resolved),
            family=family,
            upstream_refs=upstream_refs,
        )
    return parse_alias_map_toml(
        text,
        family=family,
        upstream_refs=upstream_refs,
        source_label=str(resolved),
    )


def alias_map_sha256(entries: Sequence[AliasEntry | Mapping[str, Any]]) -> str:
    """Return canonical SHA-256 hex digest of *entries*."""
    canonical = canonical_json(canonicalize_alias_map(entries))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _test_func_name(nodeid: str) -> str:
    return nodeid.rsplit("::", 1)[-1].split("[", 1)[0]


def _outcome_passed(
    proving_outcomes: Mapping[str, bool] | AbstractSet[str],
    nodeid: str,
) -> bool:
    if isinstance(proving_outcomes, Mapping):
        return bool(proving_outcomes.get(nodeid, False))
    return nodeid in proving_outcomes


def _resolve_surface_refs(
    surface: ReferenceSurface | AbstractSet[str] | Sequence[str] | None,
    surface_refs: AbstractSet[str] | None,
) -> frozenset[str] | None:
    if surface is not None and surface_refs is not None:
        raise ValueError("Pass either 'surface' or 'surface_refs', not both")
    if surface is None and surface_refs is None:
        return None
    if surface_refs is not None:
        return frozenset(str(r) for r in surface_refs)
    if surface is None:
        return None
    if isinstance(surface, ReferenceSurface):
        return frozenset(k.ref for k in surface.knobs)
    return frozenset(str(r) for r in surface)


def _lint_exclusion_row(
    entry: AliasEntry,
    *,
    deferred_ids: AbstractSet[str] | None,
    issues: list[AliasLintIssue],
) -> None:
    if not entry.upstream:
        issues.append(
            AliasLintIssue(
                "EXCLUSION_NON_UPSTREAM",
                entry.ref,
                f"exclusion row {entry.ref!r} must have upstream=true",
            )
        )
    if entry.kind != "semantics":
        issues.append(
            AliasLintIssue(
                "EXCLUSION_INVALID_KIND",
                entry.ref,
                f"exclusion row {entry.ref!r} must have kind='semantics', got {entry.kind!r}",
            )
        )
    if entry.targets:
        issues.append(
            AliasLintIssue(
                "EXCLUSION_HAS_TARGETS",
                entry.ref,
                f"exclusion row {entry.ref!r} must have empty targets, got {list(entry.targets)!r}",
            )
        )
    if entry.parity_test_ids:
        issues.append(
            AliasLintIssue(
                "EXCLUSION_HAS_TESTS",
                entry.ref,
                f"exclusion row {entry.ref!r} must have empty parity_test_ids",
            )
        )
    if not is_valid_exclusion_reason(entry.reason, deferred_ids=deferred_ids):
        issues.append(
            AliasLintIssue(
                "INVALID_EXCLUSION_REASON",
                entry.ref,
                f"exclusion row {entry.ref!r} has invalid reason {entry.reason!r}",
            )
        )


def _lint_inert_row(
    entry: AliasEntry,
    *,
    not_plumbed: AbstractSet[str] | None,
    allowlist_scoped_targets: AbstractSet[str] | None,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None,
    enforce_inert_prefix: bool,
    issues: list[AliasLintIssue],
) -> None:
    if not entry.parity_test_ids:
        issues.append(
            AliasLintIssue(
                "INERT_MISSING_PROVING_TEST",
                entry.ref,
                f"inert row {entry.ref!r} must name at least one proving test in parity_test_ids",
            )
        )
    else:
        for nodeid in entry.parity_test_ids:
            fn_name = _test_func_name(nodeid)
            if fn_name.startswith(SEMANTICS_TEST_PREFIX):
                issues.append(
                    AliasLintIssue(
                        "INERT_WITH_SEMANTICS_TEST",
                        entry.ref,
                        f"inert row {entry.ref!r} names semantics test {nodeid!r}; must prove inertness",
                    )
                )
            elif enforce_inert_prefix and not (
                fn_name.startswith(INERT_TEST_PREFIX) or fn_name.startswith("test_inert_")
            ):
                issues.append(
                    AliasLintIssue(
                        "INERT_INVALID_TEST_PREFIX",
                        entry.ref,
                        f"inert row {entry.ref!r} proving test {nodeid!r} must start with "
                        f"{INERT_TEST_PREFIX!r} or 'test_inert_'",
                    )
                )

    scoped_targets = [
        t
        for t in entry.targets
        if allowlist_scoped_targets is None or t in allowlist_scoped_targets
    ]
    if scoped_targets:
        if not_plumbed is None:
            issues.append(
                AliasLintIssue(
                    "INERT_ALLOWLIST_REQUIRED",
                    entry.ref,
                    f"inert row {entry.ref!r} targets {scoped_targets!r} require a not_plumbed allowlist",
                )
            )
        else:
            missing_allow = [t for t in scoped_targets if t not in not_plumbed]
            if missing_allow:
                issues.append(
                    AliasLintIssue(
                        "INERT_NOT_IN_ALLOWLIST",
                        entry.ref,
                        f"inert row {entry.ref!r} target(s) {missing_allow!r} are not listed as not_plumbed",
                    )
                )

    if proving_outcomes is not None and entry.parity_test_ids:
        failed = [
            nid for nid in entry.parity_test_ids if not _outcome_passed(proving_outcomes, nid)
        ]
        if failed:
            issues.append(
                AliasLintIssue(
                    "INERT_PROVING_TEST_FAILED",
                    entry.ref,
                    f"inert row {entry.ref!r} proving test(s) did not pass: {failed!r}",
                )
            )


def _lint_refused_row(
    entry: AliasEntry,
    *,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None,
    issues: list[AliasLintIssue],
    waivers: list[RefusalWaiver],
    not_covered: list[str],
) -> None:
    has_semantics_test = False
    for nodeid in entry.parity_test_ids:
        if _test_func_name(nodeid).startswith(SEMANTICS_TEST_PREFIX):
            has_semantics_test = True
            issues.append(
                AliasLintIssue(
                    "REFUSED_WITH_SEMANTICS_TEST",
                    entry.ref,
                    f"refused row {entry.ref!r} must not name semantics test {nodeid!r}",
                )
            )

    if not entry.parity_test_ids:
        not_covered.append(entry.ref)
        return

    if proving_outcomes is not None:
        failed = [
            nid for nid in entry.parity_test_ids if not _outcome_passed(proving_outcomes, nid)
        ]
        if failed:
            issues.append(
                AliasLintIssue(
                    "REFUSED_PROVING_TEST_FAILED",
                    entry.ref,
                    f"refused row {entry.ref!r} proving test(s) did not pass: {failed!r}",
                )
            )
            not_covered.append(entry.ref)
            return

    if has_semantics_test:
        not_covered.append(entry.ref)
        return

    selector = entry.targets[0] if entry.targets else entry.ref
    waivers.append(
        RefusalWaiver(
            ref=entry.ref,
            targets=entry.targets,
            cell_selector=selector,
            reason_code="refused_by_design",
            label="refused by design",
            reason_text=entry.note,
            parity_test_ids=entry.parity_test_ids,
        )
    )


def lint_alias_map(
    entries: Sequence[AliasEntry | Mapping[str, Any]],
    *,
    surface: ReferenceSurface | AbstractSet[str] | Sequence[str] | None = None,
    surface_refs: AbstractSet[str] | None = None,
    expected_targets: AbstractSet[str] | None = None,
    not_plumbed: AbstractSet[str] | None = None,
    allowlist_scoped_targets: AbstractSet[str] | None = None,
    deferred_ids: AbstractSet[str] | None = None,
    extension_prefix: str | None = None,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None = None,
    require_notes: bool = True,
    require_tests: bool = True,
    enforce_inert_prefix: bool = True,
) -> AliasLintResult:
    """Strictly validate alias-map bijection, evidence, inert safeguards, and refusal waivers."""
    issues: list[AliasLintIssue] = []
    waivers: list[RefusalWaiver] = []
    not_covered: list[str] = []

    parsed: list[AliasEntry] = []
    seen_refs: set[str] = set()
    for idx, item in enumerate(entries):
        entry = item if isinstance(item, AliasEntry) else _validate_raw_row(
            item, idx=idx, source_label="alias_map"
        )
        if entry.ref in seen_refs:
            issues.append(
                AliasLintIssue(
                    "DUPLICATE_REF",
                    entry.ref,
                    f"duplicate alias_map ref {entry.ref!r}",
                )
            )
            continue
        seen_refs.add(entry.ref)
        parsed.append(entry)

    resolved_surface_refs = _resolve_surface_refs(surface, surface_refs)
    missing_upstream: tuple[str, ...] = ()
    unexpected_upstream: tuple[str, ...] = ()
    shadowed_non_upstream: tuple[str, ...] = ()

    if resolved_surface_refs is not None:
        upstream_alias_refs = {e.ref for e in parsed if e.upstream}
        non_upstream_alias_refs = {e.ref for e in parsed if not e.upstream}
        missing_upstream = tuple(sorted(resolved_surface_refs - upstream_alias_refs))
        unexpected_upstream = tuple(sorted(upstream_alias_refs - resolved_surface_refs))
        shadowed_non_upstream = tuple(sorted(non_upstream_alias_refs & resolved_surface_refs))

        for ref in missing_upstream:
            issues.append(
                AliasLintIssue(
                    "BIJECTION_MISSING_UPSTREAM",
                    ref,
                    f"surface knob {ref!r} has no upstream=true row in alias_map",
                )
            )
        for ref in unexpected_upstream:
            issues.append(
                AliasLintIssue(
                    "BIJECTION_UNEXPECTED_UPSTREAM",
                    ref,
                    f"alias_map upstream=true row {ref!r} is absent from extracted surface",
                )
            )
        for ref in shadowed_non_upstream:
            issues.append(
                AliasLintIssue(
                    "SHADOWED_NON_UPSTREAM",
                    ref,
                    f"upstream=false row {ref!r} collides with extracted surface knob",
                )
            )

    eq_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()

    for entry in parsed:
        eq_counts[entry.equivalence] += 1
        kind_counts[entry.kind] += 1

        if require_notes and not entry.note.strip():
            issues.append(
                AliasLintIssue(
                    "EMPTY_NOTE",
                    entry.ref,
                    f"row {entry.ref!r} has empty note (evidence required)",
                )
            )

        if not entry.upstream and extension_prefix and not entry.ref.startswith(extension_prefix):
            issues.append(
                AliasLintIssue(
                    "MISNAMED_EXTENSION",
                    entry.ref,
                    f"upstream=false row {entry.ref!r} must start with {extension_prefix!r}",
                )
            )

        if entry.equivalence == "exclusion":
            _lint_exclusion_row(entry, deferred_ids=deferred_ids, issues=issues)
            continue

        if entry.equivalence == "extension" and entry.upstream:
            issues.append(
                AliasLintIssue(
                    "EXTENSION_MUST_BE_UPSTREAM_FALSE",
                    entry.ref,
                    f"extension row {entry.ref!r} must have upstream=false",
                )
            )
        elif entry.equivalence in {"identical", "semantic", "divergence"} and not entry.upstream:
            issues.append(
                AliasLintIssue(
                    "UPSTREAM_EQUIVALENCE_MISMATCH",
                    entry.ref,
                    f"upstream=false row {entry.ref!r} must use equivalence='extension', got {entry.equivalence!r}",
                )
            )

        if entry.kind in {"semantics", "inert"} and not entry.targets:
            issues.append(
                AliasLintIssue(
                    "MISSING_TARGETS",
                    entry.ref,
                    f"non-exclusion row {entry.ref!r} (kind={entry.kind!r}) requires non-empty targets",
                )
            )

        if expected_targets is not None:
            unknown = [t for t in entry.targets if t not in expected_targets]
            if unknown:
                issues.append(
                    AliasLintIssue(
                        "UNKNOWN_TARGET",
                        entry.ref,
                        f"row {entry.ref!r} names unknown target(s): {unknown!r}",
                    )
                )

        if entry.kind == "semantics":
            if require_tests and not entry.parity_test_ids:
                issues.append(
                    AliasLintIssue(
                        "MISSING_PARITY_TEST_IDS",
                        entry.ref,
                        f"live semantics row {entry.ref!r} requires non-empty parity_test_ids",
                    )
                )
        elif entry.kind == "inert":
            _lint_inert_row(
                entry,
                not_plumbed=not_plumbed,
                allowlist_scoped_targets=allowlist_scoped_targets,
                proving_outcomes=proving_outcomes,
                enforce_inert_prefix=enforce_inert_prefix,
                issues=issues,
            )
        elif entry.kind == "refused":
            _lint_refused_row(
                entry,
                proving_outcomes=proving_outcomes,
                issues=issues,
                waivers=waivers,
                not_covered=not_covered,
            )

    counts: dict[str, int] = {
        "total": len(parsed),
        "upstream": sum(1 for e in parsed if e.upstream),
        "non_upstream": sum(1 for e in parsed if not e.upstream),
        "waivers": len(waivers),
        "not_covered": len(not_covered),
        "errors": sum(1 for i in issues if i.severity == "error"),
    }
    for eq in sorted(EQUIVALENCES):
        counts[f"eq_{eq}"] = eq_counts.get(eq, 0)
    for kd in sorted(ALIAS_KINDS):
        counts[f"kind_{kd}"] = kind_counts.get(kd, 0)

    ok = counts["errors"] == 0
    return AliasLintResult(
        ok=ok,
        issues=tuple(issues),
        counts=counts,
        waivers=tuple(sorted(waivers, key=lambda w: w.ref)),
        not_covered=tuple(sorted(not_covered)),
        missing_upstream_refs=missing_upstream,
        unexpected_upstream_refs=unexpected_upstream,
        shadowed_non_upstream_refs=shadowed_non_upstream,
    )
