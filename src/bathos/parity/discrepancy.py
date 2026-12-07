"""Discrepancy register, checklist import, clean-room redaction, and transcription verification (WP44).

Implements Spec 261123 §3.3 (``published_values``), §3.14.2 (``*.discrepancies.bth.toml``),
§3.14.3 (``code_defect`` / ``policy_difference``), and §3.14.4 (clean-room redaction).
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.parity.declare import load_parsed_declaration
from bathos.parity.ledger import (
    KIND_DISCREPANCY,
    append_discrepancy_entry,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.schema import canonical_json, is_sha256_hex, resolve_authoritative_reference
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
)
from bathos.schema import Run

DISCREPANCY_KINDS: frozenset[str] = frozenset(
    {"contradiction", "omission", "ambiguity", "code_defect", "policy_difference"}
)
DEVIATION_DISCREPANCY_KINDS: frozenset[str] = frozenset({"code_defect", "policy_difference"})
DEVIATION_CATEGORIES: dict[str, str] = {
    "code_defect": "defect",
    "policy_difference": "policy",
}
REFERENCE_DEFECT_BEHAVIOURS: frozenset[str] = frozenset({"bug_compatible", "corrected"})
DISCREPANCY_SUFFIX = ".discrepancies.bth.toml"

_FILE_LINE_LOCATOR_RE = re.compile(
    r"(?:[\w./-]+\.(?:py|pyi|pyx|c|cc|cpp|h|hpp|rs|js|ts|go|jl)|(?:src|tests)/[\w./-]+)(?::\d+)?(?:@[0-9a-f]{6,40})?",
    re.IGNORECASE,
)
_BACKTICK_CODE_RE = re.compile(r"`[^`]+`")
_CODE_EXPR_RE = re.compile(
    r"\b(?:def|class|lambda|import|return)\s+[A-Za-z_]\w*"
    r"|\b(?:self|np|jnp|jax|torch)\.[A-Za-z_]\w*"
    r"|\b[a-z_][a-z0-9_]*_[a-z0-9_]+\([^)]*\)"
    r"|\b[A-Za-z_]\w*\.[A-Za-z_]\w*\([^)]*\)"
)


class DiscrepancyError(ValueError):
    """Raised when a discrepancy register or checklist import operation fails."""


class DiscrepancyLeakError(DiscrepancyError):
    """Raised when a redacted clean-room discrepancy view leaks code locators or expressions."""


@dataclass(frozen=True)
class RegisterDiscrepanciesResult:
    """Result of registering ``*.discrepancies.bth.toml`` entries in the parity ledger."""

    discrepancies_path: Path
    discrepancies_sha256: str
    entries_registered: int
    created_by_id: dict[str, str]


@dataclass(frozen=True)
class RedactedDiscrepancyView:
    """Implementer-safe clean-room discrepancy view (§3.14.4)."""

    document: dict[str, Any]
    implementer_view_sha256: str
    canonical_bytes: bytes


@dataclass(frozen=True)
class ChecklistImportResult:
    """Result of mapping a literature-parity checklist to ``*.discrepancies.bth.toml``."""

    discrepancies: list[dict[str, Any]]
    ours_defects: list[dict[str, Any]]
    matched_count: int
    toml_text: str
    out_path: Path | None


def discover_discrepancies_path(decl_path: Path | str) -> Path | None:
    """Return adjacent ``<stem>.discrepancies.bth.toml`` for *decl_path* if present."""
    dpath = Path(decl_path)
    name = dpath.name
    stem = name[: -len(".parity.bth.toml")] if name.endswith(".parity.bth.toml") else dpath.stem
    candidate = dpath.parent / f"{stem}{DISCREPANCY_SUFFIX}"
    return candidate if candidate.is_file() else None


def parse_discrepancies_toml(raw: bytes | str) -> dict[str, Any]:
    """Parse ``*.discrepancies.bth.toml`` bytes/text into a normalized mapping.

    Allows syntactically valid TOML with incomplete semantic fields on individual
    entries so G21 can grade them to ``fail(deviation_unevidenced)`` rather than
    crashing at load time.
    """
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise DiscrepancyError(f"Malformed discrepancies TOML: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise DiscrepancyError("Discrepancies TOML must decode to a table")
    raw_entries = parsed.get("discrepancy", [])
    if raw_entries is None:
        raw_entries = []
    if not isinstance(raw_entries, list) or not all(isinstance(item, Mapping) for item in raw_entries):
        raise DiscrepancyError("[[discrepancy]] must be an array of tables")
    entries = [dict(item) for item in raw_entries]
    out = dict(parsed)
    out["discrepancy"] = entries
    return out


def load_discrepancies(path: Path | str) -> tuple[bytes, dict[str, Any]]:
    """Read and parse ``*.discrepancies.bth.toml`` from disk."""
    p = Path(path)
    if not p.is_file():
        raise DiscrepancyError(f"Discrepancies file not found: {p}")
    raw = p.read_bytes()
    return raw, parse_discrepancies_toml(raw)


def load_discrepancies_from_store(store: ParityStore, sha256: str) -> dict[str, Any]:
    """Load and parse stored ``*.discrepancies.bth.toml`` bytes from *store*."""
    norm = sha256.strip().lower()
    if not is_sha256_hex(norm):
        raise DiscrepancyError(f"Invalid discrepancies_sha256: {sha256!r}")
    raw = store.get_bytes(norm)
    return parse_discrepancies_toml(raw)


def discrepancy_entry_sha256(entry: Mapping[str, Any]) -> str:
    """Canonical SHA-256 over a discrepancy entry excluding its mutable ``created`` stamp."""
    body = {k: v for k, v in entry.items() if k != "created"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        inner = ", ".join(_toml_value(x) for x in val)
        return f"[{inner}]"
    if isinstance(val, Mapping):
        parts = [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in val.items() if v is not None]
        return "{ " + ", ".join(parts) + " }"
    raise DiscrepancyError(f"Unsupported value type for TOML serialization: {type(val).__name__}")


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def serialize_discrepancies_toml(doc: Mapping[str, Any]) -> bytes:
    """Deterministically serialize a discrepancy register mapping to UTF-8 TOML bytes."""
    lines: list[str] = []
    for k, v in doc.items():
        if k == "discrepancy" or v is None:
            continue
        lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
    if lines and doc.get("discrepancy"):
        lines.append("")

    for idx, entry in enumerate(doc.get("discrepancy", [])):
        if idx > 0:
            lines.append("")
        lines.append("[[discrepancy]]")
        ordered_keys = [
            "id",
            "topic",
            "kind",
            "we_follow",
            "reason",
            "evidence",
            "reproduction_run_id",
            "our_test_run_id",
            "normal_cell_ids",
            "judgement_id",
            "created",
            "supersedes",
        ]
        seen: set[str] = set()
        nested_tables: list[tuple[str, Any]] = []
        for k in ordered_keys + [str(ek) for ek in entry if str(ek) not in ordered_keys]:
            if k in seen or k not in entry or entry[k] is None:
                continue
            seen.add(k)
            val = entry[k]
            if k == "locations" and isinstance(val, list) or isinstance(val, Mapping) and k in ("effect", "format_citation"):
                nested_tables.append((k, val))
            else:
                lines.append(f"{_toml_key(k)} = {_toml_value(val)}")
        for k, val in nested_tables:
            if k == "locations":
                for loc in val:
                    lines.append("[[discrepancy.locations]]")
                    for lk, lv in loc.items():
                        if lv is not None:
                            lines.append(f"{_toml_key(str(lk))} = {_toml_value(lv)}")
            elif isinstance(val, Mapping):
                lines.append(f"[discrepancy.{_toml_key(k)}]")
                for tk, tv in val.items():
                    if tv is not None:
                        lines.append(f"{_toml_key(str(tk))} = {_toml_value(tv)}")
    text = "\n".join(lines) + ("\n" if lines else "")
    return text.encode("utf-8")


def register_discrepancies(
    discrepancies_path: Path | str,
    *,
    record_id: str,
    parity_store: Path | str | None = None,
    decl_path: Path | str | None = None,
    write_toml: bool = True,
) -> RegisterDiscrepanciesResult:
    """Register ``[[discrepancy]]`` entries in the parity ledger and stamp ``created``.

    Appends a ``KIND_DISCREPANCY`` entry for each discrepancy entry whose content is not
    already recorded under ``(record_id, discrepancy_id)``, stores the TOML bytes in
    ``ParityStore``, and returns the resulting ``discrepancies_sha256``.
    """
    dpath = Path(discrepancies_path).resolve()
    raw_bytes, doc = load_discrepancies(dpath)
    anchor_dir = resolve_start_dir(Path(decl_path).resolve() if decl_path else dpath)
    store, _ = require_parity_store(explicit=parity_store, start_dir=anchor_dir)

    pair_key = ""
    if decl_path is not None:
        _, decl = load_parsed_declaration(Path(decl_path).resolve())
        pk = pair_identity_key(decl)
        pair_key = pair_key_string(pk) if pk[0] else ""

    existing_entries = [
        e for e in read_entries(store.root) if e.kind == KIND_DISCREPANCY and e.record_id == record_id
    ]
    latest_by_disc_id: dict[str, tuple[str, str]] = {}
    for e in existing_entries:
        try:
            pl = json.loads(e.payload)
        except (ValueError, TypeError):
            pl = {}
        did = str(pl.get("discrepancy_id", ""))
        esha = str(pl.get("entry_sha256", ""))
        if did:
            latest_by_disc_id[did] = (e.entry_id, esha)

    created_by_id: dict[str, str] = {}
    registered_count = 0
    mutated = False
    for entry in doc["discrepancy"]:
        did = str(entry.get("id", "")).strip()
        if not did:
            raise DiscrepancyError("Every [[discrepancy]] entry requires a non-empty 'id'")
        entry_sha = discrepancy_entry_sha256(entry)
        existing_created = str(entry.get("created", "")).strip()
        prior = latest_by_disc_id.get(did)
        if prior is not None and prior[1] == entry_sha and (not existing_created or existing_created == prior[0]):
            if existing_created != prior[0]:
                entry["created"] = prior[0]
                mutated = True
            created_by_id[did] = prior[0]
            continue
        supersedes = str(entry.get("supersedes", "")).strip() or (prior[0] if prior is not None else "")
        ledger_entry = append_discrepancy_entry(
            store,
            record_id=record_id,
            discrepancy_id=did,
            discrepancy_sha256=entry_sha,
            pair_key=pair_key,
            payload={
                "discrepancy_id": did,
                "entry_sha256": entry_sha,
                "kind": str(entry.get("kind", "")),
                "we_follow": str(entry.get("we_follow", "")),
            },
            supersedes=supersedes,
            store=store,
        )
        entry["created"] = ledger_entry.entry_id
        created_by_id[did] = ledger_entry.entry_id
        latest_by_disc_id[did] = (ledger_entry.entry_id, entry_sha)
        registered_count += 1
        mutated = True

    final_bytes = serialize_discrepancies_toml(doc) if (mutated and write_toml) else raw_bytes
    if mutated and write_toml:
        atomic_write_bytes(dpath, final_bytes)
    disc_sha = store.put_bytes(final_bytes)
    return RegisterDiscrepanciesResult(
        discrepancies_path=dpath,
        discrepancies_sha256=disc_sha,
        entries_registered=registered_count,
        created_by_id=created_by_id,
    )


def validate_discrepancy_entry(
    entry: Mapping[str, Any],
    *,
    references: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Return human-readable validation issues for one ``[[discrepancy]]`` entry."""
    issues: list[str] = []
    did = entry.get("id")
    if not isinstance(did, str) or not did.strip():
        issues.append("discrepancy missing non-empty 'id'")
    kind = entry.get("kind")
    if not isinstance(kind, str) or kind not in DISCREPANCY_KINDS:
        issues.append(f"discrepancy {did!r} has invalid kind {kind!r}")
    topic = entry.get("topic")
    if not isinstance(topic, str) or not topic.strip():
        issues.append(f"discrepancy {did!r} missing non-empty 'topic'")
    we_follow = entry.get("we_follow")
    if not isinstance(we_follow, str) or not we_follow.strip():
        issues.append(f"discrepancy {did!r} missing non-empty 'we_follow'")
    elif we_follow == "neither":
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            issues.append(f"discrepancy {did!r} has we_follow='neither' without non-empty 'reason'")
    elif references:
        ref_ids = {str(r.get("id")) for r in references if isinstance(r, Mapping) and r.get("id")}
        if we_follow not in ref_ids:
            issues.append(f"discrepancy {did!r} we_follow={we_follow!r} is not a declared reference id")
    return issues


def extract_discrepancy_evidence_roles(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Extract structured evidence roles from explicit fields and typed ``evidence[]`` tags."""
    repro_id = str(entry.get("reproduction_run_id", "")).strip() or None
    our_test_id = str(entry.get("our_test_run_id", "")).strip() or None
    normal_cell_ids: list[str] = []
    raw_normals = entry.get("normal_cell_ids")
    if raw_normals is None:
        raw_normals = entry.get("normal_cells")
    if isinstance(raw_normals, Sequence) and not isinstance(raw_normals, (str, bytes)):
        for cid in raw_normals:
            if isinstance(cid, str) and cid.strip() and cid.strip() not in normal_cell_ids:
                normal_cell_ids.append(cid.strip())

    generic_run_ids: list[str] = []
    raw_ev = entry.get("evidence", [])
    if isinstance(raw_ev, Sequence) and not isinstance(raw_ev, (str, bytes)):
        for item in raw_ev:
            if not isinstance(item, str):
                continue
            tag = item.strip()
            if tag.startswith("reproduction:") or tag.startswith("repro:"):
                val = tag.split(":", 1)[1].strip()
                if val and repro_id is None:
                    repro_id = val
            elif tag.startswith("our_test:"):
                val = tag.split(":", 1)[1].strip()
                if val and our_test_id is None:
                    our_test_id = val
            elif tag.startswith("normal_cell:"):
                val = tag.split(":", 1)[1].strip()
                if val and val not in normal_cell_ids:
                    normal_cell_ids.append(val)
            elif tag.startswith("run:"):
                val = tag.split(":", 1)[1].strip()
                if val and val not in generic_run_ids:
                    generic_run_ids.append(val)

    eff = entry.get("effect")
    effect_run_id: str | None = None
    if isinstance(eff, Mapping):
        er = eff.get("run_id")
        if isinstance(er, str) and er.strip():
            effect_run_id = er.strip()

    return {
        "reproduction_run_id": repro_id,
        "our_test_run_id": our_test_id,
        "normal_cell_ids": normal_cell_ids,
        "generic_run_ids": generic_run_ids,
        "effect_run_id": effect_run_id,
    }


def collect_discrepancy_run_ids(doc: Mapping[str, Any] | None) -> list[str]:
    """Return sorted unique run ids referenced by all ``[[discrepancy]]`` entries."""
    if not isinstance(doc, Mapping):
        return []
    rids: set[str] = set()
    for entry in doc.get("discrepancy", []):
        if not isinstance(entry, Mapping):
            continue
        roles = extract_discrepancy_evidence_roles(entry)
        if roles["reproduction_run_id"]:
            rids.add(str(roles["reproduction_run_id"]))
        if roles["our_test_run_id"]:
            rids.add(str(roles["our_test_run_id"]))
        if roles["effect_run_id"]:
            rids.add(str(roles["effect_run_id"]))
        for rid in roles["generic_run_ids"]:
            rids.add(str(rid))
    return sorted(rids)


def import_literature_checklist(
    checklist: Path | str | Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    out_path: Path | str | None = None,
    comparator_source: str | None = None,
    paper_source: str | None = None,
) -> ChecklistImportResult:
    """Map a literature-parity checklist (MATCH/DEVIATION/MISSING/AMBIGUOUS) to discrepancies (§3.14.2).

    - ``MATCH``: produces no discrepancy entry.
    - ``DEVIATION`` with a comparator source: maps to ``contradiction``.
    - ``DEVIATION`` without a comparator source: flagged in ``ours_defects`` (defect in our code).
    - ``MISSING``: maps to ``omission``.
    - ``AMBIGUOUS``: maps to ``ambiguity``.
    """
    if isinstance(checklist, (Path, str)):
        cpath = Path(checklist)
        if not cpath.is_file():
            raise DiscrepancyError(f"Checklist file not found: {cpath}")
        raw_text = cpath.read_text(encoding="utf-8")
        try:
            loaded: Any = json.loads(raw_text)
        except json.JSONDecodeError:
            try:
                loaded = tomllib.loads(raw_text)
            except tomllib.TOMLDecodeError as exc:
                raise DiscrepancyError(f"Checklist {cpath} is neither valid JSON nor TOML: {exc}") from exc
    else:
        loaded = checklist

    if isinstance(loaded, Mapping):
        items = loaded.get("clauses") or loaded.get("items") or loaded.get("checklist") or []
        default_comp = loaded.get("comparator_source") or comparator_source
        default_paper = loaded.get("paper_source") or paper_source or "paper"
    elif isinstance(loaded, Sequence):
        items = loaded
        default_comp = comparator_source
        default_paper = paper_source or "paper"
    else:
        raise DiscrepancyError("Checklist must be a table with clauses/items or a list of clause items")

    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise DiscrepancyError("Checklist items/clauses must be a sequence")

    discrepancies: list[dict[str, Any]] = []
    ours_defects: list[dict[str, Any]] = []
    matched_count = 0
    seq_idx = 0

    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise DiscrepancyError(f"Checklist item[{idx}] must be a table/object")
        verdict = str(item.get("verdict", "")).strip().upper()
        if verdict not in {"MATCH", "DEVIATION", "MISSING", "AMBIGUOUS"}:
            raise DiscrepancyError(f"Checklist item[{idx}] has invalid verdict {item.get('verdict')!r}")
        if verdict == "MATCH":
            matched_count += 1
            continue

        element = str(item.get("element") or item.get("topic") or f"item_{idx + 1}").strip()
        notes = str(item.get("notes") or item.get("says") or "").strip()
        code_loc = str(item.get("code_location") or "").strip()
        paper_loc = str(item.get("paper_location") or item.get("source") or "").strip()
        item_comp = str(
            item.get("comparator_source") or item.get("comparator") or default_comp or ""
        ).strip()
        comp_loc = str(item.get("comparator_location") or "").strip()

        if verdict == "DEVIATION":
            if not item_comp and not comp_loc:
                ours_defects.append(
                    {
                        "element": element,
                        "code_location": code_loc,
                        "notes": notes,
                        "notice": "defect in our code (no comparator source)",
                    }
                )
                continue
            kind = "contradiction"
        elif verdict == "MISSING":
            kind = "omission"
        else:
            kind = "ambiguity"

        seq_idx += 1
        did = str(item.get("id") or f"D-{seq_idx:03d}").strip()
        locations: list[dict[str, Any]] = []
        if isinstance(item.get("locations"), list) and item["locations"]:
            for loc in item["locations"]:
                if isinstance(loc, Mapping):
                    locations.append(dict(loc))
        else:
            if paper_loc or notes:
                locations.append(
                    {
                        "source": str(item.get("paper_source") or default_paper),
                        "at": paper_loc or "specification",
                        "says": notes or element,
                    }
                )
            if item_comp or comp_loc:
                locations.append(
                    {
                        "source": item_comp or "comparator",
                        "at": comp_loc or code_loc or "comparator",
                        "says": str(item.get("comparator_says") or notes or element),
                    }
                )
            elif code_loc:
                locations.append(
                    {
                        "source": "implementation",
                        "at": code_loc,
                        "says": notes or element,
                    }
                )

        entry: dict[str, Any] = {
            "id": did,
            "topic": element,
            "kind": kind,
            "locations": locations,
            "we_follow": str(item.get("we_follow", "")),
            "evidence": list(item.get("evidence", [])) if isinstance(item.get("evidence"), list) else [],
            "effect": {"measured": False},
        }
        if item.get("judgement_id"):
            entry["judgement_id"] = str(item["judgement_id"])
        discrepancies.append(entry)

    toml_bytes = serialize_discrepancies_toml({"discrepancy": discrepancies})
    toml_text = toml_bytes.decode("utf-8")
    resolved_out: Path | None = None
    if out_path is not None:
        resolved_out = Path(out_path).resolve()
        atomic_write_bytes(resolved_out, toml_bytes)
    return ChecklistImportResult(
        discrepancies=discrepancies,
        ours_defects=ours_defects,
        matched_count=matched_count,
        toml_text=toml_text,
        out_path=resolved_out,
    )


def _strip_code_expressions(text: str) -> str:
    cleaned = _BACKTICK_CODE_RE.sub("[redacted code]", text)
    cleaned = _FILE_LINE_LOCATOR_RE.sub("[redacted locator]", cleaned)
    cleaned = _CODE_EXPR_RE.sub("[redacted code]", cleaned)
    return cleaned


def check_redacted_discrepancy_leaks(
    redacted_doc: Mapping[str, Any],
    *,
    comparator_sources: Collection[str] = (),
) -> list[str]:
    """Scan a redacted discrepancy view for leaked code ``at`` locators or code expressions (§5.4)."""
    leaks: list[str] = []
    comp_set = {str(s) for s in comparator_sources}
    for idx, entry in enumerate(redacted_doc.get("discrepancy", [])):
        if not isinstance(entry, Mapping):
            continue
        did = str(entry.get("id", f"index:{idx}"))
        for field_name in ("topic", "reason"):
            val = entry.get(field_name)
            if isinstance(val, str) and (
                _BACKTICK_CODE_RE.search(val) or _CODE_EXPR_RE.search(val) or _FILE_LINE_LOCATOR_RE.search(val)
            ):
                leaks.append(f"{did}.{field_name}: leaked code expression or locator in {val!r}")
        for lidx, loc in enumerate(entry.get("locations", [])):
            if not isinstance(loc, Mapping):
                continue
            src = str(loc.get("source", ""))
            at_val = loc.get("at")
            is_comp = (src in comp_set) if comp_set else False
            if isinstance(at_val, str) and at_val.strip() and (
                is_comp or not comp_set or _FILE_LINE_LOCATOR_RE.search(at_val)
            ):
                leaks.append(f"{did}.locations[{lidx}].at: leaked code locator {at_val!r}")
            says_val = loc.get("says")
            if isinstance(says_val, str) and (
                _BACKTICK_CODE_RE.search(says_val)
                or _CODE_EXPR_RE.search(says_val)
                or _FILE_LINE_LOCATOR_RE.search(says_val)
            ):
                leaks.append(f"{did}.locations[{lidx}].says: leaked code expression in {says_val!r}")
    return leaks


def redact_discrepancies_for_implementer(
    doc_or_path: Mapping[str, Any] | Path | str,
    *,
    references: Sequence[Mapping[str, Any]] = (),
    comparator_sources: Collection[str] | None = None,
    strip_quoted_code: bool = True,
) -> RedactedDiscrepancyView:
    """Produce a clean-room redacted discrepancy view and verify zero leaks (§3.14.4, §5.4)."""
    if isinstance(doc_or_path, (Path, str)):
        _, doc = load_discrepancies(doc_or_path)
    else:
        doc = dict(doc_or_path)

    if comparator_sources is not None:
        comp_set = {str(s) for s in comparator_sources}
    else:
        comp_set = {
            str(r["id"])
            for r in references
            if isinstance(r, Mapping) and r.get("id") and r.get("role", "comparator") == "comparator"
        }

    redacted_entries: list[dict[str, Any]] = []
    for entry in doc.get("discrepancy", []):
        if not isinstance(entry, Mapping):
            continue
        new_locs: list[dict[str, Any]] = []
        for loc in entry.get("locations", []):
            if not isinstance(loc, Mapping):
                continue
            src = str(loc.get("source", ""))
            says_raw = str(loc.get("says", ""))
            says_out = _strip_code_expressions(says_raw) if strip_quoted_code else says_raw
            if src in comp_set or (not comp_set and isinstance(loc.get("at"), str) and _FILE_LINE_LOCATOR_RE.search(loc["at"])):
                new_locs.append({"source": src, "says": says_out})
            else:
                loc_out: dict[str, Any] = {"source": src, "says": says_out}
                if isinstance(loc.get("at"), str) and loc["at"].strip():
                    loc_out["at"] = loc["at"]
                new_locs.append(loc_out)

        topic_raw = str(entry.get("topic", ""))
        topic_out = _strip_code_expressions(topic_raw) if strip_quoted_code else topic_raw
        item: dict[str, Any] = {
            "id": entry.get("id"),
            "topic": topic_out,
            "kind": entry.get("kind"),
            "we_follow": entry.get("we_follow"),
            "locations": new_locs,
        }
        if entry.get("reason") is not None:
            reason_raw = str(entry["reason"])
            item["reason"] = _strip_code_expressions(reason_raw) if strip_quoted_code else reason_raw
        redacted_entries.append(item)

    redacted_doc = {"discrepancy": redacted_entries}
    leaks = check_redacted_discrepancy_leaks(redacted_doc, comparator_sources=comp_set)
    if leaks:
        raise DiscrepancyLeakError("; ".join(leaks))

    canon_bytes = (canonical_json(redacted_doc) + "\n").encode("utf-8")
    view_sha = hashlib.sha256(canon_bytes).hexdigest()
    return RedactedDiscrepancyView(
        document=redacted_doc,
        implementer_view_sha256=view_sha,
        canonical_bytes=canon_bytes,
    )


def _parse_json_mapping(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            return {}
    return {}


def verify_published_values_transcription(
    declaration: Mapping[str, Any],
    *,
    runs_by_id: Mapping[str, Run],
    expected_project_slug: str,
) -> tuple[bool, list[str]]:
    """Verify ``published_values`` ``transcription_run_id`` and ``source_page_sha256`` (§3.3)."""
    refs = declaration.get("reference", [])
    if not isinstance(refs, Sequence) or not refs:
        return True, []
    auth_ref = resolve_authoritative_reference(declaration)
    pub_refs = [
        r
        for r in refs
        if isinstance(r, Mapping) and r.get("kind") == "published_values" and (r is auth_ref or r.get("id") == auth_ref.get("id"))
    ]
    if not pub_refs:
        return True, []

    expected_slug_norm = expected_project_slug.strip().lower()
    reasons: list[str] = []
    for ref in pub_refs:
        ident = ref.get("identity")
        if not isinstance(ident, Mapping):
            reasons.append("published_values reference missing identity")
            continue
        trun_id = str(ident.get("transcription_run_id", "")).strip()
        if not trun_id:
            reasons.append("published_values reference missing transcription_run_id")
            continue
        run = runs_by_id.get(trun_id)
        if run is None:
            reasons.append(f"transcription_run_id {trun_id!r} not found in catalog")
            continue
        if run.project_slug.strip().lower() != expected_slug_norm:
            reasons.append(
                f"transcription_run_id {trun_id!r} project {run.project_slug!r} != {expected_project_slug!r}"
            )
            continue
        if run.status != "completed":
            reasons.append(f"transcription_run_id {trun_id!r} status is {run.status!r}, expected 'completed'")
            continue
        meta = _parse_json_mapping(getattr(run, "metadata", None))
        out_meta = _parse_json_mapping(getattr(run, "output_metadata", None))
        page_sha = meta.get("source_page_sha256") or out_meta.get("source_page_sha256")
        if not isinstance(page_sha, str) or not is_sha256_hex(page_sha.strip().lower()):
            reasons.append(
                f"transcription_run_id {trun_id!r} missing valid 64-hex source_page_sha256"
            )
    return not reasons, reasons
