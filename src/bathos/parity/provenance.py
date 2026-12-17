"""Port provenance, D3 clean-room projection, spec chain, and zero-import AST scanner (WP22).

Implements Spec 261123 §5.1, §8.2, §12.2 WP22, and Sprint 150 D1/D3:
- Implementer-visible redaction/projection of clean-room declarations and OD7 per-component counts.
- Append-only ``spec_sha256`` chain verification across superseded declaration revisions.
- Pure-stdlib zero-import AST scanner for ``__provenance__`` declarations (matching both
  ``xtrax.provenance.Provenance(...)`` call syntax and dict literals, including ``clean_room``)
  without ever importing ``xtrax`` or target modules (§8.2).
- Heuristic port-origin cue detection and clean-room contradiction checks for ``bth lint``.
"""

from __future__ import annotations

import ast
import copy
import io
import re
import tokenize
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from bathos.parity.schema import PROVENANCE_RELATIONSHIPS, ValidationIssue
from bathos.walk import iter_project_files

PORT_PROVENANCE_RELATIONSHIPS: frozenset[str] = PROVENANCE_RELATIONSHIPS
_PROVENANCE_ATTR = "__provenance__"
_PROVENANCE_FIELD_NAMES = frozenset(
    {"upstream", "relationship", "revision", "licence", "waiver_reason"}
)
_SPDX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-+]*$")

_VERIFIER_ONLY_PROVENANCE_KEYS = frozenset(
    {"verifier_sessions", "live_reference", "verifier_only_toml_path"}
)
_VERIFIER_ONLY_IDENTITY_KEYS = frozenset({"entrypoint", "checkout", "local_path", "command", "env"})
_CLEANROOM_MARKER_KEYS = frozenset(
    {
        "spec_sha256",
        "spec_author",
        "implementer_sessions",
        "deny_policy_sha256",
        "level_claimed",
        "verifier_only_toml_sha256",
    }
)

# Anchored origin phrases in docstrings/comments so networking/CLI prose ("TCP ports") never fires.
_PORT_CUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "origin_phrase",
        re.compile(
            r"\b(?:ported|copied|adapted|vendored|translated)\s+from\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ports_from_phrase",
        re.compile(
            r"\bports?\s+(?:the\s+)?[A-Za-z_][A-Za-z0-9_.\-]{1,60}\s+from\b",
            re.IGNORECASE,
        ),
    ),
    (
        "clean_room_origin",
        re.compile(
            r"\bclean[- ]room\s+(?:re-?implementation|port|clone|equivalent)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reimplementation_of",
        re.compile(
            r"\bre-?implementation\s+of\b",
            re.IGNORECASE,
        ),
    ),
)

_CLEANROOM_UPSTREAM_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "copied_or_ported_from",
        re.compile(
            r"\b(?:copied|ported|adapted|vendored)\s+from\b",
            re.IGNORECASE,
        ),
    ),
    (
        "upstream_file_line_ref",
        re.compile(
            r"\b[A-Za-z0-9_./-]+\.(?:py|rs|c|cc|cpp|h|hpp|jl|jax):L?\d+\b",
        ),
    ),
    (
        "github_blob_ref",
        re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/blob/", re.IGNORECASE),
    ),
)

Form = Literal["call", "dict", "header"]


@dataclass(frozen=True, slots=True)
class ScannedProvenance:
    """One parsed ``__provenance__`` declaration extracted via AST without importing."""

    path: Path
    module_name: str
    upstream: str
    relationship: str
    revision: str | None = None
    licence: str | None = None
    waiver_reason: str | None = None
    form: Form = "call"
    lineno: int = 1


def _is_clean_room_decl(data: Mapping[str, Any]) -> bool:
    parity = data.get("parity")
    if isinstance(parity, Mapping) and bool(parity.get("clean_room")):
        return True
    refs = data.get("reference")
    if isinstance(refs, list) and any(
        isinstance(r, Mapping) and bool(r.get("clean_room_required")) for r in refs
    ):
        return True
    prov = data.get("provenance")
    if not isinstance(prov, Mapping):
        return False
    if bool(prov.get("clean_room")):
        return True
    if any(k in prov for k in _CLEANROOM_MARKER_KEYS):
        return True
    mods = prov.get("modules")
    entries: list[Any] = []
    if isinstance(mods, list):
        entries.extend(mods)
    elif isinstance(mods, Mapping):
        entries.extend(mods.values())
    for key, val in prov.items():
        if key != "modules" and isinstance(val, Mapping):
            entries.append(val)
    return any(isinstance(e, Mapping) and e.get("relationship") == "clean_room" for e in entries)


def project_implementer_view(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied declaration safe for implementer worktrees (§5.1, D3).

    Strips verifier-only secrets (``verifier_sessions``, ``live_reference``,
    ``verifier_only_toml_path``, ``[[component]].reference_seam``, and live-reference
    locators in ``[[reference]].identity``) while preserving implementer-visible fields
    (``spec_sha256``, ``spec_author``, ``implementer_sessions``, ``deny_policy_sha256``,
    ``level_claimed``, ``verifier_only_toml_sha256``, ``modules``).
    """
    projected: dict[str, Any] = copy.deepcopy(dict(data))
    clean_room = _is_clean_room_decl(projected)

    prov = projected.get("provenance")
    if isinstance(prov, dict):
        for secret_key in _VERIFIER_ONLY_PROVENANCE_KEYS:
            prov.pop(secret_key, None)

    if clean_room:
        projected.pop("reference_settings", None)
        cell_plans = projected.get("cell_plan")
        if isinstance(cell_plans, list):
            for plan in cell_plans:
                if isinstance(plan, dict):
                    plan.pop("discrepancy_id", None)
                    plan.pop("discrepancy_ids", None)
                    plan.pop("incompatibility", None)
        comps = projected.get("component")
        if isinstance(comps, list):
            for comp in comps:
                if isinstance(comp, dict):
                    comp.pop("reference_seam", None)
        refs = projected.get("reference")
        if isinstance(refs, list):
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                ident = ref.get("identity")
                if isinstance(ident, dict) and ref.get("kind") in (
                    "upstream_live",
                    "reference_implementation",
                ):
                    for key in _VERIFIER_ONLY_IDENTITY_KEYS:
                        ident.pop(key, None)

    return projected


def project_implementer_result(
    result_or_report: Mapping[str, Any],
    *,
    released_cells: Iterable[str] | None = None,
    release_judgement_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Project a parity result/report for implementer visibility (OD7).

    By default, implementers see pass/fail/other counts per component only.
    Per-cell detail is included solely for ``cell_id`` values explicitly released
    via a judgement record.
    """
    released_set = {str(c) for c in (released_cells or ())}
    if release_judgement_ids:
        released_set |= {str(c) for c in release_judgement_ids}

    component_counts: dict[str, dict[str, int]] = {}
    released_details: list[dict[str, Any]] = []

    raw_cells = result_or_report.get("cells")
    if isinstance(raw_cells, list):
        for cell in raw_cells:
            if not isinstance(cell, Mapping):
                continue
            comp_id = str(cell.get("component_id") or cell.get("component") or "__root__")
            bucket = component_counts.setdefault(comp_id, {"pass": 0, "fail": 0, "other": 0})
            verdict = str(cell.get("verdict") or "")
            if verdict == "pass":
                bucket["pass"] += 1
            elif verdict == "fail":
                bucket["fail"] += 1
            else:
                bucket["other"] += 1

            cid = str(cell.get("cell_id") or "")
            if cid and cid in released_set:
                detail = copy.deepcopy(dict(cell))
                if release_judgement_ids and cid in release_judgement_ids:
                    detail["released_by_judgement"] = release_judgement_ids[cid]
                released_details.append(detail)

    out: dict[str, Any] = {
        "record_id": result_or_report.get("record_id", ""),
        "component_counts": component_counts,
        "released_cell_count": len(released_details),
    }
    if released_details:
        out["released_cells"] = released_details
    return out


def extract_spec_sha256_chain(decl: Mapping[str, Any]) -> list[str]:
    """Return ``provenance.spec_sha256`` as a list of strings, or ``[]`` when absent."""
    prov = decl.get("provenance")
    if not isinstance(prov, Mapping):
        return []
    raw = prov.get("spec_sha256")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def check_spec_sha256_append_only(
    prior_spec_shas: Sequence[str],
    current_spec_shas: Sequence[str],
    *,
    prior_label: str = "prior declaration",
) -> list[ValidationIssue]:
    """Verify ``current_spec_shas`` preserves ``prior_spec_shas`` as an exact prefix (§5.1)."""
    prior = list(prior_spec_shas)
    current = list(current_spec_shas)
    if not prior:
        return []
    if len(current) < len(prior) or current[: len(prior)] != prior:
        return [
            ValidationIssue(
                "provenance.spec_sha256",
                "G02_SPEC_SHA256_NOT_APPEND_ONLY",
                f"provenance.spec_sha256 must be append-only across {prior_label}: "
                f"expected prefix {prior!r}, got {current!r} (§5.1)",
            )
        ]
    return []


def _blank(value: str | None) -> bool:
    return not isinstance(value, str) or not value.strip()


def _literal_str_or_none(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, str)):
        return node.value
    raise ValueError("provenance fields must be string literals or None")


def _is_provenance_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "Provenance"
    return isinstance(func, ast.Attribute) and func.attr == "Provenance"


def _fields_from_ast_value(value: ast.expr) -> tuple[dict[str, str | None], Form]:
    if isinstance(value, ast.Dict):
        fields: dict[str, str | None] = {}
        for key, item in zip(value.keys, value.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                raise ValueError("provenance fields must be string literals or None")
            fields[key.value] = _literal_str_or_none(item)
        form: Form = "dict"
    elif isinstance(value, ast.Call) and _is_provenance_call(value):
        if value.args:
            raise ValueError("provenance arguments must be keywords")
        fields = {}
        for kw in value.keywords:
            if kw.arg is None:
                raise ValueError("provenance arguments must be keywords")
            fields[kw.arg] = _literal_str_or_none(kw.value)
        form = "call"
    else:
        raise ValueError("expected a Provenance(...) call or a dict literal")

    unknown = sorted(set(fields) - _PROVENANCE_FIELD_NAMES)
    if unknown:
        raise ValueError(f"unknown provenance fields: {unknown}")
    return fields, form


def _validate_scanned_fields(fields: Mapping[str, str | None]) -> dict[str, str | None]:
    upstream_raw = fields.get("upstream")
    if _blank(upstream_raw):
        raise ValueError("upstream is required")
    assert isinstance(upstream_raw, str)
    upstream = upstream_raw.strip()

    rel_raw = fields.get("relationship")
    rel = rel_raw.strip() if isinstance(rel_raw, str) else ""
    if rel not in PORT_PROVENANCE_RELATIONSHIPS:
        raise ValueError(
            f"relationship must be one of {sorted(PORT_PROVENANCE_RELATIONSHIPS)}, got {rel!r}"
        )

    rev_raw = fields.get("revision")
    lic_raw = fields.get("licence")
    waiver_raw = fields.get("waiver_reason")

    missing: list[str] = []
    if _blank(rev_raw):
        missing.append("revision")
    if _blank(lic_raw):
        missing.append("licence")
    if missing and _blank(waiver_raw):
        if len(missing) == 2:
            raise ValueError("revision and licence are required unless waiver_reason is set")
        raise ValueError(f"{missing[0]} is required unless waiver_reason is set")

    licence = lic_raw.strip() if isinstance(lic_raw, str) and lic_raw.strip() else None
    if licence is not None and _SPDX_ID_RE.fullmatch(licence) is None:
        raise ValueError(f"licence must be an SPDX id, got {licence!r}")

    revision = rev_raw.strip() if isinstance(rev_raw, str) and rev_raw.strip() else None
    waiver = waiver_raw.strip() if isinstance(waiver_raw, str) and waiver_raw.strip() else None

    return {
        "upstream": upstream,
        "relationship": rel,
        "revision": revision,
        "licence": licence,
        "waiver_reason": waiver,
    }


def _module_name_for_path(project_root: Path, path: Path) -> str:
    try:
        rel = path.relative_to(project_root)
    except ValueError:
        return path.stem
    parts = list(rel.with_suffix("").parts)
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else path.stem


def _scan_rust_raw_string(source: str, idx: int) -> tuple[int, int] | None:
    """If *source* at *idx* starts a Rust raw string (`r#"..."#`, `br#"..."#`, `cr#"..."#`), return ``(end_idx, newlines)``."""
    n = len(source)
    if idx > 0 and (source[idx - 1].isalnum() or source[idx - 1] == "_"):
        return None
    if source.startswith(("br", "cr"), idx):
        pos = idx + 2
    elif source[idx] == "r":
        pos = idx + 1
    else:
        return None
    hashes = 0
    while pos < n and source[pos] == "#":
        hashes += 1
        pos += 1
    if pos >= n or source[pos] != '"':
        return None
    pos += 1
    newlines = 0
    closing = '"' + ("#" * hashes)
    while pos < n:
        if source[pos] == "\n":
            newlines += 1
            pos += 1
            continue
        if source.startswith(closing, pos):
            return pos + len(closing), newlines
        pos += 1
    return n, newlines


def _scan_rust_quoted_string(source: str, idx: int) -> tuple[int, int] | None:
    """If *source* at *idx* starts a Rust ``"..."``, ``b"..."``, or ``c"..."`` string, return ``(end_idx, newlines)``."""
    n = len(source)
    if source[idx] == '"':
        pos = idx + 1
    elif source.startswith(('b"', 'c"'), idx) and (
        idx == 0 or not (source[idx - 1].isalnum() or source[idx - 1] == "_")
    ):
        pos = idx + 2
    else:
        return None
    newlines = 0
    while pos < n:
        ch = source[pos]
        if ch == "\\":
            if pos + 1 < n and source[pos + 1] == "\n":
                newlines += 1
            pos += 2
            continue
        if ch == "\n":
            newlines += 1
        if ch == '"':
            return pos + 1, newlines
        pos += 1
    return n, newlines


def _scan_rust_char_literal(source: str, idx: int) -> int | None:
    """If *source* at *idx* starts a Rust char literal (not a lifetime `'a`), return end index."""
    n = len(source)
    if source[idx] != "'":
        return None
    if idx + 1 >= n:
        return None
    if source[idx + 1] == "\\":
        pos = idx + 2
        if pos >= n or source[pos] == "\n":
            return None
        pos += 1
        limit = min(n, pos + 16)
        while pos < limit:
            if source[pos] == "\n":
                return None
            if source[pos] == "'":
                return pos + 1
            pos += 1
        return None
    if (
        idx + 2 < n
        and source[idx + 1] != "'"
        and source[idx + 1] != "\n"
        and source[idx + 2] == "'"
    ):
        return idx + 3
    return None


def _iter_rust_comments(source: str) -> list[tuple[int, str]]:
    """Lex Rust comments (`//`, `//!`, `///`, nested `/* ... */`), ignoring string/char literals."""
    chunks: list[tuple[int, str]] = []
    n = len(source)
    i = 0
    lineno = 1
    while i < n:
        raw_res = _scan_rust_raw_string(source, i)
        if raw_res is not None:
            i, nl = raw_res
            lineno += nl
            continue
        str_res = _scan_rust_quoted_string(source, i)
        if str_res is not None:
            i, nl = str_res
            lineno += nl
            continue
        char_end = _scan_rust_char_literal(source, i)
        if char_end is not None:
            i = char_end
            continue
        if source.startswith("//", i):
            end = source.find("\n", i)
            if end == -1:
                end = n
            chunks.append((lineno, source[i:end]))
            i = end
            continue
        if source.startswith("/*", i):
            depth = 1
            cur_line = lineno
            line_start = i
            i += 2
            while i < n and depth > 0:
                if source.startswith("/*", i):
                    depth += 1
                    i += 2
                elif source.startswith("*/", i):
                    depth -= 1
                    i += 2
                elif source[i] == "\n":
                    chunks.append((cur_line, source[line_start:i]))
                    i += 1
                    lineno += 1
                    cur_line = lineno
                    line_start = i
                else:
                    i += 1
            if line_start < i:
                chunks.append((cur_line, source[line_start:i]))
            continue
        if source[i] == "\n":
            lineno += 1
        i += 1
    return chunks


_RUST_KV_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*([:=])\s*")


def _parse_rust_kv_fields(text: str) -> dict[str, str | None]:
    import json

    stripped = text.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("expected JSON object in @provenance header")
        fields: dict[str, str | None] = {}
        for k, v in parsed.items():
            if not isinstance(k, str) or (v is not None and not isinstance(v, str)):
                raise ValueError("provenance fields must be string literals or None")
            fields[k] = v
        unknown = sorted(set(fields) - _PROVENANCE_FIELD_NAMES)
        if unknown:
            raise ValueError(f"unknown provenance fields: {unknown}")
        return fields

    fields = {}
    pos = 0
    n = len(stripped)
    while pos < n:
        while pos < n and (stripped[pos].isspace() or stripped[pos] in (",", ";")):
            pos += 1
        if pos >= n:
            break
        m = _RUST_KV_KEY_RE.match(stripped[pos:])
        if m is None:
            raise ValueError(
                f"unexpected token in @provenance header near {stripped[pos : pos + 24]!r}"
            )
        key = m.group(1)
        pos += m.end()
        if pos >= n:
            raise ValueError(f"missing value for provenance field {key!r}")
        ch = stripped[pos]
        if ch in ('"', "'"):
            quote = ch
            pos += 1
            buf: list[str] = []
            closed = False
            while pos < n:
                c = stripped[pos]
                if c == "\\" and pos + 1 < n:
                    buf.append(stripped[pos + 1])
                    pos += 2
                    continue
                if c == quote:
                    pos += 1
                    closed = True
                    break
                buf.append(c)
                pos += 1
            if not closed:
                raise ValueError(f"unterminated string in @provenance field {key!r}")
            val: str | None = "".join(buf)
        else:
            end = pos
            while end < n and not stripped[end].isspace() and stripped[end] not in (",", ";"):
                end += 1
            token = stripped[pos:end]
            val = None if token in ("None", "null") else token
            pos = end
        fields[key] = val

    unknown = sorted(set(fields) - _PROVENANCE_FIELD_NAMES)
    if unknown:
        raise ValueError(f"unknown provenance fields: {unknown}")
    return fields


def _strip_rust_comment_line(raw: str) -> tuple[bool, str]:
    """Return ``(is_inner_doc, cleaned_text)`` for one Rust comment chunk line."""
    s = raw.lstrip()
    if s.startswith("//!"):
        return True, s[3:].strip()
    if s.startswith("/*!"):
        body = s[3:]
        if body.endswith("*/"):
            body = body[:-2]
        return True, body.strip()
    if s.startswith("///"):
        return False, s[3:].strip()
    if s.startswith("//"):
        return False, s[2:].strip()
    if s.startswith("/*"):
        body = s[2:]
        if body.endswith("*/"):
            body = body[:-2]
        return False, body.strip()
    if s.endswith("*/"):
        s = s[:-2].rstrip()
    if s.startswith("*"):
        s = s[1:].strip()
    return False, s.strip()


def parse_rust_provenance(
    source: str,
    *,
    path: Path | str = "<memory>",
    module_name: str = "",
) -> ScannedProvenance | None:
    """Parse ``//! @provenance`` headers from Rust *source* via dedicated comment lexer (never Python AST)."""
    fpath = Path(path)
    comments = _iter_rust_comments(source)
    headers: list[tuple[int, str]] = []
    idx = 0
    while idx < len(comments):
        lineno, raw_text = comments[idx]
        is_inner, cleaned = _strip_rust_comment_line(raw_text)
        if not is_inner and raw_text.lstrip().startswith("*") and headers:
            # Continuation line inside a /*! ... */ block is only handled below.
            idx += 1
            continue
        if (
            is_inner
            and not cleaned
            and raw_text.lstrip().startswith("/*!")
            and not raw_text.rstrip().endswith("*/")
        ):
            prev_line = lineno
            probe = idx + 1
            while probe < len(comments):
                p_line, p_raw = comments[probe]
                if p_line != prev_line + 1:
                    break
                _, p_cleaned = _strip_rust_comment_line(p_raw)
                prev_line = p_line
                if p_cleaned and re.match(r"^@provenance(?:\b|$)", p_cleaned):
                    is_inner = True
                    cleaned = p_cleaned
                    lineno = p_line
                    raw_text = "/*! " + p_raw.lstrip()
                    idx = probe
                    break
                if p_raw.rstrip().endswith("*/") or p_cleaned:
                    break
                probe += 1
        if is_inner and re.match(r"^@provenance(?:\b|$)", cleaned):
            tail = cleaned[len("@provenance") :].lstrip(" :\t")
            parts: list[str] = [tail] if tail else []
            prev_line = lineno
            in_block = raw_text.lstrip().startswith("/*!") and not raw_text.rstrip().endswith("*/")
            j = idx + 1
            while j < len(comments):
                next_line, next_raw = comments[j]
                if next_line != prev_line + 1:
                    break
                next_inner, next_cleaned = _strip_rust_comment_line(next_raw)
                if not in_block and not next_inner:
                    break
                if in_block and next_raw.rstrip().endswith("*/"):
                    if (
                        next_cleaned
                        and not re.match(r"^@provenance(?:\b|$)", next_cleaned)
                        and (
                            _RUST_KV_KEY_RE.match(next_cleaned)
                            or (parts and parts[0].lstrip().startswith("{"))
                        )
                    ):
                        parts.append(next_cleaned)
                    j += 1
                    break
                if not next_cleaned:
                    break
                if re.match(r"^@provenance(?:\b|$)", next_cleaned):
                    break
                if (
                    _RUST_KV_KEY_RE.match(next_cleaned)
                    or (parts and parts[0].lstrip().startswith("{"))
                    or (not parts and next_cleaned.startswith("{"))
                ):
                    parts.append(next_cleaned)
                    prev_line = next_line
                    j += 1
                    continue
                break
            headers.append((lineno, " ".join(parts)))
            idx = j
            continue
        idx += 1

    if not headers:
        return None
    if len(headers) > 1:
        raise ValueError("multiple @provenance headers")
    header_lineno, body_text = headers[0]
    raw_fields = _parse_rust_kv_fields(body_text)
    clean = _validate_scanned_fields(raw_fields)
    return ScannedProvenance(
        path=fpath,
        module_name=module_name or fpath.stem,
        upstream=str(clean["upstream"]),
        relationship=str(clean["relationship"]),
        revision=clean["revision"],
        licence=clean["licence"],
        waiver_reason=clean["waiver_reason"],
        form="header",
        lineno=header_lineno,
    )


def parse_module_provenance(
    source: str,
    *,
    path: Path | str = "<memory>",
    module_name: str = "",
) -> ScannedProvenance | None:
    """Parse ``__provenance__`` from Python *source* via stdlib ``ast`` only (zero imports)."""
    fpath = Path(path)
    tree = ast.parse(source, filename=str(fpath))
    matches: list[tuple[ast.expr, int]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if _PROVENANCE_ATTR in names:
                matches.append((node.value, node.lineno))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name) and node.target.id == _PROVENANCE_ATTR:
                matches.append((node.value, node.lineno))
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError("multiple __provenance__ assignments")
    expr, lineno = matches[0]
    raw_fields, form = _fields_from_ast_value(expr)
    clean = _validate_scanned_fields(raw_fields)
    return ScannedProvenance(
        path=fpath,
        module_name=module_name or fpath.stem,
        upstream=str(clean["upstream"]),
        relationship=str(clean["relationship"]),
        revision=clean["revision"],
        licence=clean["licence"],
        waiver_reason=clean["waiver_reason"],
        form=form,
        lineno=lineno,
    )


def _is_excluded_scan_path(project_root: Path, path: Path, *, exclude_tests: bool) -> bool:
    try:
        rel_parts = path.relative_to(project_root).parts
    except ValueError:
        rel_parts = path.parts
    if not rel_parts:
        return False
    if rel_parts[0] in ("build", "dist", ".eggs", "target"):
        return True
    return bool(
        exclude_tests
        and (
            rel_parts[0] in ("tests", "test")
            or (len(rel_parts) >= 2 and rel_parts[:2] == ("scripts", "scratch"))
        )
    )


def scan_repo_provenance(
    project_root: Path,
    *,
    exclude_tests: bool = False,
    extensions: Sequence[str] = (".py",),
) -> tuple[list[ScannedProvenance], list[tuple[Path, str]]]:
    """Scan modules under *project_root* for provenance declarations without importing or executing code."""
    root = Path(project_root)
    records: list[ScannedProvenance] = []
    errors: list[tuple[Path, str]] = []
    ext_tuple = tuple(extensions)
    if not ext_tuple:
        return records, errors
    for src_path in iter_project_files(
        root, ext_tuple, event_name="lint.provenance_boundary_pruned"
    ):
        if _is_excluded_scan_path(root, src_path, exclude_tests=exclude_tests):
            continue
        try:
            source = src_path.read_text(encoding="utf-8")
            mod_name = _module_name_for_path(root, src_path)
            if src_path.suffix == ".rs":
                rec = parse_rust_provenance(source, path=src_path, module_name=mod_name)
            else:
                rec = parse_module_provenance(source, path=src_path, module_name=mod_name)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            errors.append((src_path, str(exc)))
            continue
        if rec is not None:
            records.append(rec)
    return records, errors


def _iter_docstrings_and_comments(
    source: str,
    *,
    tree: ast.Module | None = None,
    path: Path | str | None = None,
    language: str | None = None,
) -> list[tuple[int, str]]:
    """Collect ``(lineno, text)`` for docstrings and comments (routing `.rs` to Rust lexer, never Python AST)."""
    if language == "rust" or (path is not None and str(path).endswith(".rs")):
        return _iter_rust_comments(source)

    chunks: list[tuple[int, str]] = []
    parsed_tree = tree
    if parsed_tree is None:
        try:
            parsed_tree = ast.parse(source)
        except SyntaxError:
            parsed_tree = None
    if parsed_tree is not None:
        for node in ast.walk(parsed_tree):
            if isinstance(
                node,
                ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
            ):
                doc = ast.get_docstring(node, clean=False)
                if doc:
                    lineno = (
                        node.body[0].lineno
                        if getattr(node, "body", None)
                        else getattr(node, "lineno", 1)
                    )
                    chunks.append((lineno, doc))

    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT:
                chunks.append((tok.start[0], tok.string))
    except (tokenize.TokenError, IndentationError):
        for idx, line in enumerate(source.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                chunks.append((idx, stripped))

    return chunks


def detect_undeclared_port_cues(
    source: str,
    *,
    tree: ast.Module | None = None,
    path: Path | str | None = None,
    language: str | None = None,
) -> list[tuple[int, str]]:
    """Detect port-origin phrasing in docstrings and comments (zero-import AST/tokenizer or Rust comment scan)."""
    hits: list[tuple[int, str]] = []
    seen_lines: set[int] = set()
    for lineno, text in _iter_docstrings_and_comments(
        source, tree=tree, path=path, language=language
    ):
        for cue_name, pattern in _PORT_CUE_PATTERNS:
            m = pattern.search(text)
            if m is not None and lineno not in seen_lines:
                seen_lines.add(lineno)
                hits.append((lineno, f"{cue_name}: {m.group(0)!r}"))
                break
    return hits


def find_cleanroom_source_contradictions(
    source: str,
    *,
    tree: ast.Module | None = None,
    path: Path | str | None = None,
    language: str | None = None,
) -> list[tuple[int, str]]:
    """Find upstream implementation leaks (file:line refs, copied/ported cues) in clean-room code."""
    hits: list[tuple[int, str]] = []
    for lineno, text in _iter_docstrings_and_comments(
        source, tree=tree, path=path, language=language
    ):
        for cue_name, pattern in _CLEANROOM_UPSTREAM_REF_PATTERNS:
            m = pattern.search(text)
            if m is not None:
                hits.append((lineno, f"{cue_name}: {m.group(0)!r}"))
    return hits


__all__ = [
    "PORT_PROVENANCE_RELATIONSHIPS",
    "ScannedProvenance",
    "check_spec_sha256_append_only",
    "detect_undeclared_port_cues",
    "extract_spec_sha256_chain",
    "find_cleanroom_source_contradictions",
    "parse_module_provenance",
    "parse_rust_provenance",
    "project_implementer_result",
    "project_implementer_view",
    "scan_repo_provenance",
]
