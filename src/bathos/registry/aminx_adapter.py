"""Read-only adapter for ``aminx`` ``reference_surfaces.py`` and ``alias_map.toml`` (spec §4.5, WP10a).

Never imports or executes ``reference_surfaces.py`` as Python code; parses it purely
via :mod:`ast` and line comments, and parses ``alias_map.toml`` via :mod:`tomllib`.
Normalizes ``aminx_extension`` -> ``extension`` and preserves ``upstream = false``
and empty ``note = ""`` without linting (D5 separation of load vs lint).
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    KnobEntry,
    ReferenceSurface,
    RegistrySnapshot,
    normalize_equivalence,
)

_MANUAL_BEGIN = "# MANUAL (not AST-derivable)"
_MANUAL_END = "# END MANUAL"
_SOURCE_LOC_RE = re.compile(r"([A-Za-z0-9_./-]+\.(?:py|ya?ml)):(\d+)(?:-\d+)?")
_HEX40_RE = re.compile(r"\b([0-9a-f]{40})\b")


@dataclass(frozen=True)
class AminxFamilySpec:
    """Mapping rules for one upstream family in aminx knob-gate fixtures."""

    family: str
    ref_prefixes: tuple[str, ...]
    extension_prefixes: tuple[str, ...]
    commit_const: str = ""


AMINO_FAMILY_SPECS: dict[str, AminxFamilySpec] = {
    "potts": AminxFamilySpec(
        family="potts",
        ref_prefixes=("potts_", "pottsmpnn_"),
        extension_prefixes=(
            "__aminx_only__potts_",
            "__aminx_only__emit_",
            "__aminx_only__protonation_",
            "__aminx_only__variants_",
            "__aminx_only__abmpnn",
            "__aminx_only__hypermpnn",
            "__aminx_only__cyclicmpnn",
            "__aminx_only__cyclic_offsets",
        ),
        commit_const="POTTSMPNN_COMMIT",
    ),
    "laser": AminxFamilySpec(
        family="laser",
        ref_prefixes=("laser_",),
        extension_prefixes=("__aminx_only__laser_",),
        commit_const="LASERMPNN_COMMIT",
    ),
    "protonpotts": AminxFamilySpec(
        family="protonpotts",
        ref_prefixes=("protonpotts_",),
        extension_prefixes=("__aminx_only__protonpotts_",),
        commit_const="PROTONPOTTSMPNN_COMMIT",
    ),
    "thermo": AminxFamilySpec(
        family="thermo",
        ref_prefixes=("thermo_",),
        extension_prefixes=("__aminx_only__thermo_",),
        commit_const="THERMOMPNN_COMMIT",
    ),
    "caliby": AminxFamilySpec(
        family="caliby",
        ref_prefixes=("caliby_",),
        extension_prefixes=("__aminx_only__caliby_",),
        commit_const="CALIBY_COMMIT",
    ),
    "antibmpnn": AminxFamilySpec(
        family="antibmpnn",
        ref_prefixes=("antibmpnn_",),
        extension_prefixes=("__aminx_only__antibmpnn_",),
        commit_const="ANTIBMPNN_COMMIT",
    ),
    "fampnn": AminxFamilySpec(
        family="fampnn",
        ref_prefixes=("fampnn_",),
        extension_prefixes=("__aminx_only__fampnn_",),
        commit_const="FAMPNN_COMMIT",
    ),
    "frustra": AminxFamilySpec(
        family="frustra",
        ref_prefixes=("frustra_",),
        extension_prefixes=("__aminx_only__frustra_",),
        commit_const="FRUSTRAMPNN_COMMIT",
    ),
}

_FAMILY_ALIASES: dict[str, str] = {
    "pottsmpnn": "potts",
    "lasermpnn": "laser",
    "protonpottsmpnn": "protonpotts",
    "thermompnn": "thermo",
    "frustrampnn": "frustra",
}


def normalize_family_name(family: str) -> str:
    """Normalize a family/repo selector such as ``frustrampnn`` -> ``frustra``."""
    key = family.strip().lower()
    return _FAMILY_ALIASES.get(key, key)


def _infer_repo_for_ref(ref: str) -> str:
    for spec in AMINO_FAMILY_SPECS.values():
        if ref.startswith(spec.ref_prefixes) or ref.startswith(spec.extension_prefixes):
            return spec.family
    if "__" in ref:
        head = ref.split("__", 1)[0]
        if head in AMINO_FAMILY_SPECS:
            return head
    return "aminx"


def _manual_line_ranges(lines: Sequence[str]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped == _MANUAL_BEGIN and start is None:
            start = idx
        elif stripped == _MANUAL_END and start is not None:
            ranges.append((start, idx))
            start = None
    if start is not None:
        ranges.append((start, len(lines)))
    return ranges


def _is_in_ranges(lineno: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(lo <= lineno <= hi for lo, hi in ranges)


def _extract_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and (in_single or in_double):
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            return line[idx + 1 :].strip()
    return ""


def _parse_comment_metadata(
    comment: str,
    *,
    fallback_source: str,
    fallback_line: int,
) -> tuple[str, int, bool, str, str, str]:
    """Return ``(source, line, resolved, unresolved_reason, type_comment, help_text)``."""
    resolved = True
    unresolved_reason = ""
    if "UNRESOLVED " in comment:
        resolved = False
        unresolved_reason = comment.split("UNRESOLVED ", 1)[1].strip()

    type_comment = ""
    help_text = ""
    parts = [part.strip() for part in comment.split(";") if part.strip()]
    for part in parts:
        if part.startswith("type="):
            type_comment = part[len("type=") :].strip()
        elif part.startswith("help="):
            help_text = part[len("help=") :].strip()

    source = fallback_source
    line = fallback_line
    loc_matches = _SOURCE_LOC_RE.findall(comment)
    if loc_matches:
        source, line_str = loc_matches[-1]
        line = int(line_str)

    return source, line, resolved, unresolved_reason, type_comment, help_text


@dataclass(frozen=True)
class AminxSlice:
    """Loaded (and optionally family-sliced) aminx surface + alias entries."""

    family: str
    surface: ReferenceSurface
    alias_map: tuple[AliasEntry, ...]


def parse_aminx_reference_surfaces(
    surfaces_path: Path,
    *,
    family: str | None = None,
) -> ReferenceSurface:
    """Parse ``reference_surfaces.py`` via pure AST (never importing it)."""
    resolved_path = Path(surfaces_path).resolve()
    text = resolved_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    tree = ast.parse(text, filename=str(resolved_path))
    manual_ranges = _manual_line_ranges(lines)

    constants: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[node.targets[0].id] = node.value.value

    extractor_sha256 = constants.get("EXTRACTOR_SHA256", "")

    commits_by_family: dict[str, str] = {}
    for fam, spec in AMINO_FAMILY_SPECS.items():
        if spec.commit_const and spec.commit_const in constants:
            commits_by_family[fam] = constants[spec.commit_const]

    # Recover commits embedded in class docstrings / preceding manual comments when no constant exists.
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        doc = ast.get_docstring(node) or ""
        first_field_ref = ""
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                first_field_ref = stmt.target.id
                break
        if not first_field_ref:
            continue
        fam = _infer_repo_for_ref(first_field_ref)
        if fam in commits_by_family:
            continue
        match = _HEX40_RE.search(doc)
        if not match:
            # Check comments immediately preceding the class definition.
            start_idx = max(0, node.lineno - 10)
            header = "\n".join(lines[start_idx : node.lineno - 1])
            match = _HEX40_RE.search(header)
        if match:
            commits_by_family[fam] = match.group(1)

    target_family = normalize_family_name(family) if family else None
    if target_family is not None and target_family not in AMINO_FAMILY_SPECS:
        raise ValueError(
            f"Unknown aminx family {family!r}; expected one of {sorted(AMINO_FAMILY_SPECS)}"
        )

    knobs: list[KnobEntry] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            ref = stmt.target.id
            repo = _infer_repo_for_ref(ref)
            if target_family is not None and repo != target_family:
                continue
            type_str = ast.unparse(stmt.annotation) if stmt.annotation is not None else "object"
            default_repr = ast.unparse(stmt.value) if stmt.value is not None else None
            raw_line = lines[stmt.lineno - 1] if 1 <= stmt.lineno <= len(lines) else ""
            comment = _extract_inline_comment(raw_line)
            source, src_line, resolved, reason, type_comment, help_text = _parse_comment_metadata(
                comment,
                fallback_source=resolved_path.name,
                fallback_line=stmt.lineno,
            )
            slug, _, dest = ref.partition("__")
            knobs.append(
                KnobEntry(
                    repo=repo,
                    ref=ref,
                    type=type_str,
                    default_repr=default_repr,
                    source=source,
                    line=src_line,
                    resolved=resolved,
                    unresolved_reason=reason,
                    slug=slug,
                    dest=dest,
                    class_name=node.name,
                    type_comment=type_comment,
                    help_text=help_text,
                    is_manual=_is_in_ranges(stmt.lineno, manual_ranges),
                )
            )

    if target_family is not None:
        commits = (
            {target_family: commits_by_family[target_family]}
            if target_family in commits_by_family
            else {target_family: "MISSING"}
        )
    else:
        commits = dict(sorted(commits_by_family.items()))

    return ReferenceSurface(
        schema_version="1.0.0",
        extractor="aminx_adapter",
        extractor_sha256=extractor_sha256,
        commits=commits,
        knobs=tuple(knobs),
        unresolved=(),
    )


def parse_aminx_alias_map(
    alias_map_path: Path,
    *,
    family: str | None = None,
    upstream_refs: set[str] | None = None,
) -> tuple[AliasEntry, ...]:
    """Load ``alias_map.toml`` read-only, normalizing ``aminx_extension`` -> ``extension``."""
    resolved_path = Path(alias_map_path).resolve()
    data = tomllib.loads(resolved_path.read_text(encoding="utf-8"))
    raw_rows = data.get("row", [])
    if not isinstance(raw_rows, list):
        raise ValueError(f"{resolved_path}: [row] must be an array of tables")

    target_family = normalize_family_name(family) if family else None
    spec = AMINO_FAMILY_SPECS.get(target_family) if target_family else None

    entries: list[AliasEntry] = []
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise ValueError(f"{resolved_path}: each [[row]] entry must be a table")
        ref = str(raw["ref"])
        upstream = bool(raw.get("upstream", True))
        if target_family is not None and spec is not None:
            if upstream:
                if upstream_refs is not None:
                    if ref not in upstream_refs:
                        continue
                elif not ref.startswith(spec.ref_prefixes):
                    continue
            else:
                if not ref.startswith(spec.extension_prefixes):
                    continue

        entries.append(
            AliasEntry(
                ref=ref,
                targets=tuple(str(t) for t in raw.get("targets", ())),
                equivalence=normalize_equivalence(str(raw["equivalence"])),
                reason=str(raw.get("reason", "")),
                parity_test_ids=tuple(str(p) for p in raw.get("parity_test_ids", ())),
                note=str(raw.get("note", "")),
                upstream=upstream,
                kind=str(raw.get("kind", "semantics")),
            )
        )

    entries.sort(key=lambda e: e.ref)
    return tuple(entries)


def load_aminx_fixtures(
    surfaces_path: Path | str,
    alias_map_path: Path | str,
    *,
    family: str | None = None,
    axes: Sequence[AxisEntry | dict[str, Any]] = (),
    created_at: str = "",
) -> RegistrySnapshot:
    """Load aminx ``reference_surfaces.py`` + ``alias_map.toml`` into a :class:`RegistrySnapshot`."""
    surface = parse_aminx_reference_surfaces(Path(surfaces_path), family=family)
    upstream_refs = {k.ref for k in surface.knobs}
    alias_entries = parse_aminx_alias_map(
        Path(alias_map_path),
        family=family,
        upstream_refs=upstream_refs if family else None,
    )
    norm_family = normalize_family_name(family) if family else "aminx"
    return RegistrySnapshot.build(
        surface=surface,
        alias_map=alias_entries,
        axes=axes,
        family=norm_family,
        created_at=created_at,
    )
