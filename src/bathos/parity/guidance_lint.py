"""Deterministic example-block lint for parity guidance Markdown docs (WP34).

Implements Spec 261123 §3.6 (line 980) and §12.2 WP34:
Use-to-metric pairings may appear in parity guidance documents ONLY inside blocks
explicitly labelled ``"Example"`` (ATX heading ``## Example...`` / ``### Example...``,
setext heading ``Example\n---``, single contiguous blockquote ``> **Example**``,
explicit ``<!-- example:start -->`` ... ``<!-- example:end -->`` block, or fenced
block tagged ``example``).

Catches unlabelled lookup tables (Markdown, CSV/TSV fences, HTML ``<table>``),
unlabelled bullet/list mappings (including multi-line and reverse-order mappings),
unlabelled prescriptive or passive prose pairings, and unlabelled structured
``[[use]]`` / key-value config blocks across prose, non-example blockquotes,
and unlabelled code fences, while allowing independent metric definitions,
parity-kind schema tables, and properly labelled Example blocks.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

_EXAMPLE_START_COMMENT_RE = re.compile(
    r"^\s*<!--\s*example(?:\s*:\s*start)?\s*-->\s*$",
    re.IGNORECASE,
)
_EXAMPLE_END_COMMENT_RE = re.compile(
    r"^\s*<!--\s*(?:/example|example\s*:\s*end)\s*-->\s*$",
    re.IGNORECASE,
)
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SETEXT_H1_RE = re.compile(r"^\s*={3,}\s*$")
_SETEXT_H2_RE = re.compile(r"^\s*-{3,}\s*$")
_EXAMPLE_HEADING_RE = re.compile(
    r"^(?:examples?(?:\s+\d+)?(?:\s*[:—]|\s+-\s+|\s*$)|.*\bexamples?\s*[:—]|.*\(\s*examples?\s*\)\s*$)",
    re.IGNORECASE,
)
_NEGATED_EXAMPLE_RE = re.compile(
    r"\b(?:non[-\s]?examples?|not\s+(?:an?\s+)?examples?|bad\s+examples?|"
    r"anti[-\s]?examples?|counter[-\s]?examples?|wrong\s+examples?|"
    r"invalid\s+examples?|unlabelled\s+examples?)\b",
    re.IGNORECASE,
)
_BLOCKQUOTE_LINE_RE = re.compile(r"^(\s*>+\s?)(.*)$")
_BLOCKQUOTE_EXAMPLE_START_RE = re.compile(
    r"^\s*>\s*(?:\*\*|__|_)?examples?(?:\*\*|__|_)?(?:\s+\d+)?(?:\s*[:—-]|\s*$)",
    re.IGNORECASE,
)
_BLOCKQUOTE_NEGATED_RE = re.compile(
    r"^\s*(?:\*\*|__|_)?(?:not\s+(?:an?\s+)?examples?|non[-\s]?examples?|"
    r"bad\s+examples?|anti[-\s]?examples?)\b",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)(.*)$")
_LIST_ITEM_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

_PARITY_KIND_NAMES = frozenset(
    {
        "bitwise",
        "within_tolerance",
        "within-tolerance",
        "distributional",
        "behavioural",
        "behavioral",
        "association",
        "approximate",
    }
)

_TABLE_USE_HEADER_RE = re.compile(
    r"\b(?:use(?:_id)?|purpose|output(?:_type)?|quantity|task|domain|scenario|application)\b",
    re.IGNORECASE,
)
_TABLE_METRIC_HEADER_RE = re.compile(
    r"\b(?:metrics?|measures?|statistics?|criteria|criterion|comparison|recommended|suggested|tolerances?)\b",
    re.IGNORECASE,
)

_USE_CONCEPT_RE = re.compile(
    r"\b(?:"
    r"logits?|probabilit(?:y|ies)|prob(?:ability)?\s+distributions?|"
    r"scores?|rankings?|samples?|structures?|energies|energy|embeddings?|"
    r"trajectories|classifications?|regressions?|predictions?|counts?|"
    r"labels?|sequences?|coordinates?|forces?|potentials?|gradients?|"
    r"activations?|features?|discrete\s+choices?|"
    r"top[-\s]?k(?:\s+(?:selection|overlap|decisions?|candidates?))?|"
    r"categorical\s+sampl(?:ing|er)|continuous\s+outputs?|"
    r"stochastic\s+(?:samplers?|outputs?)|deterministic\s+kernels?|"
    r"(?:scoring|ranking|classification|sampling|generation|regression)\s+(?:tasks?|functions?|uses?)|"
    r"output_type"
    r")\b",
    re.IGNORECASE,
)

_METRIC_NAME_RE = re.compile(
    r"\b(?:"
    r"spearman(?:_rho|r)?|pearson(?:_r|r)?|kendall(?:_tau|tau)?|"
    r"rank_correlation|lin_ccc|concordance_correlation|bland_altman(?:_loa)?|"
    r"max_abs_diff|mean_abs_diff|max_rel_diff|"
    r"l1_norm|l2_norm|linf_norm|rmse|mae|mse|"
    r"cosine_similarity|cosine_distance|"
    r"kl_divergence|kullback_leibler|js_divergence|jensen_shannon|"
    r"wasserstein(?:_distance)?|earth_mover|"
    r"ks_test|kolmogorov_smirnov|mmd|maximum_mean_discrepancy|"
    r"tost|ci_within_margin|clopper_pearson|"
    r"top_k_overlap|jaccard|f1_score|auroc|auprc|"
    r"rmsd|tm_score|lddt|"
    r"exact_match|bitwise_equal|within_tolerance|"
    r"np\.allclose|torch\.allclose|jnp\.allclose"
    r")\b",
    re.IGNORECASE,
)

_PRESCRIPTIVE_PAIRING_RE = re.compile(
    r"\b(?:"
    r"use|using|choose|choosing|pick|picking|select|selecting|"
    r"prefer|preferring|recommend(?:ed|ing)?|default(?:s|ing)?\s+to|"
    r"apply|applying|pair(?:ed|ing)?(?:\s+with)?|map(?:s|ped|ping)?\s+to|"
    r"bind(?:s|ing)?(?:\s+to)?|match(?:ed|ing)?\s+(?:with|to)|"
    r"grade\s+(?:with|using)|measure\s+(?:with|using)|"
    r"compare\s+(?:with|using)|evaluate\s+(?:with|using)|"
    r"(?:is|are)\s+(?:compared|graded|measured|checked|evaluated)\s+(?:with|using|via|by|against)|"
    r"requires?|should\s+use|must\s+use|for\s+[a-z0-9_ -]+,\s*(?:use|choose|pick|prefer|apply)"
    r")\b",
    re.IGNORECASE,
)

_MAPPING_SPLIT_RE = re.compile(r"(?:->|=>|→|:(?:\s|$)|\s—\s|\s--\s)")
_ARROW_MAPPING_RE = re.compile(r"(?:->|=>|→)")
_BULLET_METRIC_DEF_START_RE = re.compile(
    r"^`?(?:" + _METRIC_NAME_RE.pattern + r")`?\s*(?::|—|-(?!>)|\()",
    re.IGNORECASE,
)
_PURE_REF_TRIGGER_RE = re.compile(
    r"^\*\*[^*]+\*\*\s*→\s*`references/[^`]+\.md`\s*(?:\([^)]*\))?\s*$"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_TOML_SECTION_HEADER_RE = re.compile(r"^\s*(\[{1,2})\s*([^\[\]]+?)\s*(\]{1,2})\s*(?:#.*)?$")
_TOML_KV_RE = re.compile(r"""^\s*(?:["']([^"']+)["']|([A-Za-z0-9_.-]+))\s*=\s*(.+)$""")
_STRUCTURED_KV_RE = re.compile(
    r"""^\s*(?:-\s+)?(?:["']([^"']+)["']|([A-Za-z0-9_.-]+))\s*:\s*(.+?)\s*,?\s*$"""
)
_PLACEHOLDER_ONLY_RE = re.compile(r'^[\s{"\']*<[^>]+>[\s}"\']*$')
_HTML_TABLE_OPEN_RE = re.compile(r"<\s*table\b", re.IGNORECASE)
_HTML_TABLE_CLOSE_RE = re.compile(r"</\s*table\s*>", re.IGNORECASE)
_HTML_TR_RE = re.compile(r"<\s*tr\b[^>]*>(.*?)</\s*tr\s*>", re.IGNORECASE | re.DOTALL)
_HTML_CELL_RE = re.compile(r"<\s*(th|td)\b[^>]*>(.*?)</\s*\1\s*>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_STRUCTURED_CONTEXT_KEYS = frozenset(
    {"output_type", "purpose", "quantity", "task", "domain", "scenario", "use", "use_id"}
)
_STRUCTURED_METRIC_KEYS = frozenset({"metric", "metric_id", "metrics", "measure", "statistic"})


@dataclass(frozen=True)
class GuidanceLintViolation:
    """Single deterministic example-block lint violation."""

    path: str
    line: int
    kind: str
    message: str
    snippet: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class GuidanceLintResult:
    """Aggregate result from linting one or more parity guidance Markdown files."""

    ok: bool
    files_checked: tuple[str, ...]
    violations: tuple[GuidanceLintViolation, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "files_checked": list(self.files_checked),
            "violation_count": len(self.violations),
            "violations": [v.to_dict() for v in self.violations],
        }


def discover_parity_guidance_files(repo_root: Path) -> list[Path]:
    """Return canonical parity guidance skills and reference Markdown files under ``repo_root``."""
    candidates: list[Path] = []
    skills_dir = repo_root / "agent_assets" / "skills"
    for skill_name in ("using-bathos", "parity-report", "bathos-literature-parity"):
        sdir = skills_dir / skill_name
        skill_md = sdir / "SKILL.md"
        if skill_md.is_file():
            candidates.append(skill_md)
        refs_dir = sdir / "references"
        if refs_dir.is_dir():
            candidates.extend(sorted(p for p in refs_dir.rglob("*.md") if p.is_file()))

    legacy_using = repo_root / "agent_assets" / "using_bathos" / "SKILL.md"
    if legacy_using.is_file():
        candidates.append(legacy_using)

    seen: set[Path] = set()
    ordered: list[Path] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(path)
    return ordered


def _is_example_heading(title: str) -> bool:
    if _NEGATED_EXAMPLE_RE.search(title):
        return False
    return bool(_EXAMPLE_HEADING_RE.match(title))


def _split_table_cells(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_line(line: str) -> bool:
    stripped = line.strip()
    return "|" in stripped and not stripped.startswith(">")


def _strip_frontmatter(lines: list[str]) -> tuple[int, list[str]]:
    """Return ``(start_line_no, body_lines)`` skipping leading YAML frontmatter if present."""
    if not lines or lines[0].strip() != "---":
        return 1, lines
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return idx + 2, lines[idx + 1 :]
    return 1, lines


def _check_table_rows(
    *,
    header_lineno: int,
    header_raw: str,
    header_cells: Sequence[str],
    rows: Sequence[tuple[int, str, Sequence[str]]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    violations: list[GuidanceLintViolation] = []
    has_use_header = any(_TABLE_USE_HEADER_RE.search(cell) for cell in header_cells)
    has_metric_header = any(_TABLE_METRIC_HEADER_RE.search(cell) for cell in header_cells)
    first_hdr = header_cells[0].strip().lower() if header_cells else ""
    is_kind_def_table = first_hdr in {"kind", "parity kind", "parity_kind"} and not has_use_header

    if has_use_header and has_metric_header:
        violations.append(
            GuidanceLintViolation(
                path=path_str,
                line=header_lineno,
                kind="unlabelled_table_pairing",
                message=(
                    "Use-to-metric lookup table appears outside an explicitly labelled 'Example' block"
                ),
                snippet=header_raw.strip(),
            )
        )
        return violations

    for lineno, row_raw, cells in rows:
        if not cells:
            continue
        first_cell_norm = cells[0].strip().strip("`").lower()
        if is_kind_def_table and first_cell_norm in _PARITY_KIND_NAMES:
            continue
        use_cols = {idx for idx, c in enumerate(cells) if _USE_CONCEPT_RE.search(c)}
        metric_cols = {idx for idx, c in enumerate(cells) if _METRIC_NAME_RE.search(c)}
        if (
            use_cols
            and metric_cols
            and (len(use_cols | metric_cols) >= 2 or has_use_header or has_metric_header)
        ):
            violations.append(
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_table_pairing",
                    message=(
                        "Table row pairs a parity use/output with a comparison metric outside an 'Example' block"
                    ),
                    snippet=row_raw.strip(),
                )
            )
    return violations


def _check_table_block(
    *,
    table_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    if len(table_lines) < 2 or not _TABLE_SEP_RE.match(table_lines[1][1]):
        return []
    header_lineno, header_raw = table_lines[0]
    header_cells = _split_table_cells(header_raw)
    body_rows = [
        (lineno, row_raw, _split_table_cells(row_raw)) for lineno, row_raw in table_lines[2:]
    ]
    return _check_table_rows(
        header_lineno=header_lineno,
        header_raw=header_raw,
        header_cells=header_cells,
        rows=body_rows,
        path_str=path_str,
    )


def _check_html_table_lines(
    *,
    html_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    """Extract rows from an HTML ``<table>...</table>`` block and detect use-to-metric pairings."""
    if not html_lines:
        return []
    start_line = html_lines[0][0]
    joined = "\n".join(raw for _, raw in html_lines)
    tr_matches = list(_HTML_TR_RE.finditer(joined))
    if not tr_matches:
        return []
    parsed_rows: list[tuple[int, str, list[str]]] = []
    for m in tr_matches:
        line_offset = joined[: m.start()].count("\n")
        cells = [
            _HTML_TAG_STRIP_RE.sub("", cell_m.group(2)).strip()
            for cell_m in _HTML_CELL_RE.finditer(m.group(1))
        ]
        if cells:
            parsed_rows.append((start_line + line_offset, " | ".join(cells), cells))
    if len(parsed_rows) < 2:
        return []
    hdr_line, hdr_raw, hdr_cells = parsed_rows[0]
    return _check_table_rows(
        header_lineno=hdr_line,
        header_raw=hdr_raw,
        header_cells=hdr_cells,
        rows=parsed_rows[1:],
        path_str=path_str,
    )


def _check_toml_use_blocks(
    *,
    fence_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    """Detect concrete ``[[use]]`` / ``[use.metric]`` TOML blocks (incl. quoted keys)."""
    violations: list[GuidanceLintViolation] = []
    section_kind = ""
    use_start_line = 0
    has_context = False
    metric_line: tuple[int, str] | None = None
    in_inline_use_array = False
    inline_bracket_depth = 0

    def _flush() -> None:
        if use_start_line and has_context and metric_line is not None:
            violations.append(
                GuidanceLintViolation(
                    path=path_str,
                    line=metric_line[0],
                    kind="unlabelled_toml_use_pairing",
                    message=(
                        f"TOML [[use]] block (line {use_start_line}) pairs a concrete use/output_type "
                        "with a named metric outside an explicitly labelled 'Example' block"
                    ),
                    snippet=metric_line[1].strip(),
                )
            )

    for lineno, raw in fence_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue

        sec_m = _TOML_SECTION_HEADER_RE.match(stripped)
        if sec_m:
            brackets_open, sec_name_raw, _ = sec_m.groups()
            sec_name = re.sub(r"\s+", "", sec_name_raw).strip("\"'").lower()
            if brackets_open == "[[" and sec_name == "use":
                _flush()
                section_kind = "use"
                use_start_line = lineno
                has_context = False
                metric_line = None
            elif brackets_open == "[" and sec_name == "use.metric" and section_kind == "use":
                section_kind = "use.metric"
            else:
                _flush()
                section_kind = ""
                use_start_line = 0
                has_context = False
                metric_line = None
            continue

        kv_m = _TOML_KV_RE.match(stripped)
        raw_key = (kv_m.group(1) or kv_m.group(2)) if kv_m else ""
        norm_key = re.sub(r"\s+", "", raw_key).strip("\"'")

        if kv_m and section_kind == "" and norm_key == "use":
            in_inline_use_array = True
            inline_bracket_depth = stripped.count("[") - stripped.count("]")
            use_start_line = lineno
            has_context = bool(_USE_CONCEPT_RE.search(stripped))
            metric_line = (lineno, raw) if _METRIC_NAME_RE.search(stripped) else None
            if inline_bracket_depth <= 0:
                _flush()
                in_inline_use_array = False
                use_start_line = 0
                has_context = False
                metric_line = None
            continue

        if in_inline_use_array:
            inline_bracket_depth += stripped.count("[") - stripped.count("]")
            if _USE_CONCEPT_RE.search(stripped):
                has_context = True
            if _METRIC_NAME_RE.search(stripped):
                metric_line = (lineno, raw)
            if inline_bracket_depth <= 0:
                _flush()
                in_inline_use_array = False
                use_start_line = 0
                has_context = False
                metric_line = None
            continue

        if not section_kind or not kv_m:
            continue

        val = kv_m.group(3).strip()
        if _PLACEHOLDER_ONLY_RE.match(val):
            continue

        if section_kind == "use":
            if norm_key in {"output_type", "purpose", "quantity"}:
                has_context = True
            if norm_key in {"metric", "metric.id"} and _METRIC_NAME_RE.search(val):
                metric_line = (lineno, raw)
        elif section_kind == "use.metric" and norm_key == "id" and _METRIC_NAME_RE.search(val):
            metric_line = (lineno, raw)

    _flush()
    return violations


def _scan_structured_mapping_obj(
    obj: object,
    *,
    fallback_line: int,
    path_str: str,
    violations: list[GuidanceLintViolation],
) -> None:
    """Recursively check JSON/structured dicts for concrete use-to-metric pairings."""
    if isinstance(obj, list):
        for item in obj:
            _scan_structured_mapping_obj(
                item, fallback_line=fallback_line, path_str=path_str, violations=violations
            )
        return
    if not isinstance(obj, Mapping):
        return

    norm_map = {str(k).strip().lower(): v for k, v in obj.items()}
    has_use_key = any(k in _STRUCTURED_CONTEXT_KEYS for k in norm_map)
    has_use_val = any(
        isinstance(v, str) and _USE_CONCEPT_RE.search(v)
        for k, v in norm_map.items()
        if k in _STRUCTURED_CONTEXT_KEYS
    )
    metric_val: str | None = None
    for mkey in _STRUCTURED_METRIC_KEYS:
        if mkey not in norm_map:
            continue
        mv = norm_map[mkey]
        if isinstance(mv, str) and _METRIC_NAME_RE.search(mv):
            metric_val = mv
            break
        if isinstance(mv, Mapping):
            mid = mv.get("id") or mv.get("name")
            if isinstance(mid, str) and _METRIC_NAME_RE.search(mid):
                metric_val = mid
                break

    if (has_use_key and has_use_val or "output_type" in norm_map) and metric_val is not None:
        violations.append(
            GuidanceLintViolation(
                path=path_str,
                line=fallback_line,
                kind="unlabelled_structured_pairing",
                message=(
                    "Structured mapping pairs a concrete use/output_type with a named metric "
                    "outside an explicitly labelled 'Example' block"
                ),
                snippet=f"{dict(obj)!r}",
            )
        )
        return

    # Also detect lookup dicts directly mapping output/use keys -> metric names (e.g. {"logits": "max_abs_diff"})
    for k, v in norm_map.items():
        if _USE_CONCEPT_RE.search(k) and isinstance(v, str) and _METRIC_NAME_RE.search(v):
            violations.append(
                GuidanceLintViolation(
                    path=path_str,
                    line=fallback_line,
                    kind="unlabelled_structured_pairing",
                    message=(
                        "Structured key-value mapping pairs a parity use/output with a named metric "
                        "outside an explicitly labelled 'Example' block"
                    ),
                    snippet=f"{k}: {v}",
                )
            )
            return

    for v in obj.values():
        _scan_structured_mapping_obj(
            v, fallback_line=fallback_line, path_str=path_str, violations=violations
        )


def _check_yaml_or_kv_lines(
    *,
    fence_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    """Detect unlabelled YAML/key-value use-to-metric pairings in code fences."""
    violations: list[GuidanceLintViolation] = []
    has_ctx = False
    metric_hit: tuple[int, str] | None = None

    def _flush() -> None:
        if has_ctx and metric_hit is not None:
            violations.append(
                GuidanceLintViolation(
                    path=path_str,
                    line=metric_hit[0],
                    kind="unlabelled_structured_pairing",
                    message=(
                        "Structured block pairs a concrete use/output_type with a named metric "
                        "outside an explicitly labelled 'Example' block"
                    ),
                    snippet=metric_hit[1].strip(),
                )
            )

    for lineno, raw in fence_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped in {"---", "..."} or stripped.startswith("- ") and ":" in stripped:
            if stripped in {"---", "..."}:
                _flush()
                has_ctx = False
                metric_hit = None
                continue
            if stripped.startswith("- "):
                _flush()
                has_ctx = False
                metric_hit = None
        kv_m = _STRUCTURED_KV_RE.match(stripped)
        if not kv_m:
            continue
        key = (kv_m.group(1) or kv_m.group(2)).strip().lower()
        val = kv_m.group(3).strip().strip("\"'")
        if _PLACEHOLDER_ONLY_RE.match(val):
            continue
        if _USE_CONCEPT_RE.search(key) and _METRIC_NAME_RE.search(val):
            violations.append(
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_structured_pairing",
                    message=(
                        "Structured key-value mapping pairs a parity use/output with a named metric "
                        "outside an explicitly labelled 'Example' block"
                    ),
                    snippet=stripped,
                )
            )
            continue
        if key in _STRUCTURED_CONTEXT_KEYS and (
            key == "output_type" or _USE_CONCEPT_RE.search(val)
        ):
            has_ctx = True
        elif (
            key in _STRUCTURED_METRIC_KEYS or (key == "id" and has_ctx)
        ) and _METRIC_NAME_RE.search(val):
            metric_hit = (lineno, raw)

    _flush()
    return violations


def _check_csv_fence_lines(
    *,
    fence_lines: list[tuple[int, str]],
    delimiter: str,
    path_str: str,
) -> list[GuidanceLintViolation]:
    nonempty = [(lno, raw) for lno, raw in fence_lines if raw.strip()]
    if len(nonempty) < 2:
        return []
    parsed_rows: list[tuple[int, str, list[str]]] = []
    for lno, raw in nonempty:
        reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
        cells = next(reader, [])
        if cells:
            parsed_rows.append((lno, raw, [c.strip() for c in cells]))
    if len(parsed_rows) < 2:
        return []
    hdr_lno, hdr_raw, hdr_cells = parsed_rows[0]
    return _check_table_rows(
        header_lineno=hdr_lno,
        header_raw=hdr_raw,
        header_cells=hdr_cells,
        rows=parsed_rows[1:],
        path_str=path_str,
    )


def _is_pure_metric_definition_bullet(text: str) -> bool:
    """Return True if a bullet is defining a metric by itself rather than pairing it with a use."""
    if not _BULLET_METRIC_DEF_START_RE.match(text.strip()):
        return False
    return not _PRESCRIPTIVE_PAIRING_RE.search(text)


def _check_bullet_line(lineno: int, content: str, path_str: str) -> list[GuidanceLintViolation]:
    stripped = content.strip()
    if _PURE_REF_TRIGGER_RE.match(stripped) and not _METRIC_NAME_RE.search(stripped):
        return []
    if _is_pure_metric_definition_bullet(stripped):
        return []
    if not (_USE_CONCEPT_RE.search(stripped) and _METRIC_NAME_RE.search(stripped)):
        return []

    # Case 1: Explicit LHS <sep> RHS mapping in either order (use -> metric or metric -> use).
    split_m = _MAPPING_SPLIT_RE.search(stripped)
    if split_m is not None:
        lhs = stripped[: split_m.start()]
        rhs = stripped[split_m.end() :]
        forward_map = bool(_USE_CONCEPT_RE.search(lhs) and _METRIC_NAME_RE.search(rhs))
        reverse_map = bool(_METRIC_NAME_RE.search(lhs) and _USE_CONCEPT_RE.search(rhs))
        if forward_map or (reverse_map and _ARROW_MAPPING_RE.search(split_m.group(0))):
            return [
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_bullet_pairing",
                    message=(
                        "Bullet item pairs a parity use/output with a comparison metric outside an 'Example' block"
                    ),
                    snippet=stripped,
                )
            ]

    # Case 2: Prescriptive/passive/arrow pairing inside a bullet sentence.
    for sentence in _SENTENCE_SPLIT_RE.split(stripped):
        if (
            _USE_CONCEPT_RE.search(sentence)
            and _METRIC_NAME_RE.search(sentence)
            and (_PRESCRIPTIVE_PAIRING_RE.search(sentence) or _ARROW_MAPPING_RE.search(sentence))
        ):
            return [
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_bullet_pairing",
                    message=(
                        "Bullet item pairs a parity use/output with a comparison metric outside an 'Example' block"
                    ),
                    snippet=stripped,
                )
            ]
    return []


def _check_prose_paragraph(
    *,
    para_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    if not para_lines:
        return []
    violations: list[GuidanceLintViolation] = []
    joined_parts: list[str] = []
    offsets: list[tuple[int, int, int]] = []
    cursor = 0
    for lineno, raw in para_lines:
        seg = raw.strip()
        if joined_parts:
            cursor += 1
        start = cursor
        joined_parts.append(seg)
        cursor += len(seg)
        offsets.append((start, cursor, lineno))
    joined = " ".join(joined_parts)

    pos = 0
    for sentence in _SENTENCE_SPLIT_RE.split(joined):
        sent_idx = joined.find(sentence, pos)
        pos = sent_idx + len(sentence)
        if not (_USE_CONCEPT_RE.search(sentence) and _METRIC_NAME_RE.search(sentence)):
            continue
        if not (_PRESCRIPTIVE_PAIRING_RE.search(sentence) or _ARROW_MAPPING_RE.search(sentence)):
            continue
        lineno = para_lines[0][0]
        for start, end, lno in offsets:
            if start <= sent_idx <= end:
                lineno = lno
                break
        violations.append(
            GuidanceLintViolation(
                path=path_str,
                line=lineno,
                kind="unlabelled_prose_pairing",
                message=(
                    "Prose pairs a parity use/output with a comparison metric outside an 'Example' block"
                ),
                snippet=sentence.strip(),
            )
        )
    return violations


def _check_unlabelled_fence(
    *,
    fence_lines: list[tuple[int, str]],
    fence_lang: str,
    path_str: str,
) -> list[GuidanceLintViolation]:
    """Inspect any unlabelled code fence for TOML, JSON, YAML, CSV/TSV, HTML, or Markdown pairings."""
    if not fence_lines:
        return []
    violations = _check_toml_use_blocks(fence_lines=fence_lines, path_str=path_str)
    if fence_lang == "toml":
        return violations

    if fence_lang == "json":
        raw_text = "\n".join(raw for _, raw in fence_lines)
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            _scan_structured_mapping_obj(
                parsed,
                fallback_line=fence_lines[0][0],
                path_str=path_str,
                violations=violations,
            )
            return violations

    if fence_lang in {"yaml", "yml"}:
        violations.extend(_check_yaml_or_kv_lines(fence_lines=fence_lines, path_str=path_str))
        return violations

    if fence_lang in {"csv", "tsv"}:
        delim = "\t" if fence_lang == "tsv" else ","
        violations.extend(
            _check_csv_fence_lines(fence_lines=fence_lines, delimiter=delim, path_str=path_str)
        )
        return violations

    if fence_lang == "html":
        html_v = _check_html_table_lines(html_lines=fence_lines, path_str=path_str)
        if html_v:
            violations.extend(html_v)
            return violations

    # Check HTML tables, key-value lines, tables, bullets, and prose inside other/untagged fences.
    joined_text = "\n".join(raw for _, raw in fence_lines)
    if _HTML_TABLE_OPEN_RE.search(joined_text):
        violations.extend(_check_html_table_lines(html_lines=fence_lines, path_str=path_str))
    violations.extend(_check_yaml_or_kv_lines(fence_lines=fence_lines, path_str=path_str))

    table_buf: list[tuple[int, str]] = []
    bullet_buf: list[tuple[int, str]] = []
    para_buf: list[tuple[int, str]] = []

    def _flush_table() -> None:
        nonlocal table_buf
        if table_buf:
            violations.extend(_check_table_block(table_lines=table_buf, path_str=path_str))
            table_buf = []

    def _flush_bullet() -> None:
        nonlocal bullet_buf
        if bullet_buf:
            joined = " ".join(part.strip() for _, part in bullet_buf)
            violations.extend(_check_bullet_line(bullet_buf[0][0], joined, path_str))
            bullet_buf = []

    def _flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            violations.extend(_check_prose_paragraph(para_lines=para_buf, path_str=path_str))
            para_buf = []

    for lineno, raw in fence_lines:
        stripped = raw.strip()
        if not stripped:
            _flush_table()
            _flush_bullet()
            _flush_para()
            continue
        if _is_table_line(raw):
            _flush_bullet()
            _flush_para()
            table_buf.append((lineno, raw))
            continue
        _flush_table()
        bullet_m = _LIST_ITEM_RE.match(raw)
        if bullet_m:
            _flush_bullet()
            _flush_para()
            bullet_buf.append((lineno, bullet_m.group(2)))
            continue
        if bullet_buf and raw[:1].isspace():
            bullet_buf.append((lineno, stripped))
            continue
        _flush_bullet()
        para_buf.append((lineno, raw))

    _flush_table()
    _flush_bullet()
    _flush_para()
    return violations


def lint_guidance_text(text: str, *, path: Path | str = "<memory>") -> list[GuidanceLintViolation]:
    """Lint Markdown guidance text and return all unlabelled use-to-metric pairing violations."""
    path_str = str(path)
    all_lines = text.splitlines()
    start_lineno, body_lines = _strip_frontmatter(all_lines)

    violations: list[GuidanceLintViolation] = []
    html_example_depth = 0
    example_heading_level: int | None = None
    in_blockquote_example = False
    fence_marker: str | None = None
    fence_is_example = False
    fence_lang = ""
    fence_buf: list[tuple[int, str]] = []
    html_table_buf: list[tuple[int, str]] = []
    in_html_table = False
    table_buf: list[tuple[int, str]] = []
    bullet_buf: list[tuple[int, str]] = []
    bullet_indent = 0
    para_buf: list[tuple[int, str]] = []

    def _in_example() -> bool:
        return html_example_depth > 0 or example_heading_level is not None or in_blockquote_example

    def _flush_table() -> None:
        nonlocal table_buf
        if table_buf:
            violations.extend(_check_table_block(table_lines=table_buf, path_str=path_str))
            table_buf = []

    def _flush_bullet() -> None:
        nonlocal bullet_buf, bullet_indent
        if bullet_buf:
            joined = " ".join(part.strip() for _, part in bullet_buf)
            violations.extend(_check_bullet_line(bullet_buf[0][0], joined, path_str))
            bullet_buf = []
            bullet_indent = 0

    def _flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            violations.extend(_check_prose_paragraph(para_lines=para_buf, path_str=path_str))
            para_buf = []

    def _apply_heading(level: int, title: str) -> None:
        nonlocal example_heading_level
        if _is_example_heading(title):
            if example_heading_level is None or level <= example_heading_level:
                example_heading_level = level
        elif example_heading_level is not None and level <= example_heading_level:
            example_heading_level = None

    for idx, raw in enumerate(body_lines):
        lineno = start_lineno + idx

        if fence_marker is not None:
            close_m = _FENCE_RE.match(raw)
            if (
                close_m
                and close_m.group(1)[0] == fence_marker[0]
                and len(close_m.group(1)) >= len(fence_marker)
            ):
                if not fence_is_example:
                    violations.extend(
                        _check_unlabelled_fence(
                            fence_lines=fence_buf,
                            fence_lang=fence_lang,
                            path_str=path_str,
                        )
                    )
                fence_marker = None
                fence_is_example = False
                fence_lang = ""
                fence_buf = []
                continue
            fence_buf.append((lineno, raw))
            continue

        bq_m = _BLOCKQUOTE_LINE_RE.match(raw)
        if bq_m:
            bq_inner = bq_m.group(2)
            if not in_blockquote_example and _BLOCKQUOTE_EXAMPLE_START_RE.match(raw):
                _flush_table()
                _flush_bullet()
                _flush_para()
                in_blockquote_example = True
                continue
            if in_blockquote_example:
                # Reset blockquote Example scope on blank `>` line, heading, or explicit negation.
                if (
                    not bq_inner.strip()
                    or _ATX_HEADING_RE.match(bq_inner)
                    or _BLOCKQUOTE_NEGATED_RE.match(bq_inner)
                ):
                    in_blockquote_example = False
                else:
                    continue
            line = bq_inner
        else:
            in_blockquote_example = False
            line = raw

        stripped = line.strip()

        if in_html_table:
            html_table_buf.append((lineno, line))
            if _HTML_TABLE_CLOSE_RE.search(line):
                if not _in_example():
                    violations.extend(
                        _check_html_table_lines(html_lines=html_table_buf, path_str=path_str)
                    )
                html_table_buf = []
                in_html_table = False
            continue

        if _HTML_TABLE_OPEN_RE.search(line):
            _flush_table()
            _flush_bullet()
            _flush_para()
            html_table_buf = [(lineno, line)]
            if _HTML_TABLE_CLOSE_RE.search(line):
                if not _in_example():
                    violations.extend(
                        _check_html_table_lines(html_lines=html_table_buf, path_str=path_str)
                    )
                html_table_buf = []
            else:
                in_html_table = True
            continue

        # Check setext headings (`===` / `---`) via lookahead even inside `_in_example()`
        # so a non-example setext heading cleanly closes an Example section.
        if (
            stripped
            and idx + 1 < len(body_lines)
            and not _ATX_HEADING_RE.match(line)
            and not _FENCE_RE.match(line)
            and not _LIST_ITEM_RE.match(line)
            and not _is_table_line(line)
            and not _EXAMPLE_START_COMMENT_RE.match(line)
            and not _EXAMPLE_END_COMMENT_RE.match(line)
        ):
            next_raw = body_lines[idx + 1]
            next_bq = _BLOCKQUOTE_LINE_RE.match(next_raw)
            next_line = (
                next_bq.group(2) if (bq_m and next_bq and not in_blockquote_example) else next_raw
            )
            if _SETEXT_H1_RE.match(next_line) or _SETEXT_H2_RE.match(next_line):
                _flush_table()
                _flush_bullet()
                _flush_para()
                level = 1 if _SETEXT_H1_RE.match(next_line) else 2
                _apply_heading(level, stripped)
                continue

        if _SETEXT_H1_RE.match(line) or _SETEXT_H2_RE.match(line):
            if para_buf:
                level = 1 if _SETEXT_H1_RE.match(line) else 2
                title = " ".join(p.strip() for _, p in para_buf)
                para_buf = []
                _apply_heading(level, title)
            continue

        if _EXAMPLE_START_COMMENT_RE.match(line):
            _flush_table()
            _flush_bullet()
            _flush_para()
            html_example_depth += 1
            continue

        if _EXAMPLE_END_COMMENT_RE.match(line):
            _flush_table()
            _flush_bullet()
            _flush_para()
            if html_example_depth == 0:
                violations.append(
                    GuidanceLintViolation(
                        path=path_str,
                        line=lineno,
                        kind="unmatched_example_end",
                        message="Found <!-- example:end --> without matching <!-- example:start -->",
                        snippet=stripped,
                    )
                )
            else:
                html_example_depth -= 1
            continue

        fence_m = _FENCE_RE.match(line)
        if fence_m:
            _flush_table()
            _flush_bullet()
            _flush_para()
            fence_marker = fence_m.group(1)
            info = fence_m.group(2).strip().lower()
            info_tokens = info.split()
            fence_lang = info_tokens[0] if info_tokens else ""
            fence_is_example = _in_example() or ("example" in info_tokens)
            fence_buf = []
            continue

        heading_m = _ATX_HEADING_RE.match(line)
        if heading_m:
            _flush_table()
            _flush_bullet()
            _flush_para()
            _apply_heading(len(heading_m.group(1)), heading_m.group(2).strip())
            continue

        if _in_example():
            _flush_table()
            _flush_bullet()
            _flush_para()
            continue

        if not stripped:
            _flush_table()
            _flush_bullet()
            _flush_para()
            continue

        if _is_table_line(line):
            _flush_bullet()
            _flush_para()
            table_buf.append((lineno, line))
            continue
        _flush_table()

        bullet_m = _LIST_ITEM_RE.match(line)
        if bullet_m:
            _flush_bullet()
            _flush_para()
            bullet_indent = len(bullet_m.group(1))
            bullet_buf.append((lineno, bullet_m.group(2)))
            continue

        if bullet_buf:
            leading_ws = len(line) - len(line.lstrip(" "))
            if leading_ws > bullet_indent or leading_ws >= 2:
                bullet_buf.append((lineno, stripped))
                continue
            _flush_bullet()

        para_buf.append((lineno, line))

    _flush_table()
    _flush_bullet()
    _flush_para()

    if html_example_depth > 0:
        violations.append(
            GuidanceLintViolation(
                path=path_str,
                line=len(all_lines) or 1,
                kind="unclosed_example_block",
                message="Unclosed <!-- example:start --> block (missing <!-- example:end -->)",
                snippet="<!-- example:start -->",
            )
        )

    return violations


def lint_guidance_files(
    paths: Sequence[Path | str] | None = None,
    *,
    repo_root: Path | None = None,
) -> GuidanceLintResult:
    """Lint parity guidance Markdown files for unlabelled use-to-metric pairings."""
    root = repo_root or Path.cwd()
    targets = (
        [Path(p) for p in paths]
        if paths is not None and len(paths) > 0
        else discover_parity_guidance_files(root)
    )
    checked: list[str] = []
    violations: list[GuidanceLintViolation] = []
    for target in targets:
        if not target.is_file():
            raise FileNotFoundError(f"Guidance file not found: {target}")
        checked.append(str(target))
        text = target.read_text(encoding="utf-8")
        violations.extend(lint_guidance_text(text, path=target))
    return GuidanceLintResult(
        ok=len(violations) == 0,
        files_checked=tuple(checked),
        violations=tuple(violations),
    )
