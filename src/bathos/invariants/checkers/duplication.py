"""Cross-component duplication-candidate discovery checker (WP26)."""

from __future__ import annotations

import ast
import copy
import hashlib
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, cast

import cisternal

SCHEMA_VERSION = "1"


@dataclass(frozen=True)
class _FunctionRecord:
    path: Path
    component_group: str
    symbol: str
    lineno_start: int
    lineno_end: int
    normalized_source: str


class _AstNormalizer(ast.NodeTransformer):
    """Identifier-normalizing AST transformer for structural comparison."""

    def __init__(self) -> None:
        super().__init__()
        self._id_map: dict[str, str] = {}
        self._id_counter = 0
        self._reserved = {"self", "cls"}

    def _normalize_id(self, name: str) -> str:
        if name in self._reserved:
            return name
        if name not in self._id_map:
            self._id_map[name] = f"_{self._id_counter}"
            self._id_counter += 1
        return self._id_map[name]

    def visit_Name(self, node: ast.Name) -> ast.Name:
        node.id = self._normalize_id(node.id)
        return node

    def visit_arg(self, node: ast.arg) -> ast.arg:
        return node

    def _strip_docstring(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.FunctionDef | ast.AsyncFunctionDef:
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:] or [ast.Pass()]
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        return cast(ast.FunctionDef, self._strip_docstring(node))

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        return cast(ast.AsyncFunctionDef, self._strip_docstring(node))


def _iter_function_defs(
    tree: ast.Module,
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _node_count(node: ast.AST) -> int:
    return sum(1 for _ in ast.walk(node))


def _normalize_function_source(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    clone = copy.deepcopy(node)
    _AstNormalizer().visit(clone)
    return ast.unparse(clone)


def _resolve_globs(source_root: Path, component_groups: dict[str, str]) -> dict[str, list[Path]]:
    out: dict[str, list[Path]] = {}
    for label, pattern in component_groups.items():
        base = Path(pattern)
        base = base if base.is_absolute() else source_root / pattern
        if base.is_dir():
            files = sorted(base.rglob("*.py"))
        elif base.is_file() and base.suffix == ".py":
            files = [base]
        else:
            files = sorted(source_root.glob(pattern))
        out[label] = [f for f in files if ".venv" not in f.parts and ".git" not in f.parts]
    return out


def _collect_function_records(
    files_by_group: dict[str, list[Path]],
    *,
    min_ast_nodes: int,
    exclude_name_patterns: list[str],
) -> list[_FunctionRecord]:
    exclude_res = [re.compile(p) for p in exclude_name_patterns]
    records: list[_FunctionRecord] = []
    for group, files in files_by_group.items():
        for path in files:
            try:
                src = path.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(path))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            for node in _iter_function_defs(tree):
                if any(r.match(node.name) for r in exclude_res):
                    continue
                if _node_count(node) < min_ast_nodes:
                    continue
                records.append(
                    _FunctionRecord(
                        path=path,
                        component_group=group,
                        symbol=node.name,
                        lineno_start=node.lineno,
                        lineno_end=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        normalized_source=_normalize_function_source(node),
                    )
                )
    return records


def _idiom_keyword_hits(text: str, keywords: list[str]) -> list[str]:
    return sorted({kw for kw in keywords if kw in text})


def _build_idiom_clusters(
    files_by_group: dict[str, list[Path]], keywords: list[str]
) -> tuple[dict[Path, list[str]], list[set[Path]]]:
    file_hits: dict[Path, list[str]] = {}
    file_group: dict[Path, str] = {}
    for group, files in files_by_group.items():
        for path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            hits = _idiom_keyword_hits(text, keywords)
            if hits:
                file_hits[path] = hits
                file_group[path] = group

    clusters: list[set[Path]] = []
    seen_pairs: set[frozenset[Path]] = set()
    paths = list(file_hits)
    for i, a in enumerate(paths):
        for b in paths[i + 1 :]:
            if file_group[a] == file_group[b]:
                continue
            if len(set(file_hits[a]) & set(file_hits[b])) >= 2:
                pair = frozenset((a, b))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    clusters.append({a, b})
    return file_hits, clusters


def _candidate_id(i: int) -> str:
    return f"DUPCAND-{i:04d}"


@cisternal.tool(registry="bathos.invariants", name="check_duplication_candidates")
def check_duplication_candidates(
    source_root: Path,
    component_groups: dict[str, str],
    *,
    idiom_keywords: list[str] | None = None,
    min_ast_nodes: int = 8,
    similarity_threshold: float = 0.75,
    exclude_name_patterns: list[str] | None = None,
    include_same_group: bool = False,
) -> dict[str, Any]:
    """Discover cross-component duplication candidates via static AST signals."""
    idiom_keywords = idiom_keywords or []
    exclude_name_patterns = exclude_name_patterns or [r"^__\w+__$"]

    with cisternal.span(
        "bathos.invariants.check_duplication_candidates", n_groups=len(component_groups)
    ):
        files_by_group = _resolve_globs(source_root, component_groups)
        file_hits, idiom_clusters = _build_idiom_clusters(files_by_group, idiom_keywords)
        records = _collect_function_records(
            files_by_group,
            min_ast_nodes=min_ast_nodes,
            exclude_name_patterns=exclude_name_patterns,
        )

        buckets: dict[str, list[_FunctionRecord]] = {}
        for r in records:
            h = hashlib.sha256(r.normalized_source.encode("utf-8")).hexdigest()
            buckets.setdefault(h, []).append(r)

        candidates: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str, str, str]] = set()

        def _pair_key(a: _FunctionRecord, b: _FunctionRecord) -> tuple[str, str, str, str]:
            ka = (str(a.path), a.symbol)
            kb = (str(b.path), b.symbol)
            return (*ka, *kb) if ka <= kb else (*kb, *ka)

        def _emit(a: _FunctionRecord, b: _FunctionRecord, score: float, sources: list[str]) -> None:
            key = _pair_key(a, b)
            if key in seen_pairs:
                return
            seen_pairs.add(key)
            groups = {a.component_group, b.component_group}
            keywords_matched = sorted(
                set(file_hits.get(a.path, [])) & set(file_hits.get(b.path, []))
            )
            backend_count = len(groups)
            suggested_tier = (
                "MERGE" if score >= 0.99 else "GENERALIZE" if backend_count <= 3 else "DIVERGENT"
            )
            candidates.append(
                {
                    "candidate_id": _candidate_id(len(candidates) + 1),
                    "file_a": {
                        "path": str(a.path),
                        "component_group": a.component_group,
                        "symbol": a.symbol,
                        "lineno_start": a.lineno_start,
                        "lineno_end": a.lineno_end,
                    },
                    "file_b": {
                        "path": str(b.path),
                        "component_group": b.component_group,
                        "symbol": b.symbol,
                        "lineno_start": b.lineno_start,
                        "lineno_end": b.lineno_end,
                    },
                    "similarity_score": round(score, 4),
                    "signal_sources": sources,
                    "idiom_keywords_matched": keywords_matched,
                    "backend_count_in_cluster": backend_count,
                    "jaxpr_confirmation": None,
                    "suggested_tier": suggested_tier,
                    "suggested_extraction_shape": (
                        "dispatch-methods" if backend_count <= 3 else "protocol-mixin"
                    ),
                    "false_positive_risk_notes": [],
                }
            )

        for group_recs in buckets.values():
            if len(group_recs) < 2:
                continue
            groups_present = {r.component_group for r in group_recs}
            if len(groups_present) < 2 and not include_same_group:
                continue
            for i, a in enumerate(group_recs):
                for b in group_recs[i + 1 :]:
                    if not include_same_group and a.component_group == b.component_group:
                        continue
                    _emit(a, b, 1.0, ["ast_normalized_exact_match"])

        for cluster in idiom_clusters:
            cluster_records = [r for r in records if r.path in cluster]
            for i, a in enumerate(cluster_records):
                for b in cluster_records[i + 1 :]:
                    if not include_same_group and a.component_group == b.component_group:
                        continue
                    ratio = SequenceMatcher(None, a.normalized_source, b.normalized_source).ratio()
                    if ratio >= similarity_threshold:
                        _emit(
                            a,
                            b,
                            ratio,
                            ["ast_normalized_near_match", "idiom_keyword_cooccurrence"],
                        )

        candidates.sort(key=lambda c: c["similarity_score"], reverse=True)
        result = {
            "schema_version": SCHEMA_VERSION,
            "target_source_root": str(source_root),
            "signal_config": {
                "idiom_keywords": idiom_keywords,
                "min_ast_nodes": min_ast_nodes,
                "similarity_threshold": similarity_threshold,
            },
            "n_files_scanned": sum(len(f) for f in files_by_group.values()),
            "n_functions_scanned": len(records),
            "candidates": candidates,
        }
        cisternal.emit_event(
            "bathos.invariants.duplication_scan_completed",
            n_candidates=len(candidates),
            n_functions_scanned=len(records),
        )
        return result
