"""Epistemic outcomes (abstain, escalate, stop), structured escalation packets, and non-building gates (#3097).

Implements:
- Fail-closed validation for reserved epistemic outcome labels:
  ``undecidable_with_this_data``, ``escalated``, ``stopped_no_decision_change``
- Git-tracked ``<workspace_root>/.bth/escalations/<id>.toml`` decision packets with
  ``fcntl.flock`` + atomic ``os.replace`` persistence and anti-decoy ``blocked_scope``
- Human Chair Invariance reusing ``bathos.stepback.escalation``
- Downstream non-building enforcement across ``bth run``, ``bth submit``,
  ``bth claim``, ``bth campaign``, and ``bth lint``
"""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import json
import logging
import math
import os
import re
import tempfile
import tomllib
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tomlkit

from bathos.config import default_catalog_dir
from bathos.direction import _COMMON_PLACEHOLDERS
from bathos.errors import (
    EpistemicOutcomeInvalidError,
    EpistemicScopeBlockedError,
    EpistemicUndecidableBlockedError,
    EscalationPacketConflictError,
    EscalationPacketInvalidError,
    EscalationPacketNotFoundError,
    StepBackAgentOverrideRefusedError,
)
from bathos.index import catalog_readable, connect_read
from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS, NEUTRAL_OUTCOME_LABELS, Sidecar, parse_sidecar
from bathos.stepback.escalation import is_agent_environment, require_human_chair
from bathos.verdicts import is_placeholder_value
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)

ESCALATION_SCHEMA_VERSION = "1.0"
PACKET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
_SCOPE_SELECTOR_KEYS: tuple[str, ...] = (
    "campaigns",
    "stems",
    "claims",
    "hypotheses",
    "run_ids",
    "paths",
)

# Quantified cost string: leading positive (or >= 0 when allow_zero) number + non-empty unit.
_COST_STRING_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z%$/_][a-zA-Z0-9_%$/\s().-]*)\s*$")
_UNQUANTIFIED_COST_WORDS = frozenset(
    {
        "low",
        "cheap",
        "small",
        "minimal",
        "negligible",
        "moderate",
        "medium",
        "high",
        "expensive",
        "fast",
        "slow",
        "free",
        "zero",
    }
)
_GENERIC_HEDGE_EXACT = frozenset(
    {
        "more data",
        "check more data",
        "collect more data",
        "collect more samples",
        "need more data",
        "needs more data",
        "needs further study",
        "need further study",
        "further study",
        "further investigation",
        "needs further investigation",
        "uncertain",
        "inconclusive",
        "diminishing returns",
        "stopping now",
        "stop now",
        "no change",
        "same",
        "need to check",
        "unclear",
    }
)
_GENERIC_HEDGE_PREFIX_RE = re.compile(
    r"^(?:just\s+|simply\s+)?(?:need(?:s)?\s+)?(?:"
    r"more\s+data|check\s+more\s+data|collect\s+more\s+(?:data|samples)|"
    r"further\s+(?:study|investigation)|diminishing\s+returns|stopping\s+now"
    r")\b",
    re.IGNORECASE,
)


def _resolve_root(workspace_root: Path | str | None = None) -> Path:
    if workspace_root is not None and str(workspace_root).strip():
        return Path(workspace_root).expanduser().resolve()
    return resolve_workspace().fs_root


def escalations_dir(workspace_root: Path | str | None = None) -> Path:
    return _resolve_root(workspace_root) / ".bth" / "escalations"


def escalation_packet_path(packet_id: str, workspace_root: Path | str | None = None) -> Path:
    return escalations_dir(workspace_root) / f"{packet_id}.toml"


@contextmanager
def _escalations_lock(workspace_root: Path | str | None = None) -> Generator[None]:
    d = escalations_dir(workspace_root)
    d.mkdir(parents=True, exist_ok=True)
    lock_path = d / ".escalations.lock"
    with open(lock_path, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def is_epistemic_placeholder(val: Any) -> bool:
    """Return True if *val* is empty, a template token, or any common placeholder."""
    if not isinstance(val, str):
        return True
    if is_placeholder_value(val):
        return True
    cleaned = " ".join(val.strip().lower().split()).rstrip(".,;:!?")
    if not cleaned or cleaned in _COMMON_PLACEHOLDERS:
        return True
    if cleaned.startswith(("required:", "optional:")):
        return True
    return cleaned in ("*", "**", "all")


def is_generic_hedge(val: Any) -> bool:
    """Return True if *val* is a performative generic hedge lacking concrete substance."""
    if is_epistemic_placeholder(val):
        return True
    s = str(val).strip()
    cleaned = " ".join(s.lower().split()).rstrip(".,;:!?")
    if cleaned in _GENERIC_HEDGE_EXACT:
        return True
    if _GENERIC_HEDGE_PREFIX_RE.match(cleaned):
        # Allow only if followed by substantial concrete explanation (mechanism/metric/check).
        stripped_tail = _GENERIC_HEDGE_PREFIX_RE.sub("", cleaned).strip(" :;-–—.,")
        if len(stripped_tail) < 20 or stripped_tail in _GENERIC_HEDGE_EXACT:
            return True
    # Reject bare "diminishing returns" / "stopping now" phrasing without concrete decision/mechanism
    return ("diminishing returns" in cleaned or "stopping now" in cleaned) and len(cleaned) < 50


def validate_quantified_cost(
    cost: Any,
    field_name: str = "deciding_check_cost",
    *,
    allow_zero: bool = False,
) -> tuple[bool, str]:
    """Validate that *cost* is quantified with numeric magnitude and non-placeholder unit."""
    if isinstance(cost, Mapping):
        raw_est = cost.get("estimate")
        raw_unit = cost.get("unit")
        if raw_est is None or isinstance(raw_est, bool) or not isinstance(raw_est, (int, float)):
            return False, f"{field_name}.estimate must be a finite number"
        est = float(raw_est)
        if not math.isfinite(est):
            return False, f"{field_name}.estimate must be finite"
        if allow_zero:
            if est < 0:
                return False, f"{field_name}.estimate must be >= 0"
        elif est <= 0:
            return False, f"{field_name}.estimate must be > 0"
        if is_epistemic_placeholder(raw_unit):
            return False, f"{field_name}.unit must be a non-empty non-placeholder unit string"
        return True, ""

    if isinstance(cost, str):
        s = cost.strip()
        if is_epistemic_placeholder(s):
            return False, f"{field_name} cannot be empty or placeholder ({cost!r})"
        low = " ".join(s.lower().split()).rstrip(".,;:!?")
        if low in _UNQUANTIFIED_COST_WORDS:
            return False, f"{field_name} must be quantified with numeric magnitude and unit, got {cost!r}"
        m = _COST_STRING_RE.match(s)
        if not m:
            return False, (
                f"{field_name} must include a numeric quantity and unit (e.g. '2 GPU-hours'), got {cost!r}"
            )
        num = float(m.group(1))
        unit = m.group(2).strip()
        if not math.isfinite(num) or (num < 0 if allow_zero else num <= 0):
            op = ">= 0" if allow_zero else "> 0"
            return False, f"{field_name} quantity must be {op}, got {cost!r}"
        if is_epistemic_placeholder(unit) or unit.lower() in _UNQUANTIFIED_COST_WORDS:
            return False, f"{field_name} unit must be concrete, got {unit!r}"
        return True, ""

    return False, f"{field_name} must be a quantified string or {{estimate, unit}} mapping"


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if item is None:
                continue
            s = str(item).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out
    return []


def normalize_blocked_scope(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize a ``[blocked_scope]`` dictionary into canonical selector lists."""
    src = dict(raw) if isinstance(raw, Mapping) else {}
    out: dict[str, Any] = {
        "description": str(src.get("description") or "").strip(),
        "independent_work_note": str(src.get("independent_work_note") or "").strip(),
    }
    for key in _SCOPE_SELECTOR_KEYS:
        out[key] = _normalize_str_list(src.get(key))
    return out


def _validate_blocked_scope_dict(
    raw: Any,
    *,
    require_non_empty: bool,
    prefix: str = "blocked_scope",
) -> list[str]:
    errs: list[str] = []
    if not isinstance(raw, Mapping):
        return [f"{prefix} must be a table/dict"]

    if require_non_empty and is_epistemic_placeholder(raw.get("description")):
        errs.append(f"{prefix}.description must be a non-empty non-placeholder string")
    elif raw.get("description") is not None and is_epistemic_placeholder(raw.get("description")):
        errs.append(f"{prefix}.description cannot be a placeholder")

    note = raw.get("independent_work_note")
    if note is not None and str(note).strip() and is_epistemic_placeholder(note):
        errs.append(f"{prefix}.independent_work_note cannot be a placeholder")

    selector_count = 0
    for key in _SCOPE_SELECTOR_KEYS:
        val = raw.get(key)
        if val is None:
            continue
        if not isinstance(val, (list, tuple)):
            errs.append(f"{prefix}.{key} must be a list of strings")
            continue
        for idx, entry in enumerate(val):
            if is_epistemic_placeholder(entry):
                errs.append(f"{prefix}.{key}[{idx}] cannot be empty or a placeholder/wildcard ({entry!r})")
            else:
                selector_count += 1

    if require_non_empty and selector_count < 1:
        errs.append(
            f"{prefix} must declare at least one non-empty selector among {', '.join(_SCOPE_SELECTOR_KEYS)}"
        )
    return errs


def validate_escalation_packet(
    raw: Mapping[str, Any],
    *,
    expected_id: str | None = None,
) -> list[str]:
    """Validate a parsed escalation packet dict against schema v1.0. Returns list of errors."""
    errors: list[str] = []

    schema_version = str(raw.get("schema_version") or "").strip()
    if schema_version != ESCALATION_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {ESCALATION_SCHEMA_VERSION!r}, got {schema_version!r}"
        )

    pid = str(raw.get("id") or "").strip()
    if not pid or not PACKET_ID_RE.match(pid):
        errors.append(f"id {pid!r} must match {PACKET_ID_RE.pattern}")
    elif expected_id is not None and pid != expected_id:
        errors.append(f"id {pid!r} does not match filename stem {expected_id!r}")

    status = str(raw.get("status") or "").strip()
    if status not in ("open", "resolved"):
        errors.append(f"status must be 'open' or 'resolved', got {status!r}")

    if not str(raw.get("created_at") or "").strip():
        errors.append("created_at is required")

    if is_generic_hedge(raw.get("decision_question")):
        errors.append("decision_question must be a concrete non-placeholder question")

    what_tried = raw.get("what_was_tried")
    if not isinstance(what_tried, list) or len(what_tried) < 1:
        errors.append("what_was_tried must be a non-empty list of strings")
    else:
        for i, item in enumerate(what_tried):
            if is_epistemic_placeholder(item):
                errors.append(f"what_was_tried[{i}] cannot be empty or placeholder")

    ev_paths = raw.get("evidence_paths")
    if not isinstance(ev_paths, list) or len(ev_paths) < 1:
        errors.append("evidence_paths must be a non-empty list of strings")
    else:
        for i, item in enumerate(ev_paths):
            if is_epistemic_placeholder(item):
                errors.append(f"evidence_paths[{i}] cannot be empty or placeholder")

    options = raw.get("options")
    option_ids: list[str] = []
    if not isinstance(options, list) or len(options) < 2:
        errors.append("options must contain at least 2 [[options]] entries")
    else:
        seen_ids: set[str] = set()
        for i, opt in enumerate(options):
            if not isinstance(opt, Mapping):
                errors.append(f"options[{i}] must be a table")
                continue
            oid = str(opt.get("id") or "").strip()
            if is_epistemic_placeholder(oid):
                errors.append(f"options[{i}].id cannot be empty or placeholder")
            elif oid in seen_ids:
                errors.append(f"options[{i}].id {oid!r} is duplicated")
            else:
                seen_ids.add(oid)
                option_ids.append(oid)
            if is_epistemic_placeholder(opt.get("label")):
                errors.append(f"options[{i}].label cannot be empty or placeholder")
            if is_epistemic_placeholder(opt.get("description")):
                errors.append(f"options[{i}].description cannot be empty or placeholder")

    cost_map = raw.get("cost_per_option")
    if not isinstance(cost_map, Mapping):
        errors.append("cost_per_option must be a table mapping every option id to a quantified cost")
    else:
        for oid in option_ids:
            if oid not in cost_map:
                errors.append(f"cost_per_option is missing entry for option {oid!r}")
            else:
                ok_cost, cost_err = validate_quantified_cost(
                    cost_map[oid], f"cost_per_option.{oid}", allow_zero=True
                )
                if not ok_cost:
                    errors.append(cost_err)

    rec = str(raw.get("recommendation") or "").strip()
    if not rec or (option_ids and rec not in option_ids):
        errors.append(f"recommendation {rec!r} must match one of options {option_ids}")

    if is_generic_hedge(raw.get("recommendation_basis")):
        errors.append("recommendation_basis must be a concrete non-placeholder justification")

    errors.extend(_validate_blocked_scope_dict(raw.get("blocked_scope"), require_non_empty=True))

    resolution = raw.get("resolution")
    if status == "open":
        if resolution is not None and resolution != {}:
            errors.append("resolution must be absent when status == 'open'")
    elif status == "resolved":
        if not isinstance(resolution, Mapping):
            errors.append("[resolution] table is required when status == 'resolved'")
        else:
            chosen = str(resolution.get("chosen_option") or "").strip()
            if not chosen or (option_ids and chosen not in option_ids):
                errors.append(f"resolution.chosen_option {chosen!r} must match an option id")
            if not str(resolution.get("resolved_at") or "").strip():
                errors.append("resolution.resolved_at is required")
            if is_epistemic_placeholder(resolution.get("resolved_by")):
                errors.append("resolution.resolved_by must be non-empty")
            rkind = str(resolution.get("resolved_kind") or "").strip()
            if rkind not in ("human", "chair"):
                errors.append(f"resolution.resolved_kind must be 'human' or 'chair', got {rkind!r}")
            amode = str(resolution.get("auth_mode") or "").strip()
            if amode not in ("tty", "token"):
                errors.append(f"resolution.auth_mode must be 'tty' or 'token', got {amode!r}")
            if is_epistemic_placeholder(resolution.get("resolution_note")):
                errors.append("resolution.resolution_note must be non-empty non-placeholder")

    return errors


def _dump_escalation_packet_toml(packet: Mapping[str, Any]) -> str:
    """Serialize a validated escalation packet dict to canonical TOML."""
    lines: list[str] = ["# Schema: bathos-escalation-packet-v1.0"]

    def _kv(k: str, v: Any) -> str:
        return f"{k} = {tomlkit.item(v).as_string()}"

    top_keys = (
        "schema_version",
        "id",
        "status",
        "created_at",
        "created_by",
        "campaign_id",
        "run_ids",
        "stepback_escalation_id",
        "decision_question",
        "what_was_tried",
        "evidence_paths",
        "recommendation",
        "recommendation_basis",
    )
    for k in top_keys:
        val = packet.get(k)
        if val is None:
            val = [] if k in ("run_ids", "what_was_tried", "evidence_paths") else ""
        lines.append(_kv(k, val))

    for opt in packet.get("options") or []:
        lines.append("")
        lines.append("[[options]]")
        lines.append(_kv("id", opt["id"]))
        lines.append(_kv("label", opt["label"]))
        lines.append(_kv("description", opt["description"]))

    lines.append("")
    lines.append("[cost_per_option]")
    for opt_id, cost_val in (packet.get("cost_per_option") or {}).items():
        lines.append(_kv(opt_id, cost_val))

    bs = normalize_blocked_scope(packet.get("blocked_scope"))
    lines.append("")
    lines.append("[blocked_scope]")
    lines.append(_kv("description", bs["description"]))
    if bs["independent_work_note"]:
        lines.append(_kv("independent_work_note", bs["independent_work_note"]))
    for key in _SCOPE_SELECTOR_KEYS:
        if bs[key]:
            lines.append(_kv(key, bs[key]))

    res = packet.get("resolution")
    if isinstance(res, Mapping) and res:
        lines.append("")
        lines.append("[resolution]")
        for rk in (
            "chosen_option",
            "resolved_at",
            "resolved_by",
            "resolved_kind",
            "auth_mode",
            "resolution_note",
        ):
            if rk in res and res[rk] is not None:
                lines.append(_kv(rk, res[rk]))

    return "\n".join(lines) + "\n"


def load_escalation_packet(
    packet_id: str,
    workspace_root: Path | str | None = None,
    *,
    validate: bool = True,
) -> dict[str, Any]:
    """Load and optionally validate ``.bth/escalations/<packet_id>.toml``."""
    pid = (packet_id or "").strip()
    if not pid or is_epistemic_placeholder(pid):
        raise EscalationPacketInvalidError("Escalation packet id cannot be empty or placeholder")
    root = _resolve_root(workspace_root)
    path = escalation_packet_path(pid, root)
    if not path.is_file():
        raise EscalationPacketNotFoundError(
            f"Escalation packet {pid!r} not found at {path}", packet_id=pid
        )
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EscalationPacketInvalidError(
            f"Failed to parse escalation packet {path}: {exc}", packet_id=pid, errors=[str(exc)]
        ) from exc

    if validate:
        errs = validate_escalation_packet(data, expected_id=pid)
        if errs:
            raise EscalationPacketInvalidError(
                f"Invalid escalation packet {pid!r}: {'; '.join(errs)}",
                packet_id=pid,
                errors=errs,
            )
    out = dict(data)
    out["_path"] = str(path)
    return out


def validate_escalation_packet_file(
    path_or_id: str | Path,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Validate an escalation packet by file path or packet id."""
    root = _resolve_root(workspace_root)
    candidate = Path(path_or_id)
    if not candidate.is_file() and candidate.suffix != ".toml":
        candidate = escalation_packet_path(str(path_or_id), root)
    elif not candidate.is_absolute() and not candidate.is_file():
        candidate = root / candidate
    if not candidate.is_file():
        raise EscalationPacketNotFoundError(
            f"Escalation packet not found: {path_or_id}", packet_id=str(path_or_id)
        )
    try:
        data = tomllib.loads(candidate.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EscalationPacketInvalidError(
            f"Failed to parse escalation packet {candidate}: {exc}", errors=[str(exc)]
        ) from exc
    errs = validate_escalation_packet(data, expected_id=candidate.stem)
    if errs:
        raise EscalationPacketInvalidError(
            f"Escalation packet {candidate.name} failed validation: {'; '.join(errs)}",
            packet_id=str(data.get("id") or candidate.stem),
            errors=errs,
        )
    return {
        "ok": True,
        "id": data["id"],
        "status": data["status"],
        "path": str(candidate),
        "blocked_scope": normalize_blocked_scope(data.get("blocked_scope")),
    }


def list_escalation_packets(
    workspace_root: Path | str | None = None,
    *,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List escalation packets under ``<workspace_root>/.bth/escalations/*.toml``."""
    d = escalations_dir(workspace_root)
    if not d.is_dir():
        return []
    packets: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.toml")):
        try:
            data = tomllib.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            packets.append({"id": p.stem, "status": "invalid", "_path": str(p), "_parse_error": str(exc)})
            continue
        errs = validate_escalation_packet(data, expected_id=p.stem)
        rec = dict(data)
        rec["_path"] = str(p)
        if errs:
            rec["_validation_errors"] = errs
        if status and rec.get("status") != status:
            continue
        packets.append(rec)
    return packets


def create_escalation_packet(
    *,
    packet_id: str,
    decision_question: str,
    what_was_tried: list[str],
    evidence_paths: list[str],
    options: list[dict[str, Any]],
    cost_per_option: Mapping[str, Any],
    recommendation: str,
    recommendation_basis: str,
    blocked_scope: Mapping[str, Any],
    campaign_id: str = "",
    run_ids: list[str] | None = None,
    stepback_escalation_id: str = "",
    created_by: str = "",
    workspace_root: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Validate and atomically write a new ``open`` escalation packet TOML file."""
    root = _resolve_root(workspace_root)
    pid = (packet_id or "").strip()
    now_iso = datetime.now(UTC).isoformat()
    packet: dict[str, Any] = {
        "schema_version": ESCALATION_SCHEMA_VERSION,
        "id": pid,
        "status": "open",
        "created_at": now_iso,
        "created_by": (created_by or os.environ.get("USER") or "bathos").strip(),
        "campaign_id": (campaign_id or "").strip(),
        "run_ids": _normalize_str_list(run_ids),
        "stepback_escalation_id": (stepback_escalation_id or "").strip(),
        "decision_question": (decision_question or "").strip(),
        "what_was_tried": _normalize_str_list(what_was_tried),
        "evidence_paths": _normalize_str_list(evidence_paths),
        "options": [
            {
                "id": str(o.get("id") or "").strip(),
                "label": str(o.get("label") or "").strip(),
                "description": str(o.get("description") or "").strip(),
            }
            for o in (options or [])
            if isinstance(o, Mapping)
        ],
        "cost_per_option": {str(k).strip(): str(v).strip() for k, v in (cost_per_option or {}).items()},
        "recommendation": (recommendation or "").strip(),
        "recommendation_basis": (recommendation_basis or "").strip(),
        "blocked_scope": normalize_blocked_scope(blocked_scope),
    }

    errs = validate_escalation_packet(packet, expected_id=pid if PACKET_ID_RE.match(pid) else None)
    if errs:
        raise EscalationPacketInvalidError(
            f"Escalation packet {pid!r} is invalid: {'; '.join(errs)}",
            packet_id=pid,
            errors=errs,
        )

    path = escalation_packet_path(pid, root)
    with _escalations_lock(root):
        if path.exists() and not force:
            raise EscalationPacketConflictError(
                f"Escalation packet {pid!r} already exists at {path}",
                packet_id=pid,
            )
        toml_text = _dump_escalation_packet_toml(packet)
        # Round-trip check before writing
        tomllib.loads(toml_text)
        _atomic_write_text(path, toml_text)

    packet["_path"] = str(path)
    return packet


def create_escalation_packet_from_payload(
    payload: Any,
    *,
    workspace_root: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Create an escalation packet from an ``EscalationPacketPayload`` or raw dict."""
    from bathos.authoring.models import EscalationPacketPayload, unknown_keys

    if isinstance(payload, Mapping):
        try:
            model = EscalationPacketPayload.model_validate(payload)
        except Exception as exc:
            raise EscalationPacketInvalidError(f"Invalid escalation packet payload: {exc}") from exc
    elif isinstance(payload, EscalationPacketPayload):
        model = payload
    else:
        raise EscalationPacketInvalidError("Expected EscalationPacketPayload or dict")

    extras = unknown_keys(model)
    if extras:
        raise EscalationPacketInvalidError(
            f"Unknown field(s) in escalation packet payload: {', '.join(extras)}",
            errors=extras,
        )

    blocked_scope = {
        "description": model.blocked_scope_description,
        "independent_work_note": model.blocked_scope_independent_work_note or "",
        "campaigns": list(model.blocked_scope_campaigns),
        "stems": list(model.blocked_scope_stems),
        "claims": list(model.blocked_scope_claims),
        "hypotheses": list(model.blocked_scope_hypotheses),
        "run_ids": list(model.blocked_scope_run_ids),
        "paths": list(model.blocked_scope_paths),
    }
    return create_escalation_packet(
        packet_id=model.id,
        decision_question=model.decision_question,
        what_was_tried=list(model.what_was_tried),
        evidence_paths=list(model.evidence_paths),
        options=[o.model_dump() for o in model.options],
        cost_per_option=dict(model.cost_per_option),
        recommendation=model.recommendation,
        recommendation_basis=model.recommendation_basis,
        blocked_scope=blocked_scope,
        campaign_id=model.campaign_id,
        run_ids=list(model.run_ids),
        stepback_escalation_id=model.stepback_escalation_id,
        created_by=model.created_by,
        workspace_root=workspace_root,
        force=force,
    )


def resolve_escalation_packet(
    packet_id: str,
    *,
    chosen_option: str,
    resolution_note: str,
    workspace_root: Path | str | None = None,
    resolved_by: str = "",
    resolved_kind: str = "chair",
    interactive_tty: bool | None = None,
    chair_token: str | None = None,
    strict_agent_refusal: bool = False,
) -> dict[str, Any]:
    """Transition an ``open`` escalation packet to ``resolved`` under Human Chair Invariance."""
    if strict_agent_refusal or is_agent_environment():
        raise StepBackAgentOverrideRefusedError(
            "Autonomous agents are strictly forbidden from resolving escalation packets; "
            "a human chair must run `bth escalate resolve` from an interactive TTY."
        )

    auth_mode = require_human_chair(interactive_tty=interactive_tty, chair_token=chair_token)

    root = _resolve_root(workspace_root)
    pid = (packet_id or "").strip()
    if not pid or is_epistemic_placeholder(pid):
        raise EscalationPacketInvalidError("packet_id cannot be empty or placeholder")

    chosen = (chosen_option or "").strip()
    note = (resolution_note or "").strip()
    rkind = (resolved_kind or "chair").strip().lower()
    rby = (resolved_by or os.environ.get("USER") or "chair").strip()
    if rkind not in ("human", "chair"):
        raise EscalationPacketInvalidError(
            f"resolved_kind must be 'human' or 'chair', got {resolved_kind!r}", packet_id=pid
        )
    if is_epistemic_placeholder(note):
        raise EscalationPacketInvalidError(
            "resolution_note must be a non-empty non-placeholder rationale", packet_id=pid
        )
    if is_epistemic_placeholder(rby):
        raise EscalationPacketInvalidError(
            "resolved_by must be a non-empty non-placeholder identifier", packet_id=pid
        )

    path = escalation_packet_path(pid, root)
    with _escalations_lock(root):
        packet = load_escalation_packet(pid, root, validate=True)
        if packet.get("status") == "resolved":
            raise EscalationPacketConflictError(
                f"Escalation packet {pid!r} is already resolved", packet_id=pid
            )
        valid_options = [str(o.get("id") or "") for o in packet.get("options") or []]
        if chosen not in valid_options:
            raise EscalationPacketInvalidError(
                f"chosen_option {chosen!r} is not in packet options {valid_options}",
                packet_id=pid,
            )

        updated = dict(packet)
        updated.pop("_path", None)
        updated["status"] = "resolved"
        updated["resolution"] = {
            "chosen_option": chosen,
            "resolved_at": datetime.now(UTC).isoformat(),
            "resolved_by": rby,
            "resolved_kind": rkind,
            "auth_mode": auth_mode,
            "resolution_note": note,
        }
        errs = validate_escalation_packet(updated, expected_id=pid)
        if errs:
            raise EscalationPacketInvalidError(
                f"Resolved packet {pid!r} failed validation: {'; '.join(errs)}",
                packet_id=pid,
                errors=errs,
            )
        toml_text = _dump_escalation_packet_toml(updated)
        tomllib.loads(toml_text)
        _atomic_write_text(path, toml_text)

    updated["_path"] = str(path)
    return updated


def validate_epistemic_outcome_payload(
    outcome_label: str,
    payload: Mapping[str, Any] | None,
    *,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Fail-closed validation of epistemic outcome structural metadata."""
    label = (outcome_label or "").strip()
    if label not in EPISTEMIC_OUTCOME_LABELS:
        raise EpistemicOutcomeInvalidError(
            f"Unknown epistemic outcome label {outcome_label!r}; expected one of {sorted(EPISTEMIC_OUTCOME_LABELS)}",
            outcome_label=label,
        )
    if not isinstance(payload, Mapping):
        raise EpistemicOutcomeInvalidError(
            f"Epistemic outcome {label!r} requires a structured metadata dict",
            outcome_label=label,
        )

    errors: list[str] = []
    normalized: dict[str, Any] = {"outcome_label": label}

    if label == "undecidable_with_this_data":
        deciding_check = payload.get("deciding_check")
        if is_generic_hedge(deciding_check):
            errors.append(
                "deciding_check must name a concrete discriminating check (placeholders/hedges like 'more data' are rejected)"
            )
        else:
            normalized["deciding_check"] = str(deciding_check).strip()

        ok_cost, cost_err = validate_quantified_cost(
            payload.get("deciding_check_cost"), "deciding_check_cost", allow_zero=False
        )
        if not ok_cost:
            errors.append(cost_err)
        else:
            raw_cost = payload["deciding_check_cost"]
            normalized["deciding_check_cost"] = (
                dict(raw_cost) if isinstance(raw_cost, Mapping) else str(raw_cost).strip()
            )

        if "rivals" in payload and payload["rivals"] is not None:
            rivals_raw = payload["rivals"]
            if isinstance(rivals_raw, str):
                if is_epistemic_placeholder(rivals_raw):
                    errors.append("rivals cannot be a placeholder")
                else:
                    normalized["rivals"] = [rivals_raw.strip()]
            elif isinstance(rivals_raw, list):
                rivals_clean: list[str] = []
                for idx, rv in enumerate(rivals_raw):
                    if is_epistemic_placeholder(rv):
                        errors.append(f"rivals[{idx}] cannot be empty or placeholder")
                    else:
                        rivals_clean.append(str(rv).strip())
                normalized["rivals"] = rivals_clean
            else:
                errors.append("rivals must be a string or list of strings")

        if "blocked_scope" in payload and payload["blocked_scope"] is not None:
            bs_errs = _validate_blocked_scope_dict(
                payload["blocked_scope"], require_non_empty=False
            )
            errors.extend(bs_errs)
            if not bs_errs:
                normalized["blocked_scope"] = normalize_blocked_scope(payload["blocked_scope"])

    elif label == "escalated":
        pid = str(payload.get("escalation_packet_id") or "").strip()
        if is_epistemic_placeholder(pid):
            errors.append("escalation_packet_id must be a non-empty non-placeholder packet id")
        else:
            try:
                pkt = load_escalation_packet(pid, workspace_root=workspace_root, validate=True)
                if pkt.get("status") != "open":
                    errors.append(
                        f"escalation packet {pid!r} must have status == 'open' (got {pkt.get('status')!r})"
                    )
                else:
                    normalized["escalation_packet_id"] = pid
            except (EscalationPacketNotFoundError, EscalationPacketInvalidError) as exc:
                errors.append(str(exc))

    elif label == "stopped_no_decision_change":
        sb = payload.get("stop_basis")
        if not isinstance(sb, Mapping):
            errors.append(
                "stopped_no_decision_change requires a stop_basis dict with decision, remaining_options, and why_unchanged"
            )
        else:
            decision = sb.get("decision")
            why = sb.get("why_unchanged")
            rem = sb.get("remaining_options")
            if is_generic_hedge(decision):
                errors.append("stop_basis.decision must be a concrete non-placeholder decision")
            if is_generic_hedge(why):
                errors.append(
                    "stop_basis.why_unchanged must explain concretely why no remaining option changes the decision"
                )
            if not isinstance(rem, list) or len(rem) < 1:
                errors.append("stop_basis.remaining_options must be a non-empty list of strings")
            else:
                for idx, opt in enumerate(rem):
                    if is_generic_hedge(opt):
                        errors.append(
                            f"stop_basis.remaining_options[{idx}] cannot be empty, placeholder, or hedge"
                        )
            redir = sb.get("redirect_budget_to")
            if redir is not None and str(redir).strip() and is_epistemic_placeholder(redir):
                errors.append("stop_basis.redirect_budget_to cannot be a placeholder")

            if not errors:
                sb_clean: dict[str, Any] = {
                    "decision": str(decision).strip(),
                    "remaining_options": [str(x).strip() for x in rem],  # type: ignore[union-attr]
                    "why_unchanged": str(why).strip(),
                }
                if redir is not None and str(redir).strip():
                    sb_clean["redirect_budget_to"] = str(redir).strip()
                normalized["stop_basis"] = sb_clean

    if errors:
        raise EpistemicOutcomeInvalidError(
            f"Invalid {label!r} epistemic payload: {'; '.join(errors)}",
            outcome_label=label,
            errors=errors,
        )

    return normalized


def _parse_metadata_dict(raw_meta: Any) -> dict[str, Any]:
    if isinstance(raw_meta, Mapping):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        with contextlib.suppress(Exception):
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
    return {}


def _extract_stem_from_paths_or_cmd(
    *,
    sidecar_path: str = "",
    command: str = "",
    argv: Any = None,
) -> str:
    if sidecar_path:
        name = Path(str(sidecar_path).replace("\\", "/")).name
        if name.endswith(".bth.toml"):
            return name[: -len(".bth.toml")]
        if name:
            return Path(name).stem
    tokens: list[str] = []
    if isinstance(argv, (list, tuple)):
        tokens = [str(t) for t in argv]
    elif isinstance(argv, str) and argv.strip():
        with contextlib.suppress(Exception):
            parsed = json.loads(argv)
            if isinstance(parsed, list):
                tokens = [str(t) for t in parsed]
        if not tokens:
            tokens = argv.split()
    elif command:
        tokens = command.split()
    for tok in tokens:
        clean = tok.strip("\"'")
        if clean.endswith((".py", ".sh", ".slurm", ".rs")):
            return Path(clean.replace("\\", "/")).stem
    return ""


def _parse_str_list_field(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        with contextlib.suppress(Exception):
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
    return []


def _run_sort_key(run_row: Mapping[str, Any]) -> tuple[str, str]:
    ts = run_row.get("timestamp")
    ts_str = ts.isoformat() if hasattr(ts, "isoformat") else str(ts or "")
    return (ts_str, str(run_row.get("id") or ""))


def _iter_catalog_runs(
    catalog_dir: Path | None,
    *,
    db: Any | None = None,
    workspace_root: Path | None = None,
    cool_runs: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Read non-hidden catalog runs across DB (index.db/bathos.db) and cool Parquet.

    In log mode the folded index is authoritative, so the global cool-tier
    ``read_runs`` scan is skipped. An explicit ``cool_runs`` list (including
    ``[]``) is used in place of that scan. Legacy mixed warm/cool catalogs
    still merge uncompacted fragments.
    """
    cat_dir = catalog_dir if catalog_dir is not None else default_catalog_dir()
    by_id: dict[str, dict[str, Any]] = {}

    owns_db = False
    con = db
    if con is None and cat_dir is not None and catalog_readable(cat_dir):
        with contextlib.suppress(Exception):
            con = connect_read(cat_dir, read_only=True)
            owns_db = True

    try:
        if con is not None:
            runs_tbl = "runs"
            with contextlib.suppress(Exception):
                tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
                if "runs_current" in tables:
                    runs_tbl = "runs_current"
            rows: list[tuple[Any, ...]] = []
            try:
                rows = con.execute(
                    f"""
                    SELECT id, project_slug, command, argv, sidecar_path, sidecar_sha256,
                           script_sha256, status, exit_code, outcome, campaign_id,
                           parent_run_id, timestamp, metadata, claim_discriminates,
                           claim_isolates, epistemic_class
                    FROM {runs_tbl}
                    """
                ).fetchall()
            except Exception:
                with contextlib.suppress(Exception):
                    rows = [
                        (*r, None, None, None)
                        for r in con.execute(
                            f"""
                            SELECT id, project_slug, command, argv, sidecar_path, sidecar_sha256,
                                   script_sha256, status, exit_code, outcome, campaign_id,
                                   parent_run_id, timestamp, metadata
                            FROM {runs_tbl}
                            """
                        ).fetchall()
                    ]
            for row in rows:
                (
                    rid,
                    slug,
                    cmd,
                    argv_val,
                    sp,
                    sc_sha,
                    sr_sha,
                    status,
                    exit_code,
                    outcome,
                    cid,
                    parent_id,
                    ts,
                    meta_raw,
                    c_disc,
                    c_iso,
                    e_class,
                ) = row
                if not rid:
                    continue
                by_id[str(rid)] = {
                    "id": str(rid),
                    "project_slug": str(slug or ""),
                    "command": str(cmd or ""),
                    "argv": argv_val,
                    "sidecar_path": str(sp or ""),
                    "sidecar_sha256": str(sc_sha or ""),
                    "script_sha256": str(sr_sha or ""),
                    "status": str(status or ""),
                    "exit_code": exit_code,
                    "outcome": str(outcome or ""),
                    "campaign_id": str(cid or ""),
                    "parent_run_id": str(parent_id or ""),
                    "timestamp": ts,
                    "metadata": _parse_metadata_dict(meta_raw),
                    "claim_discriminates": _parse_str_list_field(c_disc),
                    "claim_isolates": _parse_str_list_field(c_iso),
                    "epistemic_class": str(e_class or ""),
                }
    finally:
        if owns_db and con is not None:
            with contextlib.suppress(Exception):
                con.close()

    if cat_dir is not None:
        pool = cool_runs
        scan_cool = pool is None
        if scan_cool:
            from bathos.runlog.mode import is_log_mode

            # Log mode: index.db already holds folded runs; skip legacy Parquet glob.
            if is_log_mode(cat_dir) or not (cat_dir / "runs").is_dir():
                pool = []
                scan_cool = False
        if scan_cool:
            with contextlib.suppress(Exception):
                from bathos.catalog import read_runs

                pool = read_runs(cat_dir)
        if pool:
            with contextlib.suppress(Exception):
                for r in pool:
                    if r.id in by_id:
                        continue
                    by_id[r.id] = {
                        "id": r.id,
                        "project_slug": str(r.project_slug or ""),
                        "command": str(r.command or ""),
                        "argv": r.argv,
                        "sidecar_path": str(r.sidecar_path or ""),
                        "sidecar_sha256": str(r.sidecar_sha256 or ""),
                        "script_sha256": str(r.script_sha256 or ""),
                        "status": str(r.status or ""),
                        "exit_code": r.exit_code,
                        "outcome": str(r.outcome or ""),
                        "campaign_id": str(r.campaign_id or ""),
                        "parent_run_id": str(r.parent_run_id or ""),
                        "timestamp": r.timestamp,
                        "metadata": _parse_metadata_dict(r.metadata),
                        "claim_discriminates": _parse_str_list_field(getattr(r, "claim_discriminates", None)),
                        "claim_isolates": _parse_str_list_field(getattr(r, "claim_isolates", None)),
                        "epistemic_class": str(getattr(r, "epistemic_class", "") or ""),
                    }

    runs = list(by_id.values())
    if runs and cat_dir is not None:
        with contextlib.suppress(Exception):
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                [r["id"] for r in runs],
                cat_dir,
                db=db,
                workspace_root=workspace_root,
            )
            runs = [r for r in runs if not (v_map.get(r["id"]) and v_map[r["id"]].is_hidden)]

    for r in runs:
        r["stem"] = _extract_stem_from_paths_or_cmd(
            sidecar_path=r.get("sidecar_path", ""),
            command=r.get("command", ""),
            argv=r.get("argv"),
        )
    runs.sort(key=_run_sort_key)
    return runs


def _resolve_sidecar_hypothesis(
    sidecar_path: str,
    workspace_root: Path | None,
    *,
    catalog_dir: Path | None = None,
    sidecar_sha256: str = "",
    run_id: str = "",
    db: Any | None = None,
) -> str:
    if sidecar_sha256:
        with contextlib.suppress(Exception):
            from bathos.sidecar import resolve_sidecar_for_run

            sc = resolve_sidecar_for_run(
                sidecar_path,
                catalog_dir=catalog_dir,
                sidecar_sha256=sidecar_sha256,
                run_id=run_id,
                db=db,
            )
            if sc is not None and (
                not getattr(sc, "source_sha256", "") or sc.source_sha256 == sidecar_sha256
            ):
                return str(sc.hypothesis or "").strip()
    if not sidecar_path:
        return ""
    import hashlib as _hashlib

    candidates = [Path(sidecar_path)]
    if workspace_root is not None and not Path(sidecar_path).is_absolute():
        candidates.insert(0, workspace_root / sidecar_path)
    for cand in candidates:
        if cand.is_file():
            with contextlib.suppress(Exception):
                if sidecar_sha256 and _hashlib.sha256(cand.read_bytes()).hexdigest() != sidecar_sha256:
                    continue
                sc = parse_sidecar(cand)
                return str(sc.hypothesis or "").strip()
    return ""


def effective_blocked_scope(
    packet: Mapping[str, Any],
    *,
    catalog_dir: Path | None = None,
    db: Any | None = None,
    workspace_root: Path | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return ``packet['blocked_scope']`` auto-unioned with its own campaign, run_ids, and stems while open."""
    scope = normalize_blocked_scope(packet.get("blocked_scope"))
    if packet.get("status") != "open":
        return scope

    campaigns = set(scope["campaigns"])
    run_ids = set(scope["run_ids"])
    stems = set(scope["stems"])
    paths = set(scope["paths"])

    pkt_cid = str(packet.get("campaign_id") or "").strip()
    if pkt_cid:
        campaigns.add(pkt_cid)
    for rid in packet.get("run_ids") or []:
        if str(rid).strip():
            run_ids.add(str(rid).strip())

    pid = str(packet.get("id") or "").strip()
    if runs is None and (catalog_dir is not None or db is not None):
        runs = _iter_catalog_runs(catalog_dir, db=db, workspace_root=workspace_root)
    for r in runs or []:
        ep = r.get("metadata", {}).get("epistemic_outcome")
        linked = (
            r["id"] in run_ids
            or (isinstance(ep, Mapping) and str(ep.get("escalation_packet_id") or "").strip() == pid)
        )
        if linked:
            run_ids.add(r["id"])
            if r.get("campaign_id"):
                campaigns.add(r["campaign_id"])
            if r.get("stem"):
                stems.add(r["stem"])
            if r.get("sidecar_path"):
                paths.add(r["sidecar_path"])

    scope["campaigns"] = sorted(campaigns)
    scope["run_ids"] = sorted(run_ids)
    scope["stems"] = sorted(stems)
    scope["paths"] = sorted(paths)
    return scope


def _run_blocked_scope(run_row: Mapping[str, Any], workspace_root: Path | None) -> dict[str, Any]:
    ep = run_row.get("metadata", {}).get("epistemic_outcome")
    raw_bs = ep.get("blocked_scope") if isinstance(ep, Mapping) else None
    scope = normalize_blocked_scope(raw_bs if isinstance(raw_bs, Mapping) else None)
    campaigns = set(scope["campaigns"])
    stems = set(scope["stems"])
    run_ids = set(scope["run_ids"])
    claims = set(scope["claims"])
    hypotheses = set(scope["hypotheses"])
    paths = set(scope["paths"])

    run_ids.add(str(run_row["id"]))
    if run_row.get("campaign_id"):
        campaigns.add(str(run_row["campaign_id"]))
    if run_row.get("stem"):
        stems.add(str(run_row["stem"]))
    if run_row.get("sidecar_path"):
        paths.add(str(run_row["sidecar_path"]))
    for h in run_row.get("claim_discriminates") or []:
        hypotheses.add(str(h))
    hyp_text = _resolve_sidecar_hypothesis(
        str(run_row.get("sidecar_path") or ""),
        workspace_root,
        sidecar_sha256=str(run_row.get("sidecar_sha256") or ""),
        run_id=str(run_row.get("id") or ""),
    )
    if hyp_text:
        hypotheses.add(hyp_text)

    scope["campaigns"] = sorted(campaigns)
    scope["stems"] = sorted(stems)
    scope["run_ids"] = sorted(run_ids)
    scope["claims"] = sorted(claims)
    scope["hypotheses"] = sorted(hypotheses)
    scope["paths"] = sorted(paths)
    return scope


def _is_run_enforced_or_confirmatory(run_row: Mapping[str, Any], workspace_root: Path | None) -> bool:
    e_class = str(run_row.get("epistemic_class") or "").strip().lower()
    if e_class == "confirmatory":
        return True
    sp = str(run_row.get("sidecar_path") or "").strip()
    if sp:
        from bathos.sidecar import is_in_enforced_dir

        p = Path(sp)
        if workspace_root is not None and not p.is_absolute():
            p = workspace_root / p
        with contextlib.suppress(Exception):
            if is_in_enforced_dir(p):
                return True
    return False


def _discharging_run_for_undecidable(
    undec_run: Mapping[str, Any],
    undec_scope: Mapping[str, Any],
    all_runs: list[dict[str, Any]],
    workspace_root: Path | None,
) -> dict[str, Any] | None:
    """Return the first later run that validly discharges *undec_run*, or None."""
    target_id = str(undec_run["id"])
    target_key = _run_sort_key(undec_run)
    strict_target = _is_run_enforced_or_confirmatory(undec_run, workspace_root)
    non_verdict = NEUTRAL_OUTCOME_LABELS | EPISTEMIC_OUTCOME_LABELS | {"error"}

    for cand in all_runs:
        if cand["id"] == target_id or _run_sort_key(cand) <= target_key:
            continue
        if cand.get("status") != "completed" or cand.get("exit_code") != 0:
            continue
        meta = cand.get("metadata") or {}
        dec_for = str(meta.get("deciding_check_for") or "").strip()
        if not dec_for:
            continue
        if not (dec_for == target_id or (len(dec_for) >= 8 and target_id.startswith(dec_for))):
            continue

        cand_outcome = str(cand.get("outcome") or "").strip()
        has_sidecar = bool(cand.get("sidecar_path") or cand.get("sidecar_sha256"))
        payload_keys = {
            k
            for k in meta
            if k
            not in (
                "deciding_check_for",
                "epistemic_outcome",
                "outcome_values",
                "run_label",
                "requires_waiver",
                "prereg_anchor",
                "holdout",
                "holdout_verified",
                "sanity_check",
                "reaped",
            )
        }

        if strict_target:
            if not has_sidecar or cand_outcome in non_verdict:
                continue
        else:
            if cand_outcome == "observed":
                if not (has_sidecar and payload_keys):
                    continue
            elif cand_outcome in non_verdict:
                continue

        # Scope/campaign linkage check: candidate must actually connect to undec_run's line.
        cand_cid = str(cand.get("campaign_id") or "").strip()
        undec_cid = str(undec_run.get("campaign_id") or "").strip()
        linked = bool(
            (undec_cid and cand_cid and cand_cid == undec_cid)
            or str(cand.get("parent_run_id") or "").strip() == target_id
            or (cand.get("stem") and cand["stem"] in (undec_scope.get("stems") or []))
            or (cand_cid and cand_cid in (undec_scope.get("campaigns") or []))
            or (set(cand.get("claim_discriminates") or []) & set(undec_scope.get("hypotheses") or []))
            or (cand.get("sidecar_path") and cand["sidecar_path"] in (undec_scope.get("paths") or []))
        )

        if linked:
            return cand

    return None


def _packet_resolves_run(
    packet: Mapping[str, Any],
    run_row: Mapping[str, Any],
) -> bool:
    if packet.get("status") != "resolved":
        return False
    res = packet.get("resolution") or {}
    res_at = str(res.get("resolved_at") or "")
    run_ts = _run_sort_key(run_row)[0]
    if res_at and run_ts and res_at < run_ts:
        return False
    scope = normalize_blocked_scope(packet.get("blocked_scope"))
    if run_row["id"] in (packet.get("run_ids") or []) or run_row["id"] in scope["run_ids"]:
        return True
    cid = str(run_row.get("campaign_id") or "")
    if cid and (cid == str(packet.get("campaign_id") or "") or cid in scope["campaigns"]):
        return True
    stem = str(run_row.get("stem") or "")
    return bool(stem and stem in scope["stems"])


def discover_active_epistemic_blockers(
    workspace_root: Path | str | None = None,
    catalog_dir: Path | None = None,
    db: Any | None = None,
) -> dict[str, Any]:
    """Discover all active epistemic blockers across packets and catalog runs."""
    root = _resolve_root(workspace_root)
    cat_dir = catalog_dir if catalog_dir is not None else default_catalog_dir()
    packets = list_escalation_packets(root)
    runs = _iter_catalog_runs(cat_dir, db=db, workspace_root=root)

    open_packets: list[dict[str, Any]] = []
    resolved_packets: list[dict[str, Any]] = []
    invalid_packets: list[dict[str, Any]] = []
    resolved_packet_ids: set[str] = set()
    open_packet_ids: set[str] = set()

    for pkt in packets:
        if pkt.get("_parse_error") or pkt.get("_validation_errors"):
            invalid_packets.append(pkt)
            continue
        if pkt.get("status") == "open":
            eff = effective_blocked_scope(pkt, catalog_dir=cat_dir, db=db, workspace_root=root, runs=runs)
            entry = dict(pkt)
            entry["effective_blocked_scope"] = eff
            open_packets.append(entry)
            open_packet_ids.add(str(pkt["id"]))
        elif pkt.get("status") == "resolved":
            resolved_packets.append(pkt)
            resolved_packet_ids.add(str(pkt["id"]))

    unlinked_escalated_runs: list[dict[str, Any]] = []
    unresolved_undecidable_runs: list[dict[str, Any]] = []
    active_stopped_runs: list[dict[str, Any]] = []

    for r in runs:
        outcome = str(r.get("outcome") or "").strip()
        if outcome == "escalated":
            ep = r.get("metadata", {}).get("epistemic_outcome")
            pid = str(ep.get("escalation_packet_id") or "").strip() if isinstance(ep, Mapping) else ""
            if pid not in resolved_packet_ids and pid not in open_packet_ids:
                unlinked_escalated_runs.append(
                    {
                        "run": r,
                        "packet_id": pid,
                        "effective_blocked_scope": _run_blocked_scope(r, root),
                    }
                )
        elif outcome == "undecidable_with_this_data":
            scope = _run_blocked_scope(r, root)
            if any(_packet_resolves_run(p, r) for p in resolved_packets):
                continue
            discharged_by = _discharging_run_for_undecidable(r, scope, runs, root)
            if discharged_by is None:
                unresolved_undecidable_runs.append(
                    {
                        "run": r,
                        "blocked_scope": scope,
                    }
                )
        elif outcome == "stopped_no_decision_change":
            if any(_packet_resolves_run(p, r) for p in resolved_packets):
                continue
            active_stopped_runs.append(
                {
                    "run": r,
                    "blocked_scope": _run_blocked_scope(r, root),
                    "hypothesis": _resolve_sidecar_hypothesis(
                        str(r.get("sidecar_path") or ""),
                        root,
                        catalog_dir=cat_dir,
                        sidecar_sha256=str(r.get("sidecar_sha256") or ""),
                        run_id=str(r.get("id") or ""),
                        db=db,
                    ),
                }
            )

    return {
        "open_escalation_packets": open_packets,
        "resolved_escalation_packets": resolved_packets,
        "invalid_escalation_packets": invalid_packets,
        "unlinked_escalated_runs": unlinked_escalated_runs,
        "unresolved_undecidable_runs": unresolved_undecidable_runs,
        "active_stopped_runs": active_stopped_runs,
        "runs": runs,
    }


def _match_path(candidate: str, patterns: Iterable[str]) -> bool:
    cand_norm = candidate.replace("\\", "/").strip()
    if not cand_norm:
        return False
    for pat in patterns:
        pat_norm = str(pat).replace("\\", "/").strip()
        if not pat_norm:
            continue
        if cand_norm == pat_norm or cand_norm.endswith("/" + pat_norm) or fnmatch.fnmatchcase(cand_norm, pat_norm):
            return True
    return False


def _match_campaign_id(target_cid: str, blocked_campaigns: Iterable[str]) -> bool:
    t = target_cid.strip()
    if not t:
        return False
    for bc in blocked_campaigns:
        b = str(bc).strip()
        if not b:
            continue
        if t == b or (len(b) >= 8 and t.startswith(b)) or (len(t) >= 8 and b.startswith(t)):
            return True
    return False


def _resolve_target_claim_and_hypotheses(
    *,
    campaign_id: str = "",
    sidecar: Sidecar | None = None,
    claim_paths: Iterable[str] = (),
    hypotheses: Iterable[str] = (),
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
    db: Any | None = None,
) -> tuple[set[str], set[str]]:
    resolved_claims: set[str] = {str(c).strip() for c in claim_paths if str(c).strip()}
    resolved_hyps: set[str] = {str(h).strip() for h in hypotheses if str(h).strip()}

    if sidecar is not None:
        if sidecar.hypothesis:
            resolved_hyps.add(str(sidecar.hypothesis).strip())
        for h in sidecar.claim_discriminates or []:
            if str(h).strip():
                resolved_hyps.add(str(h).strip())
        for c in sidecar.claim_isolates or []:
            if str(c).strip():
                resolved_claims.add(str(c).strip())
                resolved_hyps.add(str(c).strip())

    if campaign_id:
        claim_rel = ""
        con = db
        owns_db = False
        if con is None and catalog_dir is not None and catalog_readable(catalog_dir):
            with contextlib.suppress(Exception):
                con = connect_read(catalog_dir, read_only=True)
                owns_db = True
        try:
            if con is not None:
                with contextlib.suppress(Exception):
                    row = con.execute(
                        "SELECT claim_path, hypothesis FROM campaigns WHERE id = ?", [campaign_id]
                    ).fetchone()
                    if row:
                        if row[0]:
                            claim_rel = str(row[0]).strip()
                            resolved_claims.add(claim_rel)
                        if row[1]:
                            resolved_hyps.add(str(row[1]).strip())
        finally:
            if owns_db and con is not None:
                with contextlib.suppress(Exception):
                    con.close()

        if claim_rel and workspace_root is not None:
            with contextlib.suppress(Exception):
                from bathos.claim import parse_claim, resolve_claim_path

                abs_claim = resolve_claim_path(claim_rel, workspace_root)
                if abs_claim.is_file():
                    cf = parse_claim(abs_claim)
                    resolved_claims.add(abs_claim.stem)
                    resolved_claims.add(abs_claim.name)
                    for h in cf.hypotheses:
                        if h.get("id"):
                            resolved_hyps.add(str(h["id"]).strip())
                        if h.get("label"):
                            resolved_hyps.add(str(h["label"]).strip())

    return resolved_claims, resolved_hyps


def scope_matches_target(
    scope: Mapping[str, Any],
    *,
    campaign_id: str = "",
    stem: str = "",
    paths: Iterable[str] = (),
    claims: Iterable[str] = (),
    hypotheses: Iterable[str] = (),
    run_ids: Iterable[str] = (),
) -> list[str]:
    """Return list of matching selector reasons if target overlaps *scope*, else []."""
    reasons: list[str] = []
    if campaign_id and _match_campaign_id(campaign_id, scope.get("campaigns") or []):
        reasons.append(f"campaign:{campaign_id[:8]}")

    norm_stem = (stem or "").strip()
    if norm_stem and norm_stem in set(scope.get("stems") or []):
        reasons.append(f"stem:{norm_stem}")

    scope_paths = set(scope.get("paths") or [])
    for p in paths:
        if _match_path(str(p), scope_paths):
            reasons.append(f"path:{p}")
            break

    scope_claims = set(scope.get("claims") or [])
    if scope_claims:
        for c in claims:
            cs = str(c).strip()
            if cs in scope_claims or _match_path(cs, scope_claims):
                reasons.append(f"claim:{cs}")
                break

    scope_hyps = {str(h).strip().lower() for h in (scope.get("hypotheses") or []) if str(h).strip()}
    if scope_hyps:
        for h in hypotheses:
            hs = str(h).strip().lower()
            if hs and hs in scope_hyps:
                reasons.append(f"hypothesis:{h}")
                break

    scope_rids = set(scope.get("run_ids") or [])
    for rid in run_ids:
        r = str(rid).strip()
        if r and (r in scope_rids or any(sr.startswith(r) or r.startswith(sr) for sr in scope_rids if len(sr) >= 8 and len(r) >= 8)):
            reasons.append(f"run_id:{r[:8]}")
            break

    return reasons


def _stopped_line_is_active_for_run(
    stopped_entry: Mapping[str, Any],
    *,
    campaign_id: str,
    stem: str,
    sidecar_sha256: str,
    hypothesis: str,
) -> bool:
    """S8 anti-re-run check: active unless hypothesis or sidecar_sha256 changed on the line."""
    r = stopped_entry["run"]
    scope = stopped_entry["blocked_scope"]
    matches_line = bool(
        (campaign_id and r.get("campaign_id") and _match_campaign_id(campaign_id, [r["campaign_id"]]))
        or (stem and r.get("stem") and stem == r["stem"])
        or (stem and stem in (scope.get("stems") or []))
    )

    if not matches_line:
        return False

    prior_sha = str(r.get("sidecar_sha256") or "").strip()
    prior_hyp = str(stopped_entry.get("hypothesis") or "").strip()

    # If the sidecar hash or hypothesis text changed, the stop line is revised.
    if sidecar_sha256 and prior_sha and sidecar_sha256 != prior_sha:
        return False
    return not (hypothesis and prior_hyp and hypothesis != prior_hyp)


def check_epistemic_blockers_for_run(
    *,
    workspace_root: Path | str | None,
    catalog_dir: Path | None,
    script_path: Path | None = None,
    sidecar: Sidecar | None = None,
    sidecar_path: Path | None = None,
    sidecar_sha256: str = "",
    no_sidecar: bool = False,
    campaign_id: str = "",
    derived_from: str = "",
    deciding_check_for: str = "",
    db: Any | None = None,
) -> None:
    """Pre-execution non-building gate for ``bth run`` and ``bth submit``.

    Raises ``EpistemicScopeBlockedError`` or ``EpistemicUndecidableBlockedError``.
    """
    root = _resolve_root(workspace_root)
    blockers = discover_active_epistemic_blockers(root, catalog_dir=catalog_dir, db=db)

    stem = ""
    candidate_paths: list[str] = []
    if sidecar_path is not None:
        name = sidecar_path.name
        stem = name[: -len(".bth.toml")] if name.endswith(".bth.toml") else sidecar_path.stem
        candidate_paths.append(str(sidecar_path))
        with contextlib.suppress(ValueError):
            candidate_paths.append(sidecar_path.resolve().relative_to(root).as_posix())
    if script_path is not None:
        if not stem:
            stem = script_path.stem
        candidate_paths.append(str(script_path))
        with contextlib.suppress(ValueError):
            candidate_paths.append(script_path.resolve().relative_to(root).as_posix())

    claims, hypotheses = _resolve_target_claim_and_hypotheses(
        campaign_id=campaign_id,
        sidecar=sidecar,
        workspace_root=root,
        catalog_dir=catalog_dir,
        db=db,
    )
    run_ids = [derived_from] if derived_from else []

    # 1. Open escalation packets (unbypassable even with --no-sidecar or --deciding-check-for)
    for pkt in blockers["open_escalation_packets"]:
        reasons = scope_matches_target(
            pkt["effective_blocked_scope"],
            campaign_id=campaign_id,
            stem=stem,
            paths=candidate_paths,
            claims=claims,
            hypotheses=hypotheses,
            run_ids=run_ids,
        )
        if reasons:
            raise EpistemicScopeBlockedError(
                f"Blocked by open escalation packet {pkt['id']!r} ({', '.join(reasons)}): "
                f"{pkt['effective_blocked_scope'].get('description') or pkt.get('decision_question')}. "
                f"Resolve via interactive CLI `bth escalate resolve {pkt['id']}` before building on this line.",
                packet_id=pkt["id"],
                blocked_scope=pkt["effective_blocked_scope"],
            )

    for esc in blockers["unlinked_escalated_runs"]:
        reasons = scope_matches_target(
            esc["effective_blocked_scope"],
            campaign_id=campaign_id,
            stem=stem,
            paths=candidate_paths,
            claims=claims,
            hypotheses=hypotheses,
            run_ids=run_ids,
        )
        if reasons:
            raise EpistemicScopeBlockedError(
                f"Blocked by unresolved escalated run {esc['run']['id'][:8]} ({', '.join(reasons)})",
                packet_id=esc.get("packet_id") or None,
                run_id=esc["run"]["id"],
                blocked_scope=esc["effective_blocked_scope"],
            )

    # 2. Unresolved undecidable_with_this_data runs
    dec_for = (deciding_check_for or "").strip()
    for undec in blockers["unresolved_undecidable_runs"]:
        ur = undec["run"]
        uid = ur["id"]
        uscope = undec["blocked_scope"]
        is_explicit_deciding = bool(
            dec_for and (dec_for == uid or (len(dec_for) >= 8 and uid.startswith(dec_for)))
        )
        if is_explicit_deciding:
            if no_sidecar and _is_run_enforced_or_confirmatory(ur, root):
                raise EpistemicUndecidableBlockedError(
                    f"Cannot run deciding check for confirmatory/enforced run {uid[:8]} with --no-sidecar; "
                    "declare a valid sidecar so the deciding check produces an evaluated outcome.",
                    run_id=uid,
                    blocked_scope=uscope,
                )
            continue

        reasons = scope_matches_target(
            uscope,
            campaign_id=campaign_id,
            stem=stem,
            paths=candidate_paths,
            claims=claims,
            hypotheses=hypotheses,
            run_ids=run_ids,
        )
        if reasons:
            ep = ur.get("metadata", {}).get("epistemic_outcome") or {}
            dec_check = ep.get("deciding_check", "") if isinstance(ep, Mapping) else ""
            raise EpistemicUndecidableBlockedError(
                f"Blocked by unresolved undecidable_with_this_data run {uid[:8]} ({', '.join(reasons)}). "
                f"Required deciding check: {dec_check!r}. Pass --deciding-check-for {uid[:8]} to run the deciding check.",
                run_id=uid,
                blocked_scope=uscope,
            )

    # 3. Active stopped_no_decision_change lines (S8)
    hyp_str = str(sidecar.hypothesis or "").strip() if sidecar else ""
    for stp in blockers["active_stopped_runs"]:
        if _stopped_line_is_active_for_run(
            stp,
            campaign_id=campaign_id,
            stem=stem,
            sidecar_sha256=sidecar_sha256,
            hypothesis=hyp_str,
        ):
            sr = stp["run"]
            raise EpistemicScopeBlockedError(
                f"Blocked by active stopped_no_decision_change run {sr['id'][:8]} on the same "
                "hypothesis/sidecar. Revise the sidecar hypothesis to test a new hypothesis/method "
                "or resolve via human/chair review before re-running.",
                run_id=sr["id"],
                blocked_scope=stp["blocked_scope"],
            )


def check_epistemic_blockers_for_claim(
    *,
    claim_path: Path | str | None = None,
    claim_obj: Any = None,
    campaign_id: str = "",
    member_run_ids: Iterable[str] = (),
    workspace_root: Path | str | None = None,
    catalog_dir: Path | None = None,
    db: Any | None = None,
) -> None:
    """Block ``bth claim register`` / ``validate`` when linked runs or claims are epigenetically blocked."""
    root = _resolve_root(workspace_root)
    blockers = discover_active_epistemic_blockers(root, catalog_dir=catalog_dir, db=db)

    claim_refs: set[str] = set()
    hyp_refs: set[str] = set()
    path_refs: list[str] = []
    if claim_path is not None:
        cp = Path(claim_path)
        claim_refs.update({str(cp), cp.name, cp.stem})
        path_refs.append(str(cp))
        with contextlib.suppress(ValueError):
            rel = cp.resolve().relative_to(root).as_posix()
            claim_refs.add(rel)
            path_refs.append(rel)
    if claim_obj is not None:
        for h in getattr(claim_obj, "hypotheses", []) or []:
            if isinstance(h, Mapping):
                if h.get("id"):
                    hyp_refs.add(str(h["id"]).strip())
                if h.get("label"):
                    hyp_refs.add(str(h["label"]).strip())

    _, extra_hyps = _resolve_target_claim_and_hypotheses(
        campaign_id=campaign_id,
        claim_paths=claim_refs,
        hypotheses=hyp_refs,
        workspace_root=root,
        catalog_dir=catalog_dir,
        db=db,
    )
    hyp_refs |= extra_hyps
    rids = [str(m) for m in member_run_ids if str(m).strip()]

    for pkt in blockers["open_escalation_packets"]:
        reasons = scope_matches_target(
            pkt["effective_blocked_scope"],
            campaign_id=campaign_id,
            paths=path_refs,
            claims=claim_refs,
            hypotheses=hyp_refs,
            run_ids=rids,
        )
        if reasons:
            raise EpistemicScopeBlockedError(
                f"Claim operation blocked by open escalation packet {pkt['id']!r} ({', '.join(reasons)})",
                packet_id=pkt["id"],
                blocked_scope=pkt["effective_blocked_scope"],
            )

    for esc in blockers["unlinked_escalated_runs"]:
        reasons = scope_matches_target(
            esc["effective_blocked_scope"],
            campaign_id=campaign_id,
            paths=path_refs,
            claims=claim_refs,
            hypotheses=hyp_refs,
            run_ids=rids,
        )
        if reasons:
            raise EpistemicScopeBlockedError(
                f"Claim operation blocked by unresolved escalated run {esc['run']['id'][:8]} ({', '.join(reasons)})",
                run_id=esc["run"]["id"],
                blocked_scope=esc["effective_blocked_scope"],
            )

    for undec in blockers["unresolved_undecidable_runs"]:
        reasons = scope_matches_target(
            undec["blocked_scope"],
            campaign_id=campaign_id,
            paths=path_refs,
            claims=claim_refs,
            hypotheses=hyp_refs,
            run_ids=rids,
        )
        if reasons:
            raise EpistemicUndecidableBlockedError(
                f"Claim operation blocked by unresolved undecidable_with_this_data run {undec['run']['id'][:8]} ({', '.join(reasons)})",
                run_id=undec["run"]["id"],
                blocked_scope=undec["blocked_scope"],
            )

    for stp in blockers["active_stopped_runs"]:
        reasons = scope_matches_target(
            stp["blocked_scope"],
            campaign_id=campaign_id,
            paths=path_refs,
            claims=claim_refs,
            hypotheses=hyp_refs,
            run_ids=rids,
        )
        if reasons and (
            campaign_id
            and stp["run"].get("campaign_id")
            and _match_campaign_id(campaign_id, [stp["run"]["campaign_id"]])
            or set(rids) & set(stp["blocked_scope"].get("run_ids") or [])
        ):
            raise EpistemicScopeBlockedError(
                f"Claim registration blocked by active stopped_no_decision_change run {stp['run']['id'][:8]}",
                run_id=stp["run"]["id"],
                blocked_scope=stp["blocked_scope"],
            )


def check_epistemic_blockers_for_campaign(
    *,
    campaign_id: str,
    campaign_mode: str,
    outcome_label: str,
    member_run_ids: Iterable[str] = (),
    claim_path_rel: str | None = None,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | None = None,
    db: Any | None = None,
) -> list[str]:
    """Enforce epistemic non-building gates at ``bth campaign conclude``.

    Returns advisory warning strings (e.g. exploration mode on undecidable runs) and
    raises ``EpistemicScopeBlockedError`` / ``EpistemicUndecidableBlockedError`` on blocks.
    """
    root = _resolve_root(workspace_root)
    blockers = discover_active_epistemic_blockers(root, catalog_dir=catalog_dir, db=db)
    claims, hyps = _resolve_target_claim_and_hypotheses(
        campaign_id=campaign_id,
        claim_paths=[claim_path_rel] if claim_path_rel else (),
        workspace_root=root,
        catalog_dir=catalog_dir,
        db=db,
    )
    rids = [str(m) for m in member_run_ids if str(m).strip()]
    warnings: list[str] = []

    # 1. Open escalation packets block any non-'escalated' conclusion (even force_verdict=True)
    if outcome_label != "escalated":
        for pkt in blockers["open_escalation_packets"]:
            reasons = scope_matches_target(
                pkt["effective_blocked_scope"],
                campaign_id=campaign_id,
                claims=claims,
                hypotheses=hyps,
                run_ids=rids,
            )
            if reasons:
                raise EpistemicScopeBlockedError(
                    f"Cannot conclude campaign {campaign_id[:8]} as {outcome_label!r} while escalation packet "
                    f"{pkt['id']!r} is open ({', '.join(reasons)}). Resolve via interactive `bth escalate resolve` "
                    "or conclude as 'escalated'.",
                    packet_id=pkt["id"],
                    blocked_scope=pkt["effective_blocked_scope"],
                )
        for esc in blockers["unlinked_escalated_runs"]:
            reasons = scope_matches_target(
                esc["effective_blocked_scope"],
                campaign_id=campaign_id,
                claims=claims,
                hypotheses=hyps,
                run_ids=rids,
            )
            if reasons:
                raise EpistemicScopeBlockedError(
                    f"Cannot conclude campaign {campaign_id[:8]} as {outcome_label!r} while escalated run "
                    f"{esc['run']['id'][:8]} is unresolved ({', '.join(reasons)}).",
                    run_id=esc["run"]["id"],
                    blocked_scope=esc["effective_blocked_scope"],
                )

    # 2. Unresolved undecidable_with_this_data runs block non-epistemic conclusions
    if outcome_label not in EPISTEMIC_OUTCOME_LABELS and outcome_label != "confounded":
        for undec in blockers["unresolved_undecidable_runs"]:
            reasons = scope_matches_target(
                undec["blocked_scope"],
                campaign_id=campaign_id,
                claims=claims,
                hypotheses=hyps,
                run_ids=rids,
            )
            if reasons:
                msg = (
                    f"Campaign {campaign_id[:8]} has unresolved undecidable_with_this_data run "
                    f"{undec['run']['id'][:8]} ({', '.join(reasons)}). Execute --deciding-check-for "
                    f"{undec['run']['id'][:8]} or conclude with an epistemic disposition."
                )
                if campaign_mode == "exploration":
                    warnings.append(msg)
                else:
                    raise EpistemicUndecidableBlockedError(
                        msg, run_id=undec["run"]["id"], blocked_scope=undec["blocked_scope"]
                    )

    # 3. Active stopped_no_decision_change blocks substantive pass/fail conclusions
    if outcome_label not in ("stopped_no_decision_change", "confounded", "escalated"):
        for stp in blockers["active_stopped_runs"]:
            sr = stp["run"]
            if (
                sr.get("campaign_id") and _match_campaign_id(campaign_id, [sr["campaign_id"]])
            ) or (set(rids) & {sr["id"]}):
                raise EpistemicScopeBlockedError(
                    f"Cannot conclude campaign {campaign_id[:8]} as {outcome_label!r} while "
                    f"stopped_no_decision_change run {sr['id'][:8]} is active; conclude as "
                    "'stopped_no_decision_change' or revise hypothesis and run new evidence.",
                    run_id=sr["id"],
                    blocked_scope=stp["blocked_scope"],
                )

    return warnings


def record_run_epistemic_outcome(
    run_id: str,
    *,
    outcome_label: str,
    deciding_check: str = "",
    deciding_check_cost: Any = None,
    rivals: list[str] | None = None,
    blocked_scope: Mapping[str, Any] | None = None,
    escalation_packet_id: str = "",
    stop_basis: Mapping[str, Any] | None = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Explicit post-run disposition (`bth outcome record <run_id>`).

    Refuses non-zero-exit, non-completed, error/invalid_measurement/invariant_fail, or hidden runs.
    """
    from bathos.catalog import read_runs, write_run
    from bathos.query import get_run
    from bathos.runlog.emit import current_mode, emit_event, unit_of_work
    from bathos.validity import resolve_validity

    root = _resolve_root(workspace_root)
    cat_dir = catalog_dir if catalog_dir is not None else default_catalog_dir()

    payload: dict[str, Any] = {}
    if outcome_label == "undecidable_with_this_data":
        payload["deciding_check"] = deciding_check
        payload["deciding_check_cost"] = deciding_check_cost
        if rivals:
            payload["rivals"] = list(rivals)
        if blocked_scope is not None:
            payload["blocked_scope"] = dict(blocked_scope)
    elif outcome_label == "escalated":
        payload["escalation_packet_id"] = escalation_packet_id
    elif outcome_label == "stopped_no_decision_change":
        payload["stop_basis"] = dict(stop_basis or {})

    validated = validate_epistemic_outcome_payload(
        outcome_label, payload, workspace_root=root
    )

    with unit_of_work(cat_dir):
        target = get_run(run_id, cat_dir, allow_cool_fallback=True, include_superseded=True)
        if target is None:
            raise EpistemicOutcomeInvalidError(
                f"Run {run_id!r} not found in catalog", run_id=run_id, outcome_label=outcome_label
            )

        if target.exit_code != 0 or target.status != "completed":
            raise EpistemicOutcomeInvalidError(
                f"Cannot record epistemic outcome on run {target.id[:8]}: "
                f"status={target.status!r}, exit_code={target.exit_code}",
                run_id=target.id,
                outcome_label=outcome_label,
            )

        if target.outcome in ("error", "invalid_measurement", "invariant_fail"):
            raise EpistemicOutcomeInvalidError(
                f"Cannot override {target.outcome!r} run {target.id[:8]} with epistemic outcome {outcome_label!r}",
                run_id=target.id,
                outcome_label=outcome_label,
            )

        v = None
        with contextlib.suppress(Exception):
            v_map = resolve_validity([target.id], cat_dir, workspace_root=root)
            v = v_map.get(target.id)
        if v is not None and v.is_hidden:
            raise EpistemicOutcomeInvalidError(
                f"Cannot record epistemic outcome on hidden run {target.id[:8]} ({v.state}: {v.reason or ''})",
                run_id=target.id,
                outcome_label=outcome_label,
            )

        if current_mode():
            emit_event(
                kind="run.epistemic_recorded",
                entity=[target.id],
                data={
                    "outcome": outcome_label,
                    "epistemic_outcome": validated,
                },
                cwd=root,
            )
        else:
            meta = _parse_metadata_dict(target.metadata)
            meta["epistemic_outcome"] = validated
            updated = None
            for cr in read_runs(cat_dir):
                if cr.id == target.id:
                    cr.outcome = outcome_label
                    cr.metadata = json.dumps(meta)
                    write_run(cr, cat_dir)
                    updated = cr
                    break
            if updated is None:
                target.outcome = outcome_label
                target.metadata = json.dumps(meta)
                write_run(target, cat_dir)

            with contextlib.suppress(Exception):
                from bathos.campaigns import connect_catalog_db

                con = connect_catalog_db(cat_dir, read_only=False)
                if con is not None:
                    try:
                        con.execute(
                            "UPDATE runs SET outcome = ?, metadata = ? WHERE id = ?",
                            [outcome_label, json.dumps(meta), target.id],
                        )
                    finally:
                        con.close()

    return {
        "ok": True,
        "run_id": target.id,
        "outcome": outcome_label,
        "epistemic_outcome": validated,
    }
