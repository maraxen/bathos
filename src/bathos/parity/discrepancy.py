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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.declare import load_parsed_declaration
from bathos.parity.ledger import (
    KIND_ATTRIBUTION,
    KIND_DECLARATION,
    KIND_DISCREPANCY,
    append_attribution_entry,
    append_discrepancy_entry,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.schema import (
    canonical_json,
    compute_cell_id,
    is_sha256_hex,
    resolve_authoritative_reference,
)
from bathos.parity.selectors import (
    SelectorEmptyMatchError,
    SelectorSchemaError,
    resolve_cell_selector,
    validate_cell_selector_syntax,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.run_clock import watching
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
PREDICTION_BASES: frozenset[str] = frozenset({"pre_results", "pre_ablation", "post_hoc"})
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


class DiscrepancyCellLinkMismatchError(DiscrepancyError):
    """Raised when [[discrepancy]].predicted_cells conflicts with [[cell_plan]] links."""


class CodeDefectMissingLocationsError(DiscrepancyError):
    """Raised when a ``kind = 'code_defect'`` discrepancy lacks ``[[discrepancy.locations]]``."""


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
    if not isinstance(raw_entries, list) or not all(
        isinstance(item, Mapping) for item in raw_entries
    ):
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


def normalize_location_entry(loc: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize ``locator``/``quote`` aliases to ``at``/``says`` at read time."""
    out = dict(loc)
    if (not isinstance(out.get("at"), str) or not out["at"].strip()) and isinstance(
        out.get("locator"), str
    ):
        out["at"] = out["locator"]
    if (not isinstance(out.get("says"), str) or not out["says"].strip()) and isinstance(
        out.get("quote"), str
    ):
        out["says"] = out["quote"]
    return out


def normalize_locations(raw_locs: Any) -> list[dict[str, Any]]:
    """Return normalized copies of ``[[discrepancy.locations]]`` without mutating inputs."""
    if not isinstance(raw_locs, Sequence) or isinstance(raw_locs, (str, bytes)):
        return []
    return [normalize_location_entry(loc) for loc in raw_locs if isinstance(loc, Mapping)]


def attribution_hypothesis_subset(attr: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical pre-ablation hypothesis fields for one ``[[attribution]]`` block."""
    arms_out: list[dict[str, Any]] = []
    raw_arms = attr.get("arms")
    if isinstance(raw_arms, Sequence) and not isinstance(raw_arms, (str, bytes)):
        for arm in raw_arms:
            if not isinstance(arm, Mapping):
                continue
            arms_out.append(
                {
                    "id": str(arm.get("id", "")),
                    "active_causes": [str(c) for c in (arm.get("active_causes") or [])],
                }
            )
    return {
        "id": str(attr.get("id", "")),
        "mode": str(attr.get("mode", "")),
        "causes": [str(c) for c in (attr.get("causes") or [])],
        "scope": attr.get("scope"),
        "arms": arms_out,
    }


def find_linked_attributions(doc: Mapping[str, Any], discrepancy_id: str) -> list[dict[str, Any]]:
    """Return all ``[[attribution]]`` tables in *doc* whose ``causes`` include *discrepancy_id*."""
    raw = doc.get("attribution")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    linked = [
        dict(attr)
        for attr in raw
        if isinstance(attr, Mapping)
        and (
            discrepancy_id in {str(c) for c in (attr.get("causes") or [])}
            or str(attr.get("discrepancy_id", "")) == discrepancy_id
        )
    ]
    linked.sort(key=lambda a: str(a.get("id", "")))
    return linked


def attribution_hypothesis_sha256(linked_attributions: Sequence[Mapping[str, Any]]) -> str:
    """Canonical SHA-256 over the immutable hypothesis subset of linked ``[[attribution]]``."""
    subsets = [attribution_hypothesis_subset(a) for a in linked_attributions]
    return hashlib.sha256(canonical_json(subsets).encode("utf-8")).hexdigest()


def hypothesis_sha256(
    entry: Mapping[str, Any],
    *,
    resolved_predicted_cell_ids: Sequence[str] = (),
    linked_attributions: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Canonical SHA-256 over the Stage-A immutable prediction/mechanism hypothesis."""
    payload = {
        "id": entry.get("id"),
        "topic": entry.get("topic"),
        "kind": entry.get("kind"),
        "we_follow": entry.get("we_follow"),
        "reason": entry.get("reason"),
        "locations": normalize_locations(entry.get("locations")),
        "setting_id": entry.get("setting_id"),
        "setting": entry.get("setting"),
        "prediction_basis": entry.get("prediction_basis"),
        "resolved_predicted_cell_ids": sorted(
            {str(c) for c in resolved_predicted_cell_ids if str(c)}
        ),
        "attributions": [attribution_hypothesis_subset(a) for a in linked_attributions],
        **({"known_from": entry["known_from"]} if "known_from" in entry else {}),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def attribution_entry_sha256(
    entry: Mapping[str, Any],
    linked_attributions: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Canonical SHA-256 over Stage-B evidence + pinned attribution arm run_ids."""
    payload = {
        "entry_sha256": discrepancy_entry_sha256(entry),
        "attributions": [dict(a) for a in linked_attributions],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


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
        if k in ("discrepancy", "attribution") or v is None:
            continue
        lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
    if lines and (doc.get("discrepancy") or doc.get("attribution")):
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
            "setting_id",
            "prediction_basis",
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
            if (
                k in ("locations", "predicted_cells")
                and isinstance(val, list)
                and all(isinstance(x, Mapping) for x in val)
            ) or (
                isinstance(val, Mapping)
                and k in ("effect", "format_citation", "setting", "known_from")
            ):
                nested_tables.append((k, val))
            else:
                lines.append(f"{_toml_key(k)} = {_toml_value(val)}")
        for k, val in nested_tables:
            if k in ("locations", "predicted_cells"):
                for sub in val:
                    lines.append(f"[[discrepancy.{k}]]")
                    for sk, sv in sub.items():
                        if sv is not None:
                            lines.append(f"{_toml_key(str(sk))} = {_toml_value(sv)}")
            elif isinstance(val, Mapping):
                lines.append(f"[discrepancy.{_toml_key(k)}]")
                for tk, tv in val.items():
                    if tv is not None:
                        lines.append(f"{_toml_key(str(tk))} = {_toml_value(tv)}")
    attrs = doc.get("attribution")
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, Mapping):
                continue
            if lines:
                lines.append("")
            lines.append("[[attribution]]")
            for k, v in attr.items():
                if k == "arms" or v is None:
                    continue
                lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
            raw_arms = attr.get("arms")
            if isinstance(raw_arms, list):
                for arm in raw_arms:
                    if not isinstance(arm, Mapping):
                        continue
                    lines.append("[[attribution.arms]]")
                    for ak, av in arm.items():
                        if av is not None:
                            lines.append(f"{_toml_key(str(ak))} = {_toml_value(av)}")
    text = "\n".join(lines) + ("\n" if lines else "")
    return text.encode("utf-8")


def _cell_plan_citations_for_did(planned_cells: Sequence[Mapping[str, Any]], did: str) -> set[str]:
    cited: set[str] = set()
    for cell in planned_cells:
        if not isinstance(cell, Mapping):
            continue
        cids_here: set[str] = set()
        raw_single = cell.get("discrepancy_id")
        if isinstance(raw_single, str) and raw_single.strip():
            cids_here.add(raw_single.strip())
        raw_multi = cell.get("discrepancy_ids")
        if isinstance(raw_multi, Sequence) and not isinstance(raw_multi, (str, bytes)):
            cids_here.update(str(x).strip() for x in raw_multi if isinstance(x, str) and x.strip())
        inc = cell.get("incompatibility")
        if (
            isinstance(inc, Mapping)
            and isinstance(inc.get("discrepancy_id"), str)
            and inc["discrepancy_id"].strip()
        ):
            cids_here.add(inc["discrepancy_id"].strip())
        if did in cids_here:
            raw_cid = cell.get("cell_id")
            if isinstance(raw_cid, str) and raw_cid.strip():
                cited.add(raw_cid.strip())
            else:
                cited.add(
                    compute_cell_id(
                        str(cell.get("component_id", "")),
                        str(cell.get("use_id", "")),
                        cell.get("knob_setting", {}),
                        cell.get("axis_value", {}),
                        str(cell.get("data_tier", "")),
                        str(cell.get("pairing", "")),
                    )
                )
    return cited


def discrepancy_snapshots_path(store: ParityStore | Path | str, record_id: str) -> Path:
    """Return path to ``<store>/discrepancies/<record_id>/snapshots.jsonl``."""
    root = store.root if isinstance(store, ParityStore) else Path(store)
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    return root / "discrepancies" / safe_rid / "snapshots.jsonl"


def load_discrepancy_snapshots(
    store: ParityStore | Path | str, record_id: str
) -> list[dict[str, Any]]:
    """Load recorded discrepancy snapshots for *record_id* in append order."""
    snap_path = discrepancy_snapshots_path(store, record_id)
    if not snap_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in snap_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _record_discrepancy_snapshot(
    store: ParityStore,
    *,
    record_id: str,
    discrepancies_sha256: str,
    created_by_id: Mapping[str, str],
    appended_at: str,
) -> None:
    snap_path = discrepancy_snapshots_path(store, record_id)
    existing = load_discrepancy_snapshots(store, record_id)
    if existing and existing[-1].get("discrepancies_sha256") == discrepancies_sha256:
        return
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "discrepancies_sha256": discrepancies_sha256,
        "appended_at": appended_at,
        "max_entry_id": max(created_by_id.values()) if created_by_id else "",
        "created_by_id": dict(sorted(created_by_id.items())),
    }
    line = canonical_json(row) + "\n"
    prev = snap_path.read_text(encoding="utf-8") if snap_path.is_file() else ""
    atomic_write_bytes(snap_path, (prev + line).encode("utf-8"))


@watching()
def register_discrepancies(
    discrepancies_path: Path | str,
    *,
    record_id: str,
    parity_store: Path | str | None = None,
    decl_path: Path | str | None = None,
    write_toml: bool = True,
) -> RegisterDiscrepanciesResult:
    """Register ``[[discrepancy]]`` entries in the parity ledger and stamp ``created``.

    Appends a ``KIND_DISCREPANCY`` entry for each discrepancy entry whose immutable
    identity/hypothesis is not already recorded under ``(record_id, discrepancy_id)``,
    appends Stage-B ``KIND_ATTRIBUTION`` entries for ``pre_ablation`` post-arm evidence
    without mutating Stage-A ``created`` timestamps, stores the TOML bytes in
    ``ParityStore``, and returns the resulting ``discrepancies_sha256``.
    """
    dpath = Path(discrepancies_path).resolve()
    raw_bytes, doc = load_discrepancies(dpath)
    anchor_dir = resolve_start_dir(Path(decl_path).resolve() if decl_path else dpath)
    store, _ = require_parity_store(explicit=parity_store, start_dir=anchor_dir)

    all_ledger = read_entries(store.root)
    has_predictions = any("predicted_cells" in e for e in doc["discrepancy"])
    has_attribution = bool(doc.get("attribution"))

    pair_key = ""
    decl_sha = ""
    planned_cells: list[Mapping[str, Any]] = []
    if decl_path is not None:
        decl_bytes, decl = load_parsed_declaration(Path(decl_path).resolve())
        decl_sha = hashlib.sha256(decl_bytes).hexdigest()
        pk = pair_identity_key(decl)
        pair_key = pair_key_string(pk) if pk[0] else ""
        raw_plan = decl.get("cell_plan")
        if isinstance(raw_plan, list):
            planned_cells = [c for c in raw_plan if isinstance(c, Mapping)]
        if (has_predictions or has_attribution) and not any(
            e.kind == KIND_DECLARATION
            and e.record_id == record_id
            and e.declaration_sha256 == decl_sha
            for e in all_ledger
        ):
            raise DiscrepancyError(
                f"Declaration {decl_sha} for record {record_id!r} must be anchored in parity ledger "
                "before registering predicted_cells or [[attribution]]"
            )
    elif has_predictions or has_attribution:
        raise DiscrepancyError(
            "decl_path is required when discrepancies declare predicted_cells or [[attribution]]"
        )

    latest_by_disc_id: dict[str, tuple[str, dict[str, Any]]] = {}
    latest_attr_by_disc_id: dict[str, tuple[str, str]] = {}
    ts_by_entry_id: dict[str, str] = {}
    for e in all_ledger:
        if e.record_id != record_id:
            continue
        ts_by_entry_id[e.entry_id] = e.appended_at
        try:
            pl = json.loads(e.payload)
        except (ValueError, TypeError):
            pl = {}
        if not isinstance(pl, dict):
            pl = {}
        did_pl = str(pl.get("discrepancy_id", ""))
        if not did_pl:
            continue
        if e.kind == KIND_DISCREPANCY:
            latest_by_disc_id[did_pl] = (e.entry_id, pl)
        elif e.kind == KIND_ATTRIBUTION:
            latest_attr_by_disc_id[did_pl] = (e.entry_id, str(pl.get("attribution_sha256", "")))

    created_by_id: dict[str, str] = {}
    registered_count = 0
    mutated = False
    pending_stage_b: list[
        tuple[str, str, str, list[str], dict[str, Any], list[dict[str, Any]]]
    ] = []

    for entry in doc["discrepancy"]:
        did = str(entry.get("id", "")).strip()
        if not did:
            raise DiscrepancyError("Every [[discrepancy]] entry requires a non-empty 'id'")
        pb_raw = entry.get("prediction_basis")
        pb = ""
        if pb_raw is not None:
            if not isinstance(pb_raw, str) or pb_raw not in PREDICTION_BASES:
                raise DiscrepancyError(
                    f"Discrepancy {did!r} has invalid prediction_basis {pb_raw!r}; "
                    f"expected one of {sorted(PREDICTION_BASES)}"
                )
            pb = pb_raw

        resolved_pcells: list[str] = []
        if "predicted_cells" in entry:
            resolved_pcells = resolve_cell_selector(
                entry["predicted_cells"], planned_cells, allow_domain_scope=False
            )
            cited = _cell_plan_citations_for_did(planned_cells, did)
            if cited and cited != set(resolved_pcells):
                raise DiscrepancyCellLinkMismatchError(
                    f"Discrepancy {did!r} predicted_cells {resolved_pcells} conflicts with "
                    f"[[cell_plan]] citations {sorted(cited)}"
                )

        linked_attrs = find_linked_attributions(doc, did)
        entry_sha = discrepancy_entry_sha256(entry)
        hyp_sha = hypothesis_sha256(
            entry,
            resolved_predicted_cell_ids=resolved_pcells,
            linked_attributions=linked_attrs,
        )
        attr_hyp_sha = attribution_hypothesis_sha256(linked_attrs) if linked_attrs else ""
        existing_created = str(entry.get("created", "")).strip()
        prior = latest_by_disc_id.get(did)

        if pb == "pre_ablation":
            stage_a_id = ""
            if prior is not None and str(prior[1].get("hypothesis_sha256", "")) == hyp_sha:
                prior_id, prior_pl = prior
                if existing_created != prior_id:
                    entry["created"] = prior_id
                    mutated = True
                created_by_id[did] = prior_id
                stage_a_id = prior_id
            else:
                supersedes = str(entry.get("supersedes", "")).strip() or (
                    prior[0] if prior is not None else ""
                )
                payload_a: dict[str, Any] = {
                    "discrepancy_id": did,
                    "entry_sha256": entry_sha,
                    "hypothesis_sha256": hyp_sha,
                    "attribution_hypothesis_sha256": attr_hyp_sha,
                    "prediction_basis": pb,
                    "resolved_predicted_cell_ids": resolved_pcells,
                    "kind": str(entry.get("kind", "")),
                    "we_follow": str(entry.get("we_follow", "")),
                }
                if isinstance(entry.get("setting_id"), str) and entry["setting_id"].strip():
                    payload_a["setting_id"] = entry["setting_id"].strip()
                if decl_sha:
                    payload_a["decl_sha256"] = decl_sha
                ledger_entry = append_discrepancy_entry(
                    store,
                    record_id=record_id,
                    discrepancy_id=did,
                    discrepancy_sha256=entry_sha,
                    pair_key=pair_key,
                    payload=payload_a,
                    supersedes=supersedes,
                    store=store,
                )
                entry["created"] = ledger_entry.entry_id
                created_by_id[did] = ledger_entry.entry_id
                latest_by_disc_id[did] = (ledger_entry.entry_id, payload_a)
                ts_by_entry_id[ledger_entry.entry_id] = ledger_entry.appended_at
                stage_a_id = ledger_entry.entry_id
                registered_count += 1
                mutated = True

            has_stage_b_evidence = bool(
                entry.get("our_test_run_id")
                or entry.get("reproduction_run_id")
                or entry.get("effect")
                or any(
                    isinstance(arm, Mapping) and bool(arm.get("run_id"))
                    for attr in linked_attrs
                    for arm in (attr.get("arms") or [])
                )
            )
            if has_stage_b_evidence:
                attr_sha = attribution_entry_sha256(entry, linked_attrs)
                prior_attr = latest_attr_by_disc_id.get(did)
                if prior_attr is None or prior_attr[1] != attr_sha:
                    pending_stage_b.append(
                        (did, stage_a_id, attr_sha, resolved_pcells, dict(entry), linked_attrs)
                    )
            continue

        if (
            prior is not None
            and str(prior[1].get("entry_sha256", "")) == entry_sha
            and (not existing_created or existing_created == prior[0])
        ):
            if existing_created != prior[0]:
                entry["created"] = prior[0]
                mutated = True
            created_by_id[did] = prior[0]
            continue

        supersedes = str(entry.get("supersedes", "")).strip() or (
            prior[0] if prior is not None else ""
        )
        payload_reg: dict[str, Any] = {
            "discrepancy_id": did,
            "entry_sha256": entry_sha,
            "hypothesis_sha256": hyp_sha,
            "kind": str(entry.get("kind", "")),
            "we_follow": str(entry.get("we_follow", "")),
        }
        if isinstance(entry.get("setting_id"), str) and entry["setting_id"].strip():
            payload_reg["setting_id"] = entry["setting_id"].strip()
        if pb:
            payload_reg["prediction_basis"] = pb
        if resolved_pcells:
            payload_reg["resolved_predicted_cell_ids"] = resolved_pcells
        if decl_sha:
            payload_reg["decl_sha256"] = decl_sha
        ledger_entry = append_discrepancy_entry(
            store,
            record_id=record_id,
            discrepancy_id=did,
            discrepancy_sha256=entry_sha,
            pair_key=pair_key,
            payload=payload_reg,
            supersedes=supersedes,
            store=store,
        )
        entry["created"] = ledger_entry.entry_id
        created_by_id[did] = ledger_entry.entry_id
        latest_by_disc_id[did] = (ledger_entry.entry_id, payload_reg)
        ts_by_entry_id[ledger_entry.entry_id] = ledger_entry.appended_at
        registered_count += 1
        mutated = True

    final_bytes = serialize_discrepancies_toml(doc) if (mutated and write_toml) else raw_bytes
    if mutated and write_toml:
        atomic_write_bytes(dpath, final_bytes)
    disc_sha = store.put_bytes(final_bytes)
    max_ts = max(
        (ts_by_entry_id[eid] for eid in created_by_id.values() if eid in ts_by_entry_id),
        default=datetime.now(UTC).isoformat(),
    )
    _record_discrepancy_snapshot(
        store,
        record_id=record_id,
        discrepancies_sha256=disc_sha,
        created_by_id=created_by_id,
        appended_at=max_ts,
    )

    for did, stage_a_id, attr_sha, res_pcells, entry_copy, linked_attrs in pending_stage_b:
        prior_attr = latest_attr_by_disc_id.get(did)
        supersedes_attr = prior_attr[0] if prior_attr is not None else ""
        hyp_sha_b = hypothesis_sha256(
            entry_copy,
            resolved_predicted_cell_ids=res_pcells,
            linked_attributions=linked_attrs,
        )
        payload_b: dict[str, Any] = {
            "discrepancy_id": did,
            "stage_a_entry_id": stage_a_id,
            "hypothesis_sha256": hyp_sha_b,
            "entry_sha256": discrepancy_entry_sha256(entry_copy),
            "attribution_sha256": attr_sha,
            "discrepancies_sha256": disc_sha,
            "resolved_predicted_cell_ids": res_pcells,
            "attributions": linked_attrs,
        }
        if decl_sha:
            payload_b["decl_sha256"] = decl_sha
        attr_entry = append_attribution_entry(
            store,
            record_id=record_id,
            discrepancy_id=did,
            attribution_sha256=attr_sha,
            pair_key=pair_key,
            payload=payload_b,
            supersedes=supersedes_attr,
            store=store,
        )
        latest_attr_by_disc_id[did] = (attr_entry.entry_id, attr_sha)

    return RegisterDiscrepanciesResult(
        discrepancies_path=dpath,
        discrepancies_sha256=disc_sha,
        entries_registered=registered_count,
        created_by_id=created_by_id,
    )


def register_attribution(
    discrepancies_path: Path | str,
    *,
    record_id: str,
    parity_store: Path | str | None = None,
    decl_path: Path | str | None = None,
    write_toml: bool = True,
) -> RegisterDiscrepanciesResult:
    """Register Stage-B ``KIND_ATTRIBUTION`` arm bindings while preserving Stage-A ``created``."""
    return register_discrepancies(
        discrepancies_path,
        record_id=record_id,
        parity_store=parity_store,
        decl_path=decl_path,
        write_toml=write_toml,
    )


def validate_discrepancy_entry(
    entry: Mapping[str, Any],
    *,
    references: Sequence[Mapping[str, Any]] = (),
    planned_cells: Sequence[Mapping[str, Any]] | None = None,
    check_cell_links: bool = False,
    require_code_defect_locations: bool = True,
    raise_on_missing_locations: bool = False,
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
            issues.append(
                f"discrepancy {did!r} we_follow={we_follow!r} is not a declared reference id"
            )

    pb = entry.get("prediction_basis")
    if pb is not None and (not isinstance(pb, str) or pb not in PREDICTION_BASES):
        issues.append(
            f"discrepancy {did!r} has invalid prediction_basis {pb!r}; expected {sorted(PREDICTION_BASES)}"
        )

    if "setting_id" in entry and entry["setting_id"] is not None:
        sid = entry["setting_id"]
        if not isinstance(sid, str) or not sid.strip():
            issues.append(f"discrepancy {did!r} setting_id must be a non-empty string")
        elif kind not in ("policy_difference", "code_defect"):
            issues.append(
                f"discrepancy {did!r} with setting_id={sid!r} must have kind 'policy_difference' or 'code_defect'"
            )
    if "component_id" in entry and entry["component_id"] is not None:
        comp_id = entry["component_id"]
        if not isinstance(comp_id, str) or not comp_id.strip():
            issues.append(f"discrepancy {did!r} component_id must be a non-empty string")

    if "known_from" in entry and entry["known_from"] is not None:
        kf = entry["known_from"]
        if kind != "code_defect":
            issues.append(
                f"discrepancy {did!r} known_from is only valid when kind='code_defect', got {kind!r}"
            )
        if not isinstance(kf, Mapping):
            issues.append(f"discrepancy {did!r} known_from must be a table/object")
        else:
            kf_rid = kf.get("record_id")
            if not isinstance(kf_rid, str) or not kf_rid.strip():
                issues.append(f"discrepancy {did!r} known_from missing non-empty 'record_id'")
            else:
                try:
                    validate_safe_store_segment(kf_rid, "known_from.record_id")
                except ValueError as exc:
                    issues.append(f"discrepancy {did!r} {exc}")
            kf_did = kf.get("discrepancy_id")
            if not isinstance(kf_did, str) or not kf_did.strip():
                issues.append(f"discrepancy {did!r} known_from missing non-empty 'discrepancy_id'")
            if "result_sha256" in kf and kf["result_sha256"] is not None:
                rsha = kf["result_sha256"]
                if not isinstance(rsha, str) or not is_sha256_hex(rsha.strip().lower()):
                    issues.append(
                        f"discrepancy {did!r} known_from.result_sha256 must be 64-hex sha256, got {rsha!r}"
                    )
            if (
                "created" in kf
                and kf["created"] is not None
                and (not isinstance(kf["created"], str) or not kf["created"].strip())
            ):
                issues.append(f"discrepancy {did!r} known_from.created must be a non-empty string")

    if kind == "code_defect" and require_code_defect_locations:
        locs = normalize_locations(entry.get("locations"))
        if not locs:
            msg = (
                f"CODE_DEFECT_NO_LOCATIONS: discrepancy {did!r} (kind='code_defect') must declare "
                ">= 1 [[discrepancy.locations]] row"
            )
            if raise_on_missing_locations:
                raise CodeDefectMissingLocationsError(msg)
            issues.append(msg)

    if "predicted_cells" in entry:
        try:
            validate_cell_selector_syntax(entry["predicted_cells"], allow_domain_scope=False)
            if planned_cells is not None:
                resolved = resolve_cell_selector(
                    entry["predicted_cells"], planned_cells, allow_domain_scope=False
                )
                if check_cell_links and isinstance(did, str) and did.strip():
                    cited = _cell_plan_citations_for_did(planned_cells, did.strip())
                    if cited and cited != set(resolved):
                        issues.append(
                            f"DISCREPANCY_CELL_LINK_MISMATCH: discrepancy {did!r} predicted_cells {resolved} "
                            f"conflicts with [[cell_plan]] citations {sorted(cited)}"
                        )
        except (SelectorSchemaError, SelectorEmptyMatchError) as exc:
            issues.append(f"discrepancy {did!r} invalid predicted_cells selector: {exc}")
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
    raw_attrs = doc.get("attribution")
    if isinstance(raw_attrs, Sequence) and not isinstance(raw_attrs, (str, bytes)):
        for attr in raw_attrs:
            if not isinstance(attr, Mapping):
                continue
            raw_arms = attr.get("arms")
            if isinstance(raw_arms, Sequence) and not isinstance(raw_arms, (str, bytes)):
                for arm in raw_arms:
                    if isinstance(arm, Mapping):
                        arid = arm.get("run_id")
                        if isinstance(arid, str) and arid.strip():
                            rids.add(arid.strip())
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
                raise DiscrepancyError(
                    f"Checklist {cpath} is neither valid JSON nor TOML: {exc}"
                ) from exc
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
        raise DiscrepancyError(
            "Checklist must be a table with clauses/items or a list of clause items"
        )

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
            raise DiscrepancyError(
                f"Checklist item[{idx}] has invalid verdict {item.get('verdict')!r}"
            )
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
            "evidence": list(item.get("evidence", []))
            if isinstance(item.get("evidence"), list)
            else [],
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


def _scan_nested_strings_for_leaks(val: Any, loc_prefix: str, leaks: list[str]) -> None:
    stack: list[tuple[str, Any]] = [(loc_prefix, val)]
    while stack:
        path, cur = stack.pop()
        if isinstance(cur, str):
            if (
                _BACKTICK_CODE_RE.search(cur)
                or _CODE_EXPR_RE.search(cur)
                or _FILE_LINE_LOCATOR_RE.search(cur)
            ):
                leaks.append(f"{path}: leaked code expression or locator in {cur!r}")
        elif isinstance(cur, Mapping):
            for k, v in cur.items():
                stack.append((f"{path}.{k}", v))
        elif isinstance(cur, Sequence) and not isinstance(cur, (bytes, str)):
            for i, v in enumerate(cur):
                stack.append((f"{path}[{i}]", v))


def _strip_nested_code_expressions(val: Any) -> Any:
    if isinstance(val, str):
        return _strip_code_expressions(val)
    if isinstance(val, Mapping):
        return {k: _strip_nested_code_expressions(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_strip_nested_code_expressions(v) for v in val]
    return val


def check_redacted_discrepancy_leaks(
    redacted_doc: Mapping[str, Any],
    *,
    comparator_sources: Collection[str] = (),
    redact_predicted_cells: bool = True,
) -> list[str]:
    """Scan a redacted discrepancy view for leaked code ``at``/``locator`` or code expressions (§5.4)."""
    leaks: list[str] = []
    comp_set = {str(s) for s in comparator_sources}
    for idx, entry in enumerate(redacted_doc.get("discrepancy", [])):
        if not isinstance(entry, Mapping):
            continue
        did = str(entry.get("id", f"index:{idx}"))
        for field_name in ("topic", "reason"):
            val = entry.get(field_name)
            if isinstance(val, str) and (
                _BACKTICK_CODE_RE.search(val)
                or _CODE_EXPR_RE.search(val)
                or _FILE_LINE_LOCATOR_RE.search(val)
            ):
                leaks.append(f"{did}.{field_name}: leaked code expression or locator in {val!r}")
        if "predicted_cells" in entry:
            if redact_predicted_cells:
                leaks.append(f"{did}.predicted_cells: leaked unredacted predicted_cells")
            else:
                _scan_nested_strings_for_leaks(
                    entry["predicted_cells"], f"{did}.predicted_cells", leaks
                )
        if "setting" in entry:
            _scan_nested_strings_for_leaks(entry["setting"], f"{did}.setting", leaks)
        if "known_from" in entry:
            _scan_nested_strings_for_leaks(entry["known_from"], f"{did}.known_from", leaks)
        for lidx, raw_loc in enumerate(entry.get("locations", [])):
            if not isinstance(raw_loc, Mapping):
                continue
            loc = normalize_location_entry(raw_loc)
            src = str(loc.get("source", ""))
            is_comp = (src in comp_set) if comp_set else False
            for loc_key in ("at", "locator"):
                at_val = raw_loc.get(loc_key) if loc_key == "locator" else loc.get("at")
                if (
                    isinstance(at_val, str)
                    and at_val.strip()
                    and (is_comp or _FILE_LINE_LOCATOR_RE.search(at_val))
                ):
                    leaks.append(
                        f"{did}.locations[{lidx}].{loc_key}: leaked code locator {at_val!r}"
                    )
            for says_key in ("says", "quote"):
                says_val = raw_loc.get(says_key) if says_key == "quote" else loc.get("says")
                if isinstance(says_val, str) and (
                    _BACKTICK_CODE_RE.search(says_val)
                    or _CODE_EXPR_RE.search(says_val)
                    or _FILE_LINE_LOCATOR_RE.search(says_val)
                ):
                    leaks.append(
                        f"{did}.locations[{lidx}].{says_key}: leaked code expression in {says_val!r}"
                    )
    if "attribution" in redacted_doc:
        _scan_nested_strings_for_leaks(redacted_doc["attribution"], "attribution", leaks)
    return leaks


def redact_discrepancies_for_implementer(
    doc_or_path: Mapping[str, Any] | Path | str,
    *,
    references: Sequence[Mapping[str, Any]] = (),
    comparator_sources: Collection[str] | None = None,
    strip_quoted_code: bool = True,
    policy: Any | None = None,
    redact_predicted_cells: bool | None = None,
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
            if isinstance(r, Mapping)
            and r.get("id")
            and r.get("role", "comparator") == "comparator"
        }

    do_redact_predicted = (
        bool(redact_predicted_cells)
        if redact_predicted_cells is not None
        else (bool(getattr(policy, "redact_predicted_cells", True)) if policy is not None else True)
    )

    redacted_entries: list[dict[str, Any]] = []
    for entry in doc.get("discrepancy", []):
        if not isinstance(entry, Mapping):
            continue
        new_locs: list[dict[str, Any]] = []
        for raw_loc in entry.get("locations", []):
            if not isinstance(raw_loc, Mapping):
                continue
            loc = normalize_location_entry(raw_loc)
            src = str(loc.get("source", ""))
            says_raw = str(loc.get("says", ""))
            says_out = _strip_code_expressions(says_raw) if strip_quoted_code else says_raw
            at_raw = loc.get("at")
            if src in comp_set or (
                not comp_set and isinstance(at_raw, str) and _FILE_LINE_LOCATOR_RE.search(at_raw)
            ):
                new_locs.append({"source": src, "says": says_out})
            else:
                loc_out: dict[str, Any] = {"source": src, "says": says_out}
                if isinstance(at_raw, str) and at_raw.strip():
                    loc_out["at"] = at_raw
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
            item["reason"] = (
                _strip_code_expressions(reason_raw) if strip_quoted_code else reason_raw
            )
        if not do_redact_predicted and entry.get("predicted_cells") is not None:
            raw_pc = entry["predicted_cells"]
            item["predicted_cells"] = (
                _strip_nested_code_expressions(raw_pc) if strip_quoted_code else raw_pc
            )
        if isinstance(entry.get("known_from"), Mapping):
            raw_kf = dict(entry["known_from"])
            item["known_from"] = (
                _strip_nested_code_expressions(raw_kf) if strip_quoted_code else raw_kf
            )
        redacted_entries.append(item)

    redacted_doc = {"discrepancy": redacted_entries}
    leaks = check_redacted_discrepancy_leaks(
        redacted_doc,
        comparator_sources=comp_set,
        redact_predicted_cells=do_redact_predicted,
    )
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
        if isinstance(r, Mapping)
        and r.get("kind") == "published_values"
        and (r is auth_ref or r.get("id") == auth_ref.get("id"))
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
            reasons.append(
                f"transcription_run_id {trun_id!r} status is {run.status!r}, expected 'completed'"
            )
            continue
        meta = _parse_json_mapping(getattr(run, "metadata", None))
        out_meta = _parse_json_mapping(getattr(run, "output_metadata", None))
        page_sha = meta.get("source_page_sha256") or out_meta.get("source_page_sha256")
        if not isinstance(page_sha, str) or not is_sha256_hex(page_sha.strip().lower()):
            reasons.append(
                f"transcription_run_id {trun_id!r} missing valid 64-hex source_page_sha256"
            )
    return not reasons, reasons
