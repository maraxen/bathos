"""Deterministic example-block lint for parity guidance Markdown docs (WP34).

Implements Spec 261123 §3.6 (line 980) and §12.2 WP34:
Use-to-metric pairings may appear in parity guidance documents ONLY inside blocks
explicitly labelled ``"Example"`` (ATX heading ``## Example...`` / ``### Example...``,
blockquote ``> **Example**``, or explicit ``<!-- example:start -->`` ...
``<!-- example:end -->`` block, or fenced block tagged ``example``).

Catches unlabelled lookup tables, unlabelled bullet/list mappings, unlabelled
prescriptive prose pairings, and unlabelled concrete ``[[use]]`` TOML blocks,
while allowing independent metric definitions, parity-kind schema tables, and
properly labelled Example blocks.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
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
_EXAMPLE_HEADING_RE = re.compile(
    r"^(?:examples?\b(?:\s+\d+)?(?:\s*[:—-])?|\S.*?[:—-]\s*examples?\b|.*\(\s*examples?\s*\))",
    re.IGNORECASE,
)
_BLOCKQUOTE_LINE_RE = re.compile(r"^\s*>")
_BLOCKQUOTE_EXAMPLE_START_RE = re.compile(
    r"^\s*>\s*(?:\*\*|__|_)?examples?(?:\*\*|__|_)?(?:\s+\d+)?\s*(?:[:—-]|\b)",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)(.*)$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$")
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
    r"exact_match|bitwise_equal|"
    r"np\.allclose|torch\.allclose|jnp\.allclose"
    r")\b",
    re.IGNORECASE,
)

_PRESCRIPTIVE_PAIRING_RE = re.compile(
    r"\b(?:"
    r"use|using|choose|choosing|pick|picking|select|selecting|"
    r"prefer|preferring|recommend(?:ed|ing)?|default(?:s|ing)?\s+to|"
    r"apply|applying|pair(?:ed|ing)?(?:\s+with)?|map(?:s|ped|ping)?\s+to|"
    r"bind(?:s|ing)?(?:\s+to)?|grade\s+(?:with|using)|measure\s+(?:with|using)|"
    r"compare\s+(?:with|using)|evaluate\s+(?:with|using)|"
    r"requires?|should\s+use|must\s+use|is\s+measured\s+by|is\s+graded\s+with|"
    r"for\s+[a-z0-9_ -]+,\s*(?:use|choose|pick|prefer|apply)"
    r")\b",
    re.IGNORECASE,
)

_MAPPING_SPLIT_RE = re.compile(r"(?:->|=>|→|:(?:\s|$)|\s—\s|\s--\s)")
_ARROW_MAPPING_RE = re.compile(r"(?:->|=>|→)")
_BULLET_METRIC_DEF_START_RE = re.compile(
    r"^`?(?:" + _METRIC_NAME_RE.pattern + r")`?\s*(?::|—|-|\()",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_TOML_METRIC_FIELD_RE = re.compile(r"^\s*metric\s*=\s*(.+)$")
_TOML_USE_CONTEXT_FIELD_RE = re.compile(r"^\s*(?:output_type|purpose|quantity)\s*=\s*(.+)$")
_PLACEHOLDER_ONLY_RE = re.compile(r'^[\s{"\']*<[^>]+>[\s}"\']*$')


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


def _check_table_block(
    *,
    table_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    if len(table_lines) < 2 or not _TABLE_SEP_RE.match(table_lines[1][1]):
        return []

    violations: list[GuidanceLintViolation] = []
    header_lineno, header_raw = table_lines[0]
    header_cells = _split_table_cells(header_raw)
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

    for lineno, row_raw in table_lines[2:]:
        cells = _split_table_cells(row_raw)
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


def _check_toml_fence_lines(
    *,
    fence_lines: list[tuple[int, str]],
    path_str: str,
) -> list[GuidanceLintViolation]:
    """Detect concrete ``[[use]]`` blocks pairing output_type/purpose with metric outside Example blocks."""
    violations: list[GuidanceLintViolation] = []
    in_use_block = False
    use_start_line = 0
    has_context = False
    metric_line: tuple[int, str] | None = None

    def _flush() -> None:
        if in_use_block and has_context and metric_line is not None:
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
        if stripped.startswith("[[") or (
            stripped.startswith("[") and not stripped.startswith("[[")
        ):
            _flush()
            in_use_block = stripped.startswith("[[use]]")
            use_start_line = lineno
            has_context = False
            metric_line = None
            continue
        if not in_use_block or not stripped or stripped.startswith("#"):
            continue
        ctx_m = _TOML_USE_CONTEXT_FIELD_RE.match(stripped)
        if (
            ctx_m
            and not _PLACEHOLDER_ONLY_RE.match(ctx_m.group(1))
            and (_USE_CONCEPT_RE.search(ctx_m.group(1)) or stripped.startswith("output_type"))
        ):
            has_context = True
        met_m = _TOML_METRIC_FIELD_RE.match(stripped)
        if (
            met_m
            and not _PLACEHOLDER_ONLY_RE.match(met_m.group(1))
            and _METRIC_NAME_RE.search(met_m.group(1))
        ):
            metric_line = (lineno, raw)

    _flush()
    return violations


def _is_pure_metric_definition_bullet(text: str) -> bool:
    """Return True if a bullet is defining a metric by itself rather than pairing it with a use."""
    if not _BULLET_METRIC_DEF_START_RE.match(text.strip()):
        return False
    return not _PRESCRIPTIVE_PAIRING_RE.search(text)


def _check_bullet_line(lineno: int, content: str, path_str: str) -> list[GuidanceLintViolation]:
    if "references/" in content and "→" in content:
        return []
    if _is_pure_metric_definition_bullet(content):
        return []
    if not (_USE_CONCEPT_RE.search(content) and _METRIC_NAME_RE.search(content)):
        return []

    # Case 1: Explicit LHS <sep> RHS mapping (e.g. `logits -> max_abs_diff`, `**Rankings:** spearman_rho`).
    split_m = _MAPPING_SPLIT_RE.search(content)
    if split_m is not None:
        lhs = content[: split_m.start()]
        rhs = content[split_m.end() :]
        if _USE_CONCEPT_RE.search(lhs) and _METRIC_NAME_RE.search(rhs):
            return [
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_bullet_pairing",
                    message=(
                        "Bullet item pairs a parity use/output with a comparison metric outside an 'Example' block"
                    ),
                    snippet=content.strip(),
                )
            ]

    # Case 2: Prescriptive/imperative pairing inside a bullet sentence.
    for sentence in _SENTENCE_SPLIT_RE.split(content):
        if (
            _USE_CONCEPT_RE.search(sentence)
            and _METRIC_NAME_RE.search(sentence)
            and _PRESCRIPTIVE_PAIRING_RE.search(sentence)
        ):
            return [
                GuidanceLintViolation(
                    path=path_str,
                    line=lineno,
                    kind="unlabelled_bullet_pairing",
                    message=(
                        "Bullet item pairs a parity use/output with a comparison metric outside an 'Example' block"
                    ),
                    snippet=content.strip(),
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
    # Track character offsets so violations report the line where the offending sentence starts.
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
    table_buf: list[tuple[int, str]] = []
    para_buf: list[tuple[int, str]] = []

    def _in_example() -> bool:
        return html_example_depth > 0 or example_heading_level is not None or in_blockquote_example

    def _flush_table() -> None:
        nonlocal table_buf
        if table_buf:
            violations.extend(_check_table_block(table_lines=table_buf, path_str=path_str))
            table_buf = []

    def _flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            violations.extend(_check_prose_paragraph(para_lines=para_buf, path_str=path_str))
            para_buf = []

    for idx, raw in enumerate(body_lines):
        lineno = start_lineno + idx
        stripped = raw.strip()

        if fence_marker is not None:
            close_m = _FENCE_RE.match(raw)
            if (
                close_m
                and close_m.group(1)[0] == fence_marker[0]
                and len(close_m.group(1)) >= len(fence_marker)
            ):
                if not fence_is_example and fence_lang == "toml":
                    violations.extend(
                        _check_toml_fence_lines(fence_lines=fence_buf, path_str=path_str)
                    )
                fence_marker = None
                fence_is_example = False
                fence_lang = ""
                fence_buf = []
                continue
            fence_buf.append((lineno, raw))
            continue

        if _EXAMPLE_START_COMMENT_RE.match(raw):
            _flush_table()
            _flush_para()
            html_example_depth += 1
            continue

        if _EXAMPLE_END_COMMENT_RE.match(raw):
            _flush_table()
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

        fence_m = _FENCE_RE.match(raw)
        if fence_m:
            _flush_table()
            _flush_para()
            in_blockquote_example = False
            fence_marker = fence_m.group(1)
            info = fence_m.group(2).strip().lower()
            info_tokens = info.split()
            fence_lang = info_tokens[0] if info_tokens else ""
            fence_is_example = _in_example() or ("example" in info_tokens)
            fence_buf = []
            continue

        heading_m = _ATX_HEADING_RE.match(raw)
        if heading_m:
            _flush_table()
            _flush_para()
            in_blockquote_example = False
            level = len(heading_m.group(1))
            title = heading_m.group(2).strip()
            if _EXAMPLE_HEADING_RE.match(title):
                if example_heading_level is None or level <= example_heading_level:
                    example_heading_level = level
            elif example_heading_level is not None and level <= example_heading_level:
                example_heading_level = None
            continue

        if _BLOCKQUOTE_LINE_RE.match(raw):
            _flush_table()
            _flush_para()
            if not in_blockquote_example and _BLOCKQUOTE_EXAMPLE_START_RE.match(raw):
                in_blockquote_example = True
            continue
        else:
            in_blockquote_example = False

        if _in_example():
            _flush_table()
            _flush_para()
            continue

        if not stripped:
            _flush_table()
            _flush_para()
            continue

        if _is_table_line(raw):
            _flush_para()
            table_buf.append((lineno, raw))
            continue
        _flush_table()

        bullet_m = _LIST_ITEM_RE.match(raw)
        if bullet_m:
            _flush_para()
            violations.extend(_check_bullet_line(lineno, bullet_m.group(1), path_str))
            continue

        para_buf.append((lineno, raw))

    _flush_table()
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
