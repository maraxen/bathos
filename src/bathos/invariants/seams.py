"""AST-based seam extraction & scoping cap for bathos.invariants (WP26)."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cisternal

from bathos.errors import SeamExplosionError
from bathos.invariants.config import InvariantsConfig


@dataclass
class SeamExplosionReport:
    """Diagnostic summary when extracted seams exceed ``max_seams_threshold``."""

    total_seams: int
    threshold: int
    high_fanout_modules: list[tuple[str, int]]

    def format_text(self) -> str:
        """Render a human-readable explosion summary."""
        lines = [
            f"SEAM EXPLOSION: Found {self.total_seams} seams, exceeding threshold {self.threshold}.",
            "High-fanout producer modules:",
        ]
        for mod, count in self.high_fanout_modules:
            lines.append(f"  - {mod}: {count} seams")
        return "\n".join(lines)


def _classify_category(symbol: str, vocab: dict[str, list[str]]) -> str:
    """Classify a symbol into configuration, artifact, or categorical with tie-break precedence."""
    for suffix in vocab.get("configuration_suffixes", []):
        if symbol.endswith(suffix) or symbol.startswith(suffix):
            return "configuration"

    for tok in vocab.get("artifact_tokens", []):
        if tok.lower() in symbol.lower():
            return "artifact"

    for tok in vocab.get("categorical_tokens", []):
        if tok.lower() in symbol.lower():
            return "categorical"

    cisternal.emit_event(
        "bathos.invariants.category_classification_fallback",
        symbol=symbol,
        default="configuration",
    )
    return "configuration"


def _collect_loaded_identifiers(tree: ast.AST) -> set[str]:
    """Collect identifiers in Load context."""
    loaded_identifiers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loaded_identifiers.add(node.id)
    return loaded_identifiers


_ANNOTATION_ATTRS = {
    (ast.FunctionDef, "returns"),
    (ast.AsyncFunctionDef, "returns"),
    (ast.arg, "annotation"),
    (ast.AnnAssign, "annotation"),
}


def _collect_value_context_identifiers(tree: ast.AST) -> set[str]:
    """Collect Name(Load) identifiers outside type-annotation positions."""
    identifiers: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            identifiers.add(node.id)
        for field_name, value in ast.iter_fields(node):
            if (type(node), field_name) in _ANNOTATION_ATTRS:
                continue
            if isinstance(value, ast.AST):
                visit(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        visit(item)

    visit(tree)
    return identifiers


@dataclass
class _ParsedFile:
    tree: ast.Module
    loaded_broad: set[str]
    loaded_value_context: set[str]


def _source_root_is_package_root(source_root: Path, target_package: str) -> bool:
    """True when ``target_source_root`` is the package directory itself."""
    if not target_package:
        return False
    return not (source_root / target_package).is_dir()


def _consumer_package_context(
    rel_consumer: Path,
    target_package: str,
    *,
    package_as_root: bool,
) -> tuple[str, list[str]]:
    """Return ``(consumer_pkg, package_parts)`` for import resolution.

    ``package_parts`` is the consumer's containing package, including ``target_package``
    when the source root is the package directory.
    """
    rel_parts = list(rel_consumer.parts)
    if package_as_root:
        consumer_pkg = target_package
        pkg_parts = [target_package, *rel_parts[:-1]] if target_package else list(rel_parts[:-1])
        return consumer_pkg, pkg_parts

    consumer_mod_parts = list(rel_consumer.with_suffix("").parts)
    consumer_pkg = consumer_mod_parts[0] if len(rel_parts) > 1 else target_package
    if len(consumer_mod_parts) <= 1:
        pkg_parts = [target_package] if target_package else []
    else:
        pkg_parts = consumer_mod_parts[:-1]
    return consumer_pkg, pkg_parts


def _resolve_import_from(
    node: ast.ImportFrom,
    rel_consumer: Path,
    target_package: str,
    *,
    package_as_root: bool = False,
) -> tuple[str, str] | None:
    """Resolve ``ast.ImportFrom`` (absolute or relative) to ``(producer_pkg, producer_module)``.

    Returns None when the import is strictly within the same top-level package without
    crossing any submodule boundary.
    """
    consumer_pkg, pkg_parts = _consumer_package_context(
        rel_consumer, target_package, package_as_root=package_as_root
    )

    if node.level == 0:
        if not node.module:
            return None
        mod_parts = node.module.split(".")
        producer_pkg = mod_parts[0]
        if producer_pkg == consumer_pkg and len(mod_parts) == 1:
            return None
        return producer_pkg, node.module

    # Relative import (`from . import foo`, `from .sub import bar`, `from ..other import baz`).
    # Files sitting directly under ``target_source_root`` belong to ``target_package``;
    # nested modules under a package-as-root layout must still prefix ``target_package``.
    ascend = node.level - 1
    if ascend > len(pkg_parts):
        base_parts: list[str] = []
    else:
        base_parts = pkg_parts[: len(pkg_parts) - ascend]
    mod_parts = base_parts + (node.module.split(".") if node.module else [])
    if not mod_parts:
        return None
    producer_pkg = mod_parts[0]
    producer_module = ".".join(mod_parts)
    if producer_pkg == consumer_pkg and len(mod_parts) <= 1 and not node.module:
        # `from . import sym` at package root stays within the single-segment package root
        # unless the imported name itself represents a submodule/config crossing; allow if
        # `len(pkg_parts) > 1` (submodule relative import) and skip only top-level same-pkg.
        return None
    return producer_pkg, producer_module


def _iter_import_nodes(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """Collect import statements across top-level and nested scopes in source order."""
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    nodes.sort(key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
    return nodes


@cisternal.tool(registry="bathos.invariants", name="derive_seams")
def derive_seams(config: InvariantsConfig) -> list[dict[str, Any]]:
    """Derive value-flow seam rows across ``config.target_source_root`` via AST analysis."""
    with cisternal.span("bathos.invariants.derive_seams", target_package=config.target_package):
        source_root = config.target_source_root
        if not source_root.exists():
            raise FileNotFoundError(f"Target source root {source_root} does not exist")

        py_files = sorted(source_root.rglob("*.py"))
        raw_seams: list[dict[str, Any]] = []

        ast_map: dict[Path, _ParsedFile] = {}
        for p in py_files:
            if ".venv" in p.parts or ".git" in p.parts:
                continue
            try:
                content = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                raise RuntimeError(f"Failed to read source file {p}: {e}") from e

            try:
                tree = ast.parse(content, filename=str(p))
            except SyntaxError as e:
                raise RuntimeError(f"Failed to parse source file {p}: {e}") from e

            ast_map[p] = _ParsedFile(
                tree=tree,
                loaded_broad=_collect_loaded_identifiers(tree),
                loaded_value_context=_collect_value_context_identifiers(tree),
            )

        package_as_root = _source_root_is_package_root(source_root, config.target_package)
        seam_counter = 1
        for consumer_path, parsed in ast_map.items():
            tree = parsed.tree
            rel_consumer = consumer_path.relative_to(source_root)
            consumer_pkg, _ = _consumer_package_context(
                rel_consumer,
                config.target_package,
                package_as_root=package_as_root,
            )

            for node in _iter_import_nodes(tree):
                candidates: list[tuple[str, str, str, str]] = []
                if isinstance(node, ast.ImportFrom):
                    resolved = _resolve_import_from(
                        node,
                        rel_consumer,
                        config.target_package,
                        package_as_root=package_as_root,
                    )
                    if resolved is None:
                        continue
                    producer_pkg, producer_mod = resolved
                    for alias in node.names:
                        symbol = alias.name
                        asname = alias.asname or symbol
                        candidates.append((producer_pkg, producer_mod, symbol, asname))
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_parts = alias.name.split(".")
                        producer_pkg = mod_parts[0]
                        if producer_pkg == consumer_pkg and len(mod_parts) == 1:
                            continue
                        asname = alias.asname or mod_parts[0]
                        candidates.append((producer_pkg, alias.name, alias.name, asname))

                for producer_pkg, producer_mod, symbol, asname in candidates:
                    if asname not in parsed.loaded_broad:
                        cisternal.emit_event(
                            "bathos.invariants.seam_demoted_unreferenced",
                            consumer=str(rel_consumer),
                            symbol=symbol,
                            asname=asname,
                        )
                        continue

                    if asname not in parsed.loaded_value_context:
                        cisternal.emit_event(
                            "bathos.invariants.seam_demoted_annotation_only",
                            consumer=str(rel_consumer),
                            symbol=symbol,
                            asname=asname,
                        )
                        continue

                    category = _classify_category(symbol, config.classification_vocabulary)
                    seam_id = f"SEAM-{seam_counter:04d}"
                    seam_counter += 1

                    raw_seams.append(
                        {
                            "id": seam_id,
                            "producer_package": producer_pkg,
                            "consumer_package": consumer_pkg,
                            "crossing_category": category,
                            "producer_modules": [producer_mod],
                            "consumer_modules": [str(rel_consumer)],
                            "member_pairs": [(symbol, asname)],
                        }
                    )

        if len(raw_seams) > config.max_seams_threshold:
            fanout: dict[str, int] = defaultdict(int)
            for s in raw_seams:
                for mod in s.get("producer_modules", []):
                    fanout[mod] += 1
            sorted_fanout = sorted(fanout.items(), key=lambda x: x[1], reverse=True)
            report = SeamExplosionReport(
                total_seams=len(raw_seams),
                threshold=config.max_seams_threshold,
                high_fanout_modules=sorted_fanout[:5],
            )
            cisternal.emit_event(
                "bathos.invariants.seam_explosion",
                total_seams=len(raw_seams),
                threshold=config.max_seams_threshold,
            )
            raise SeamExplosionError(report.format_text())

        cisternal.emit_event("bathos.invariants.seams_derived", count=len(raw_seams))
        return raw_seams


def propose_orthogonal_axes(
    source_root: Path,
    *,
    target_package: str = "",
    max_seams_threshold: int = 500,
) -> list[dict[str, Any]]:
    """Read-only advisory: group derived value-flow seams into candidate orthogonal axes (#4024).

    Never mutates sidecars or configuration files. Returns a deterministic list of axis dicts
    with ``axis``, ``category``, ``producer_modules``, ``consumer_modules``, and ``symbols``.
    """
    if not source_root.exists():
        return []
    pkg_name = target_package.strip() or source_root.name or "project"
    cfg = InvariantsConfig(
        target_package=pkg_name,
        target_source_root=source_root,
        max_seams_threshold=max_seams_threshold,
    )
    try:
        seams = derive_seams(cfg)
    except SeamExplosionError as exc:
        return [
            {
                "axis": "seam_explosion",
                "category": "coupling_warning",
                "producer_modules": [],
                "consumer_modules": [],
                "symbols": [],
                "detail": str(exc),
            }
        ]
    except (FileNotFoundError, RuntimeError):
        return []

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for seam in seams:
        category = str(seam.get("crossing_category", "configuration"))
        producers = [str(m) for m in seam.get("producer_modules", []) if str(m)]
        consumers = [str(m) for m in seam.get("consumer_modules", []) if str(m)]
        symbols = [str(p[0]) for p in seam.get("member_pairs", []) if p]
        axis_key = producers[0] if producers else str(seam.get("producer_package", "unknown"))
        bucket = grouped.setdefault(
            (axis_key, category),
            {
                "axis": axis_key,
                "category": category,
                "producer_modules": set(),
                "consumer_modules": set(),
                "symbols": set(),
            },
        )
        bucket["producer_modules"].update(producers)
        bucket["consumer_modules"].update(consumers)
        bucket["symbols"].update(symbols)

    axes: list[dict[str, Any]] = []
    for (_axis_key, _category), bucket in sorted(grouped.items()):
        axes.append(
            {
                "axis": bucket["axis"],
                "category": bucket["category"],
                "producer_modules": sorted(bucket["producer_modules"]),
                "consumer_modules": sorted(bucket["consumer_modules"]),
                "symbols": sorted(bucket["symbols"]),
            }
        )
    return axes
