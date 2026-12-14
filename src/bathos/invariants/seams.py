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
            except OSError as e:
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

        seam_counter = 1
        for consumer_path, parsed in ast_map.items():
            tree = parsed.tree
            rel_consumer = consumer_path.relative_to(source_root)
            consumer_pkg = (
                rel_consumer.parts[0] if len(rel_consumer.parts) > 1 else config.target_package
            )

            for node in tree.body:
                if isinstance(node, ast.ImportFrom):
                    if not node.module:
                        continue
                    producer_pkg = node.module.split(".")[0]
                    if producer_pkg == consumer_pkg and len(node.module.split(".")) == 1:
                        continue

                    for alias in node.names:
                        symbol = alias.name
                        asname = alias.asname or symbol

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
                                "producer_modules": [node.module],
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
