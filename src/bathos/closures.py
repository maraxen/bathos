"""Closure Register (.bth/closures.toml) parser, validator, flock writer, and API (#3350)."""

from __future__ import annotations

import contextlib
import fcntl
import importlib
import os
import re
import tomllib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tomlkit

from bathos.config import default_catalog_dir
from bathos.errors import (
    AvenueAlreadyExistsError,
    AvenueNotFoundError,
    AvenueReopenReasonRequiredError,
    AvenueValidationError,
)
from bathos.index import catalog_readable
from bathos.telemetry import event
from bathos.validity import resolve_validity
from bathos.workspace import resolve_workspace

CLOSURES_SCHEMA_VERSION = "1.0"
CLOSURES_HEADER = "# Schema: bathos-closures-v1.0"

AVENUE_STATUSES: tuple[str, ...] = (
    "CLOSED-MECHANISM",
    "CLOSED-SCOPED",
    "VOID",
    "COMPARATOR-ONLY",
    "POSITIVE",
    "UNTESTED",
    "PARKED",
)
CLOSED_OR_VOID_STATUSES: frozenset[str] = frozenset(
    {"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}
)

EVIDENCE_STRENGTHS: tuple[str, ...] = (
    "none",
    "spike",
    "exploratory",
    "calibrating",
    "confirmatory",
    "mechanistic-proof",
)
CLOSED_MECHANISM_STRENGTHS: frozenset[str] = frozenset(
    {"exploratory", "calibrating", "confirmatory", "mechanistic-proof"}
)

AVENUE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")

_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"schema_version", "avenues"})
_AVENUE_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "title",
        "status",
        "scope",
        "limiting_mechanism",
        "evidence_strength",
        "reopen_condition",
        "run_ids",
        "finding_ids",
        "verdict_ids",
        "supersedes",
        "reopen_reason",
        "created_at",
        "updated_at",
        "declared_by",
        "history",
    }
)
_SCOPE_KEYS: frozenset[str] = frozenset({"n", "model", "regime", "notes"})
_HISTORY_KEYS: frozenset[str] = frozenset(
    {"ts", "actor", "from_status", "to_status", "reason", "prior_limiting_mechanism"}
)


@dataclass
class AvenueScope:
    """Structured scope bounds for an avenue record."""

    n: int | str | None = None
    model: str = ""
    regime: str = ""
    notes: str = ""

    def has_core_bounds(self) -> bool:
        if self.n is not None and str(self.n).strip() != "":
            return True
        return bool(self.model.strip() or self.regime.strip())

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.n is not None:
            out["n"] = self.n
        if self.model:
            out["model"] = self.model
        if self.regime:
            out["regime"] = self.regime
        if self.notes:
            out["notes"] = self.notes
        return out


@dataclass
class AvenueTransition:
    """Immutable transition entry inside [[avenues.history]]."""

    ts: str
    actor: str
    from_status: str
    to_status: str
    reason: str
    prior_limiting_mechanism: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "actor": self.actor,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "reason": self.reason,
            "prior_limiting_mechanism": self.prior_limiting_mechanism,
        }


@dataclass
class AvenueRecord:
    """A single research avenue in .bth/closures.toml."""

    id: str
    title: str
    status: str
    scope: AvenueScope = field(default_factory=AvenueScope)
    limiting_mechanism: str = ""
    evidence_strength: str = "none"
    reopen_condition: str = ""
    run_ids: list[str] = field(default_factory=list)
    finding_ids: list[str] = field(default_factory=list)
    verdict_ids: list[str] = field(default_factory=list)
    supersedes: str = ""
    reopen_reason: str = ""
    created_at: str = ""
    updated_at: str = ""
    declared_by: str = ""
    history: list[AvenueTransition] = field(default_factory=list)
    # Dynamic read-time overlay (never written to disk)
    effective_validity: str = "valid"
    validity_warnings: list[str] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)
    weak_closure: bool = False
    weak_closure_reasons: list[str] = field(default_factory=list)
    failure_classes: list[str] = field(default_factory=list)
    supersession_banners: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "scope": self.scope.to_dict(),
            "limiting_mechanism": self.limiting_mechanism,
            "evidence_strength": self.evidence_strength,
            "reopen_condition": self.reopen_condition,
            "run_ids": list(self.run_ids),
            "finding_ids": list(self.finding_ids),
            "verdict_ids": list(self.verdict_ids),
            "supersedes": self.supersedes,
            "reopen_reason": self.reopen_reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "declared_by": self.declared_by,
            "history": [h.to_dict() for h in self.history],
            "effective_validity": self.effective_validity,
            "validity_warnings": list(self.validity_warnings),
            "advisories": list(self.advisories),
            "weak_closure": self.weak_closure,
            "weak_closure_reasons": list(self.weak_closure_reasons),
            "failure_classes": list(self.failure_classes),
            "supersession_banners": list(self.supersession_banners),
        }


@dataclass
class ClosureValidityReport:
    """Result of validate_closures()."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    count: int = 0
    avenues: list[AvenueRecord] = field(default_factory=list)
    unlinked_findings: list[str] = field(default_factory=list)
    recheck_avenues: list[str] = field(default_factory=list)
    weak_closure_avenues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "count": self.count,
            "weak_closure_count": len(self.weak_closure_avenues),
            "weak_closure_avenues": list(self.weak_closure_avenues),
        }
        if not self.ok:
            out["error"] = "; ".join(self.errors) if self.errors else "Closure register validation failed"
        return out


def _resolve_catalog_dir(catalog_dir: Path | str | None = None) -> Path:
    if catalog_dir is not None and str(catalog_dir).strip():
        return Path(catalog_dir)
    env_cd = os.environ.get("BTH_CATALOG_DIR")
    if env_cd:
        return Path(env_cd)
    return default_catalog_dir()


def _resolve_root(workspace_root: Path | str | None = None) -> Path:
    if workspace_root is not None:
        return Path(workspace_root).resolve()
    return resolve_workspace().fs_root


def get_closures_path(workspace_root: Path | str | None = None) -> Path:
    return _resolve_root(workspace_root) / ".bth" / "closures.toml"


def _has_readable_catalog(catalog_dir: Path) -> bool:
    return catalog_readable(catalog_dir) or (catalog_dir / "runs").is_dir()


@contextlib.contextmanager
def _closures_write_lock(workspace_root: Path) -> Iterator[None]:
    """Serialize .bth/closures.toml read-modify-write sequences across processes."""
    bth_dir = workspace_root / ".bth"
    bth_dir.mkdir(parents=True, exist_ok=True)
    lock_path = bth_dir / ".closures.lock"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _normalize_title(title: str) -> str:
    return " ".join(title.strip().lower().split())


def _normalize_str_list(raw: Any, field_name: str, avenue_id: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AvenueValidationError(
            f"Avenue '{avenue_id}': '{field_name}' must be a list of strings.",
            avenue_id=avenue_id,
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise AvenueValidationError(
                f"Avenue '{avenue_id}': '{field_name}' entries must be non-empty strings.",
                avenue_id=avenue_id,
            )
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def parse_scope_input(
    scope: AvenueScope | dict[str, Any] | None = None,
    *,
    scope_n: int | str | bool | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    avenue_id: str = "",
) -> AvenueScope:
    """Normalize and validate scope fields from a dict, AvenueScope, or flat CLI flags."""
    if isinstance(scope, AvenueScope):
        base: dict[str, Any] = scope.to_dict()
    elif isinstance(scope, dict):
        unknown = set(scope) - _SCOPE_KEYS
        if unknown:
            raise AvenueValidationError(
                f"Avenue '{avenue_id}': unknown scope key(s): {sorted(unknown)}",
                avenue_id=avenue_id,
            )
        base = dict(scope)
    elif scope is None:
        base = {}
    else:
        raise AvenueValidationError(
            f"Avenue '{avenue_id}': 'scope' must be a table/dict.",
            avenue_id=avenue_id,
        )

    if scope_n is not None and scope_n != "":
        base["n"] = scope_n
    if scope_model:
        base["model"] = scope_model
    if scope_regime:
        base["regime"] = scope_regime
    if scope_notes:
        base["notes"] = scope_notes

    n_val: int | str | None = None
    if "n" in base and base["n"] is not None:
        raw_n = base["n"]
        if isinstance(raw_n, bool):
            raise AvenueValidationError(
                f"Avenue '{avenue_id}': scope.n cannot be a boolean.",
                avenue_id=avenue_id,
            )
        if isinstance(raw_n, int):
            if raw_n < 0:
                raise AvenueValidationError(
                    f"Avenue '{avenue_id}': scope.n must be non-negative, got {raw_n}.",
                    avenue_id=avenue_id,
                )
            n_val = raw_n
        elif isinstance(raw_n, str):
            stripped = raw_n.strip()
            if not stripped:
                raise AvenueValidationError(
                    f"Avenue '{avenue_id}': scope.n string cannot be blank.",
                    avenue_id=avenue_id,
                )
            if stripped.lower() in ("true", "false"):
                raise AvenueValidationError(
                    f"Avenue '{avenue_id}': scope.n cannot be a boolean string ({stripped!r}).",
                    avenue_id=avenue_id,
                )
            try:
                parsed_int = int(stripped)
            except ValueError:
                n_val = stripped
            else:
                if parsed_int < 0:
                    raise AvenueValidationError(
                        f"Avenue '{avenue_id}': scope.n must be non-negative, got {parsed_int}.",
                        avenue_id=avenue_id,
                    )
                n_val = parsed_int
        else:
            raise AvenueValidationError(
                f"Avenue '{avenue_id}': scope.n must be a non-negative int or non-empty string.",
                avenue_id=avenue_id,
            )

    def _str_field(key: str) -> str:
        val = base.get(key, "")
        if val is None:
            return ""
        if not isinstance(val, str):
            raise AvenueValidationError(
                f"Avenue '{avenue_id}': scope.{key} must be a string.",
                avenue_id=avenue_id,
            )
        return val.strip()

    return AvenueScope(
        n=n_val,
        model=_str_field("model"),
        regime=_str_field("regime"),
        notes=_str_field("notes"),
    )


def validate_avenue_record(rec: AvenueRecord) -> list[str]:
    """Validate structural and cross-field invariants for one AvenueRecord.

    Returns a list of error strings (empty if valid). Advisories (e.g. POSITIVE + spike)
    are appended to `rec.advisories` rather than treated as errors.
    """
    errors: list[str] = []

    if not rec.id or not AVENUE_ID_RE.fullmatch(rec.id):
        errors.append(
            f"Invalid avenue id {rec.id!r}: must match {AVENUE_ID_RE.pattern}"
        )
    if not isinstance(rec.title, str) or not rec.title.strip():
        errors.append(f"Avenue '{rec.id}': title must be a non-empty string")
    if rec.status not in AVENUE_STATUSES:
        errors.append(
            f"Avenue '{rec.id}': invalid status {rec.status!r}; allowed: {AVENUE_STATUSES}"
        )
    if rec.evidence_strength not in EVIDENCE_STRENGTHS:
        errors.append(
            f"Avenue '{rec.id}': invalid evidence_strength {rec.evidence_strength!r}; "
            f"allowed: {EVIDENCE_STRENGTHS}"
        )

    if (
        rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "POSITIVE")
        and rec.evidence_strength == "none"
    ):
        errors.append(
            f"Avenue '{rec.id}' ({rec.status}): evidence_strength cannot be 'none'"
        )

    if rec.status == "CLOSED-MECHANISM" and rec.evidence_strength not in CLOSED_MECHANISM_STRENGTHS:
        errors.append(
            f"Avenue '{rec.id}' (CLOSED-MECHANISM): evidence_strength {rec.evidence_strength!r} "
            f"must be one of {sorted(CLOSED_MECHANISM_STRENGTHS)}"
        )

    if (
        rec.status in ("CLOSED-SCOPED", "COMPARATOR-ONLY", "POSITIVE")
        and not rec.scope.has_core_bounds()
    ):
        errors.append(
            f"Avenue '{rec.id}' ({rec.status}): requires non-empty scope (n, model, or regime)"
        )

    if (
        rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID")
        and not rec.limiting_mechanism.strip()
    ):
        errors.append(
            f"Avenue '{rec.id}' ({rec.status}): limiting_mechanism is required"
        )

    if (
        rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "PARKED")
        and not rec.reopen_condition.strip()
    ):
        errors.append(
            f"Avenue '{rec.id}' ({rec.status}): reopen_condition is required"
        )

    if (
        rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED", "POSITIVE")
        and not (rec.run_ids or rec.finding_ids or rec.verdict_ids)
    ):
        errors.append(
            f"Avenue '{rec.id}' ({rec.status}): requires at least one linked run_ids, "
            "finding_ids, or verdict_ids"
        )

    if rec.status == "POSITIVE" and rec.evidence_strength == "spike":
        msg = (
            f"Avenue '{rec.id}' is POSITIVE with 'spike' evidence_strength; "
            "treat as preliminary and elevate to exploratory/confirmatory"
        )
        if msg not in rec.advisories:
            rec.advisories.append(msg)

    return errors


def _validate_supersedes_graph(records: list[AvenueRecord]) -> list[str]:
    """Validate that every non-empty `supersedes` exists and introduces no cycles."""
    by_id = {r.id: r for r in records}
    errors: list[str] = []
    for rec in records:
        if not rec.supersedes:
            continue
        if rec.supersedes == rec.id:
            errors.append(f"Avenue '{rec.id}': supersedes cannot reference itself")
            continue
        if rec.supersedes not in by_id:
            errors.append(
                f"Avenue '{rec.id}': supersedes target {rec.supersedes!r} does not exist"
            )
            continue
        # Cycle walk
        seen = {rec.id}
        curr: str | None = rec.supersedes
        while curr:
            if curr in seen:
                errors.append(
                    f"Avenue '{rec.id}': cyclic supersedes chain involving {curr!r}"
                )
                break
            seen.add(curr)
            parent = by_id.get(curr)
            curr = parent.supersedes if parent and parent.supersedes else None
    return errors


def _parse_closures_text(text: str, source: str = ".bth/closures.toml") -> list[AvenueRecord]:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise AvenueValidationError(f"Malformed TOML in {source}: {exc}") from exc

    if not isinstance(raw, dict):
        raise AvenueValidationError(f"{source}: root must be a TOML table")

    unknown_top = set(raw) - _TOP_LEVEL_KEYS
    if unknown_top:
        raise AvenueValidationError(f"{source}: unknown top-level key(s): {sorted(unknown_top)}")

    version = raw.get("schema_version", CLOSURES_SCHEMA_VERSION)
    if version != CLOSURES_SCHEMA_VERSION:
        raise AvenueValidationError(
            f"{source}: unsupported schema_version {version!r} (expected {CLOSURES_SCHEMA_VERSION!r})"
        )

    raw_avenues = raw.get("avenues", [])
    if not isinstance(raw_avenues, list):
        raise AvenueValidationError(f"{source}: 'avenues' must be an array of tables")

    records: list[AvenueRecord] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_avenues):
        if not isinstance(entry, dict):
            raise AvenueValidationError(f"{source}: avenues[{idx}] must be a table")
        unknown_keys = set(entry) - _AVENUE_KEYS
        if unknown_keys:
            raise AvenueValidationError(
                f"{source}: avenues[{idx}] has unknown key(s): {sorted(unknown_keys)}"
            )
        aid = entry.get("id", "")
        if not isinstance(aid, str) or not aid.strip():
            raise AvenueValidationError(f"{source}: avenues[{idx}] missing required 'id'")
        aid = aid.strip()
        if aid in seen_ids:
            raise AvenueValidationError(f"{source}: duplicate avenue id {aid!r}")
        seen_ids.add(aid)

        def _req_str(key: str, default: str = "") -> str:
            val = entry.get(key, default)
            if val is None:
                return default
            if not isinstance(val, str):
                raise AvenueValidationError(
                    f"Avenue '{aid}': field '{key}' must be a string", avenue_id=aid
                )
            return val

        scope = parse_scope_input(entry.get("scope"), avenue_id=aid)

        history_raw = entry.get("history", [])
        if not isinstance(history_raw, list):
            raise AvenueValidationError(
                f"Avenue '{aid}': 'history' must be an array of tables", avenue_id=aid
            )
        history: list[AvenueTransition] = []
        for h_idx, h_item in enumerate(history_raw):
            if not isinstance(h_item, dict):
                raise AvenueValidationError(
                    f"Avenue '{aid}': history[{h_idx}] must be a table", avenue_id=aid
                )
            unknown_h = set(h_item) - _HISTORY_KEYS
            if unknown_h:
                raise AvenueValidationError(
                    f"Avenue '{aid}': history[{h_idx}] unknown key(s): {sorted(unknown_h)}",
                    avenue_id=aid,
                )
            history.append(
                AvenueTransition(
                    ts=str(h_item.get("ts", "")),
                    actor=str(h_item.get("actor", "")),
                    from_status=str(h_item.get("from_status", "")),
                    to_status=str(h_item.get("to_status", "")),
                    reason=str(h_item.get("reason", "")),
                    prior_limiting_mechanism=str(h_item.get("prior_limiting_mechanism", "")),
                )
            )

        rec = AvenueRecord(
            id=aid,
            title=_req_str("title"),
            status=_req_str("status"),
            scope=scope,
            limiting_mechanism=_req_str("limiting_mechanism"),
            evidence_strength=_req_str("evidence_strength", "none"),
            reopen_condition=_req_str("reopen_condition"),
            run_ids=_normalize_str_list(entry.get("run_ids"), "run_ids", aid),
            finding_ids=_normalize_str_list(entry.get("finding_ids"), "finding_ids", aid),
            verdict_ids=_normalize_str_list(entry.get("verdict_ids"), "verdict_ids", aid),
            supersedes=_req_str("supersedes"),
            reopen_reason=_req_str("reopen_reason"),
            created_at=_req_str("created_at"),
            updated_at=_req_str("updated_at"),
            declared_by=_req_str("declared_by"),
            history=history,
        )
        rec_errors = validate_avenue_record(rec)
        if rec_errors:
            raise AvenueValidationError("; ".join(rec_errors), avenue_id=aid, errors=rec_errors)
        records.append(rec)

    graph_errors = _validate_supersedes_graph(records)
    if graph_errors:
        raise AvenueValidationError("; ".join(graph_errors), errors=graph_errors)

    return records


def parse_closures_file(path: Path) -> list[AvenueRecord]:
    """Parse and validate a .bth/closures.toml file."""
    if not path.exists():
        return []
    return _parse_closures_text(path.read_text(encoding="utf-8"), source=str(path))


def _serialize_closures_toml(records: list[AvenueRecord]) -> str:
    doc = tomlkit.document()
    doc.add(tomlkit.comment(CLOSURES_HEADER.lstrip("# ").strip()))
    doc.add("schema_version", CLOSURES_SCHEMA_VERSION)

    aot = tomlkit.aot()
    for rec in sorted(records, key=lambda r: r.id):
        tbl = tomlkit.table()
        tbl.add("id", rec.id)
        tbl.add("title", rec.title)
        tbl.add("status", rec.status)
        tbl.add("evidence_strength", rec.evidence_strength)
        if rec.limiting_mechanism:
            tbl.add("limiting_mechanism", rec.limiting_mechanism)
        if rec.reopen_condition:
            tbl.add("reopen_condition", rec.reopen_condition)
        tbl.add("run_ids", list(rec.run_ids))
        tbl.add("finding_ids", list(rec.finding_ids))
        tbl.add("verdict_ids", list(rec.verdict_ids))
        if rec.supersedes:
            tbl.add("supersedes", rec.supersedes)
        if rec.reopen_reason:
            tbl.add("reopen_reason", rec.reopen_reason)
        tbl.add("created_at", rec.created_at)
        tbl.add("updated_at", rec.updated_at)
        tbl.add("declared_by", rec.declared_by)

        scope_dict = rec.scope.to_dict()
        if scope_dict:
            stbl = tomlkit.table()
            for k in ("n", "model", "regime", "notes"):
                if k in scope_dict:
                    stbl.add(k, scope_dict[k])
            tbl.add("scope", stbl)

        if rec.history:
            hist_aot = tomlkit.aot()
            for h in rec.history:
                ht = tomlkit.table()
                ht.add("ts", h.ts)
                ht.add("actor", h.actor)
                ht.add("from_status", h.from_status)
                ht.add("to_status", h.to_status)
                ht.add("reason", h.reason)
                if h.prior_limiting_mechanism:
                    ht.add("prior_limiting_mechanism", h.prior_limiting_mechanism)
                hist_aot.append(ht)
            tbl.add("history", hist_aot)

        aot.append(tbl)

    doc.add("avenues", aot)
    return tomlkit.dumps(doc)


def _write_closures_atomic(path: Path, records: list[AvenueRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = _serialize_closures_toml(records)
    tmp_path = path.parent / f".closures.toml.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_path.write_text(rendered, encoding="utf-8")
    os.replace(tmp_path, path)


def _scope_loosened(old_scope: AvenueScope, new_scope: AvenueScope) -> bool:
    """Return True if updating old_scope -> new_scope removes or broadens scope bounds."""
    if old_scope.n is not None:
        if new_scope.n is None:
            return True
        if isinstance(old_scope.n, int) and isinstance(new_scope.n, int):
            if new_scope.n > old_scope.n:
                return True
        elif str(new_scope.n).strip() != str(old_scope.n).strip():
            return True

    for attr in ("model", "regime"):
        old_val = getattr(old_scope, attr).strip()
        new_val = getattr(new_scope, attr).strip()
        if old_val and new_val != old_val:
            return True

    return False


def _resolve_run_links(
    run_ids: list[str],
    catalog_dir: Path,
    *,
    strict: bool,
) -> tuple[list[str], list[str]]:
    """Resolve run IDs unambiguously via lookup_run.

    Returns (resolved_full_ids, error_messages).
    """
    from bathos.query import AmbiguousRunId, lookup_run

    resolved: list[str] = []
    errors: list[str] = []
    ingest_state: dict[str, Any] = {}

    for rid in run_ids:
        if len(rid) < 8:
            msg = f"Run reference '{rid}' is shorter than 8 characters and cannot be resolved unambiguously"
            if strict:
                errors.append(msg)
            continue
        try:
            run_obj = lookup_run(rid, catalog_dir, ingest_state=ingest_state)
        except AmbiguousRunId as exc:
            errors.append(f"Ambiguous run_id prefix '{rid}': {exc}")
            continue
        except Exception as exc:
            if strict:
                errors.append(f"Failed to resolve run_id '{rid}': {exc}")
            continue

        if run_obj is None:
            if strict:
                errors.append(f"Run reference '{rid}' not found in catalog")
            continue
        resolved.append(run_obj.id)

    return resolved, errors


def _verdict_target_exists(vid: str, ws_root: Path, catalog_dir: Path) -> bool:
    """Check whether a verdict_id matches a file, campaign, postmortem, or claim."""
    candidate = ws_root / vid
    if candidate.exists():
        return True

    # Postmortem files under .bth/postmortems/
    pm_dir = ws_root / ".bth" / "postmortems"
    if pm_dir.is_dir():
        for p in pm_dir.glob("*.bth.postmortem.toml"):
            if p.name == vid or p.stem.split(".")[0] == vid:
                return True

    # Claim files under .bth/claims/
    claims_dir = ws_root / ".bth" / "claims"
    if claims_dir.is_dir():
        for p in claims_dir.glob("*.toml"):
            if p.name == vid or p.stem.split(".")[0] == vid:
                return True

    # Verdict files under .bth/verdicts/ and .praxia/verdicts/
    with contextlib.suppress(Exception):
        from bathos.verdicts import _id_or_path_matches, discover_verdicts

        for v in discover_verdicts(
            ws_root, include_findings=False, include_docs=False, attach_banners=False
        ):
            for candidate_ref in (
                v.id,
                v.rel_path,
                v.file_path.name if v.file_path else "",
                v.file_path.stem if v.file_path else "",
            ):
                if candidate_ref and _id_or_path_matches(vid, candidate_ref):
                    return True

    # Decision docs under .bth/docs or .praxia/docs/decisions
    for doc_dir in (ws_root / ".bth" / "docs", ws_root / ".praxia" / "docs" / "decisions"):
        if doc_dir.is_dir():
            for p in doc_dir.rglob("*.md"):
                if p.name == vid or p.stem == vid:
                    return True

    # Campaigns in catalog
    if _has_readable_catalog(catalog_dir):
        with contextlib.suppress(Exception):
            from bathos.campaigns import list_campaigns
            from bathos.index import connect_read

            con = connect_read(catalog_dir, missing="empty", wire_validity=False)
            try:
                for c in list_campaigns(con, catalog_dir=catalog_dir):
                    if c.id == vid or c.name == vid or (len(vid) >= 8 and c.id.startswith(vid)):
                        return True
            finally:
                con.close()

    return False


def _validate_record_links(
    rec: AvenueRecord,
    ws_root: Path,
    catalog_dir: Path,
    *,
    require_run_and_finding_links: bool,
    check_verdicts: bool,
) -> list[str]:
    errors: list[str] = []

    if rec.run_ids and require_run_and_finding_links:
        _, run_errs = _resolve_run_links(rec.run_ids, catalog_dir, strict=True)
        for err in run_errs:
            errors.append(f"Avenue '{rec.id}': {err}")

    if rec.finding_ids and require_run_and_finding_links:
        from bathos.errors import FindingNotFoundError
        from bathos.findings import get_finding

        for fid in rec.finding_ids:
            try:
                get_finding(fid, catalog_dir=catalog_dir, workspace_root=ws_root)
            except FindingNotFoundError:
                errors.append(f"Avenue '{rec.id}': dangling finding_id '{fid}'")

    if rec.verdict_ids and check_verdicts:
        for vid in rec.verdict_ids:
            if not _verdict_target_exists(vid, ws_root, catalog_dir):
                errors.append(f"Avenue '{rec.id}': dangling verdict_id '{vid}'")

    return errors


def _apply_read_time_validity(
    records: list[AvenueRecord],
    ws_root: Path,
    catalog_dir: Path,
) -> None:
    """Populate dynamic effective_validity / validity_warnings / advisories without disk mutation."""
    if not records:
        return

    # Resolve run links across all avenues
    resolved_by_avenue: dict[str, list[str]] = {}
    all_full_run_ids: set[str] = set()
    cat_ok = _has_readable_catalog(catalog_dir)

    for rec in records:
        rec.effective_validity = "valid"
        rec.validity_warnings = []
        rec.weak_closure = False
        rec.weak_closure_reasons = []
        rec.failure_classes = []
        rec.supersession_banners = []
        if rec.status == "POSITIVE" and rec.evidence_strength == "spike":
            msg = (
                f"Avenue '{rec.id}' is POSITIVE with 'spike' evidence_strength; "
                "treat as preliminary and elevate to exploratory/confirmatory"
            )
            if msg not in rec.advisories:
                rec.advisories.append(msg)

        if rec.run_ids and cat_ok:
            resolved, link_errs = _resolve_run_links(rec.run_ids, catalog_dir, strict=False)
            resolved_by_avenue[rec.id] = resolved
            all_full_run_ids.update(resolved)
            for err in link_errs:
                rec.validity_warnings.append(err)

    validity_map = (
        resolve_validity(sorted(all_full_run_ids), catalog_dir=catalog_dir, workspace_root=ws_root)
        if all_full_run_ids
        else {}
    )

    # Optional Track B bathos.premises integration (lazy import, zero hard dependency)
    premises_fn = None
    with contextlib.suppress(ImportError):
        premises_mod = importlib.import_module("bathos.premises")
        premises_fn = getattr(premises_mod, "effective_premises", None)

    for rec in records:
        resolved_runs = resolved_by_avenue.get(rec.id, [])
        if resolved_runs:
            run_vals = [validity_map[r] for r in resolved_runs if r in validity_map]
            if (
                run_vals
                and all(v.is_hidden for v in run_vals)
                and (rec.status in CLOSED_OR_VOID_STATUSES or rec.status == "POSITIVE")
            ):
                rec.effective_validity = "needs_recheck"
                states = sorted({v.state for v in run_vals})
                rec.validity_warnings.append(
                    f"All supporting run(s) are hidden ({', '.join(states)})"
                )
            if premises_fn is not None:
                for rid in resolved_runs:
                    with contextlib.suppress(Exception):
                        eff = premises_fn(rid, catalog_dir=catalog_dir, workspace_root=ws_root)
                        for p in eff or []:
                            p_status = getattr(p, "effective_status", None) or (
                                p.get("effective_status") if isinstance(p, dict) else ""
                            )
                            p_sens = getattr(p, "sensitivity_check", None) or (
                                p.get("sensitivity_check") if isinstance(p, dict) else None
                            )
                            p_conflict = getattr(p, "conflict", False) or (
                                p.get("conflict", False) if isinstance(p, dict) else False
                            )
                            if p_conflict or p_sens == "not run" or p_status in (
                                "conditional_owner_ruling",
                                "agent_default",
                                "unverified",
                            ):
                                rec.advisories.append(
                                    f"Linked run {rid[:8]} carries active premise ({p_status or p_sens})"
                                )
        elif rec.run_ids and cat_ok and rec.validity_warnings and rec.status != "UNTESTED":
            rec.effective_validity = "unverified"

        if rec.finding_ids:
            from bathos.errors import FindingNotFoundError
            from bathos.findings import get_finding

            for fid in rec.finding_ids:
                try:
                    f = get_finding(fid, catalog_dir=catalog_dir, workspace_root=ws_root)
                except FindingNotFoundError:
                    rec.validity_warnings.append(f"Linked finding '{fid}' not found")
                    continue
                f_status = f.active_status or f.status
                if (
                    f_status in ("needs-recheck", "superseded", "refuted")
                    and (rec.status in CLOSED_OR_VOID_STATUSES or rec.status == "POSITIVE")
                ):
                    rec.effective_validity = "needs_recheck"
                    rec.validity_warnings.append(
                        f"Linked finding '{fid}' has status '{f_status}'"
                    )

    _apply_taxonomy_and_banners(records, resolved_by_avenue, ws_root)


def _apply_taxonomy_and_banners(
    records: list[AvenueRecord],
    resolved_by_avenue: dict[str, list[str]],
    ws_root: Path,
) -> None:
    """Populate `weak_closure`, `weak_closure_reasons`, `failure_classes`, and `supersession_banners`."""
    from bathos.postmortem import parse_postmortem
    from bathos.verdicts import (
        _id_or_path_matches,
        discover_verdicts,
        resolve_supersession_banners,
    )
    from bathos.walk import iter_project_files

    verdicts = discover_verdicts(
        ws_root, include_findings=True, include_docs=True, attach_banners=True
    )
    postmortems: list[tuple[str, Any]] = []
    if ws_root.exists():
        for pm_file in iter_project_files(
            ws_root, ".bth.postmortem.toml", event_name="closures.boundary_pruned"
        ):
            with contextlib.suppress(Exception):
                rel_pm = pm_file.resolve().relative_to(ws_root.resolve()).as_posix()
                postmortems.append((rel_pm, parse_postmortem(pm_file)))

    def _ref_matches(query: str, target: str) -> bool:
        return bool(query and target and _id_or_path_matches(query, target))

    for rec in records:
        run_refs = list(dict.fromkeys([*rec.run_ids, *resolved_by_avenue.get(rec.id, [])]))
        failure_classes: list[str] = []
        weak_reasons: list[str] = []
        matched_verdicts = []
        banners: list[dict[str, Any]] = []
        seen_banner_keys: set[tuple[str, str, tuple[str, ...]]] = set()

        def _add_banners(items: list[dict[str, Any]]) -> None:
            for b in items:
                key = (
                    str(b.get("parent_id", "")),
                    str(b.get("addendum_id", "")),
                    tuple(b.get("supersedes_claim", []) or ()),
                )
                if key not in seen_banner_keys:
                    seen_banner_keys.add(key)
                    banners.append(b)

        def _record_fc(fc: str, source_ref: str) -> None:
            cleaned = fc.strip()
            if not cleaned:
                return
            if cleaned not in failure_classes:
                failure_classes.append(cleaned)
            if cleaned == "undetermined":
                reason = f"undetermined (from {source_ref})"
                if reason not in weak_reasons:
                    weak_reasons.append(reason)

        # 1. Linked verdicts (via verdict_ids, finding_ids, or run_ids)
        for v in verdicts:
            v_refs = [
                v.id,
                v.rel_path,
                v.file_path.name if v.file_path else "",
                v.file_path.stem if v.file_path else "",
            ]
            hit = False
            if any(_ref_matches(vid, vr) for vid in rec.verdict_ids for vr in v_refs if vr):
                hit = True
            if not hit and any(
                _ref_matches(fid, vr) for fid in rec.finding_ids for vr in v_refs if vr
            ):
                hit = True
            if not hit and any(
                _ref_matches(rr, vr_id) for rr in run_refs for vr_id in v.run_ids
            ):
                hit = True
            if hit:
                matched_verdicts.append(v)
                _record_fc(v.failure_class, v.rel_path or v.id)
                _add_banners(v.supersession_banners)

        # 2. Linked postmortems (via BOTH run_ids AND verdict_ids)
        for rel_pm, pm in postmortems:
            pm_hit = False
            if pm.run_id and any(_ref_matches(rr, pm.run_id) for rr in run_refs):
                pm_hit = True
            if not pm_hit and pm.amendments:
                for am in pm.amendments:
                    if am.amends_run_id and any(
                        _ref_matches(rr, am.amends_run_id) for rr in run_refs
                    ):
                        pm_hit = True
                        break
            if not pm_hit and rec.verdict_ids:
                pm_refs = [rel_pm, Path(rel_pm).name, Path(rel_pm).stem.split(".")[0]]
                if pm.campaign_id:
                    pm_refs.append(pm.campaign_id)
                if pm.run_id:
                    pm_refs.append(pm.run_id)
                if any(_ref_matches(vid, pr) for vid in rec.verdict_ids for pr in pm_refs if pr):
                    pm_hit = True
            if pm_hit:
                _record_fc(pm.failure_class, rel_pm)

        # 3. Closure strength check across matched verdicts
        if rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY") and matched_verdicts:
            strengths = [v.closure_strength for v in matched_verdicts if v.closure_strength]
            if strengths and "mechanism" not in strengths:
                for st in strengths:
                    if st in ("testbed", "instrument-caveated"):
                        r = f"closure_strength={st}"
                        if r not in weak_reasons:
                            weak_reasons.append(r)

        # 4. Direct/transitive supersession banners for avenue's verdict_ids/finding_ids/run_ids
        for vid in rec.verdict_ids:
            _add_banners(resolve_supersession_banners(ws_root, parent_id=vid, parent_path=vid))
        for fid in rec.finding_ids:
            _add_banners(resolve_supersession_banners(ws_root, finding_id=fid))
        if run_refs:
            _add_banners(resolve_supersession_banners(ws_root, run_ids=run_refs))

        rec.failure_classes = failure_classes
        rec.weak_closure_reasons = weak_reasons
        rec.weak_closure = bool(weak_reasons)
        rec.supersession_banners = banners

        if banners and (rec.status in CLOSED_OR_VOID_STATUSES or rec.status == "POSITIVE"):
            rec.effective_validity = "needs_recheck"
            for b in banners:
                warn_msg = f"Superseded claim in linked evidence: {b.get('banner_text', '')}"
                if warn_msg not in rec.validity_warnings:
                    rec.validity_warnings.append(warn_msg)


def record_avenue(
    *,
    id: str,
    title: str,
    status: str,
    scope: AvenueScope | dict[str, Any] | None = None,
    scope_n: int | str | bool | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str = "",
    evidence_strength: str = "none",
    reopen_condition: str = "",
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    supersedes: str = "",
    reopen_reason: str = "",
    declared_by: str | None = None,
    check_links: bool = False,
    ack_unresolved: str = "",
    strict_direction: bool | None = None,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> AvenueRecord:
    """Create and persist a new avenue in .bth/closures.toml under flock."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)

    aid = id.strip()
    parsed_scope = parse_scope_input(
        scope,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_notes=scope_notes,
        avenue_id=aid,
    )
    now_iso = datetime.now(UTC).isoformat()
    actor = (declared_by or "").strip() or os.environ.get("USER", "unknown")

    rec = AvenueRecord(
        id=aid,
        title=title.strip(),
        status=status.strip(),
        scope=parsed_scope,
        limiting_mechanism=limiting_mechanism.strip(),
        evidence_strength=evidence_strength.strip() or "none",
        reopen_condition=reopen_condition.strip(),
        run_ids=_normalize_str_list(run_ids, "run_ids", aid),
        finding_ids=_normalize_str_list(finding_ids, "finding_ids", aid),
        verdict_ids=_normalize_str_list(verdict_ids, "verdict_ids", aid),
        supersedes=supersedes.strip(),
        reopen_reason=reopen_reason.strip(),
        created_at=now_iso,
        updated_at=now_iso,
        declared_by=actor,
        history=[],
    )

    rec_errors = validate_avenue_record(rec)
    if rec_errors:
        raise AvenueValidationError("; ".join(rec_errors), avenue_id=aid, errors=rec_errors)

    with _closures_write_lock(ws_root):
        existing = parse_closures_file(closures_path)
        by_id = {r.id: r for r in existing}
        if aid in by_id:
            raise AvenueAlreadyExistsError(
                f"Avenue '{aid}' already exists in {closures_path}", avenue_id=aid
            )

        # Validate supersedes existence + reopen guard against closed/void target or title
        guard_target: AvenueRecord | None = None
        if rec.supersedes:
            if rec.supersedes not in by_id:
                raise AvenueValidationError(
                    f"Avenue '{aid}': supersedes target {rec.supersedes!r} does not exist",
                    avenue_id=aid,
                )
            target = by_id[rec.supersedes]
            if target.status in CLOSED_OR_VOID_STATUSES:
                guard_target = target

        if guard_target is None:
            norm_title = _normalize_title(rec.title)
            for prev in existing:
                if prev.status in CLOSED_OR_VOID_STATUSES and _normalize_title(prev.title) == norm_title:
                    guard_target = prev
                    break

        if guard_target is not None:
            if not rec.reopen_reason:
                raise AvenueReopenReasonRequiredError(
                    f"Avenue '{guard_target.id}' is {guard_target.status} "
                    f"(limiting_mechanism={guard_target.limiting_mechanism!r}, "
                    f"reopen_condition={guard_target.reopen_condition!r}). "
                    "Provide a non-empty reopen_reason.",
                    avenue_id=guard_target.id,
                    status=guard_target.status,
                    limiting_mechanism=guard_target.limiting_mechanism,
                    reopen_condition=guard_target.reopen_condition,
                )
            rec.history.append(
                AvenueTransition(
                    ts=now_iso,
                    actor=actor,
                    from_status=guard_target.status,
                    to_status=rec.status,
                    reason=rec.reopen_reason,
                    prior_limiting_mechanism=guard_target.limiting_mechanism,
                )
            )

        updated = [*existing, rec]
        graph_errs = _validate_supersedes_graph(updated)
        if graph_errs:
            raise AvenueValidationError("; ".join(graph_errs), avenue_id=aid, errors=graph_errs)

        # Link checks
        enforce_links = check_links or (
            rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED") and _has_readable_catalog(cd)
        )
        if enforce_links:
            link_errs = _validate_record_links(
                rec,
                ws_root,
                cd,
                require_run_and_finding_links=True,
                check_verdicts=check_links,
            )
            if link_errs:
                raise AvenueValidationError("; ".join(link_errs), avenue_id=aid, errors=link_errs)

        if rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED") and (
            (ws_root / "scripts").is_dir()
            or (catalog_dir is not None and _has_readable_catalog(cd))
        ):
            from bathos.direction import check_avenue_closure_readiness

            check_avenue_closure_readiness(
                ws_root,
                cd if _has_readable_catalog(cd) else None,
                aid,
                rec.status,
                ack_unresolved=ack_unresolved,
                strict=strict_direction,
            )

        _write_closures_atomic(closures_path, updated)

    _apply_read_time_validity([rec], ws_root, cd)
    with contextlib.suppress(Exception):
        event(
            "avenue.recorded",
            avenue_id=rec.id,
            status=rec.status,
            evidence_strength=rec.evidence_strength,
        )
    return rec


def update_avenue(
    avenue_id: str,
    *,
    title: str | None = None,
    status: str | None = None,
    scope: AvenueScope | dict[str, Any] | None = None,
    scope_n: int | str | bool | None = None,
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str | None = None,
    evidence_strength: str | None = None,
    reopen_condition: str | None = None,
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    add_run_ids: list[str] | None = None,
    add_finding_ids: list[str] | None = None,
    add_verdict_ids: list[str] | None = None,
    supersedes: str | None = None,
    reopen_reason: str = "",
    declared_by: str | None = None,
    check_links: bool = False,
    ack_unresolved: str = "",
    strict_direction: bool | None = None,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> AvenueRecord:
    """Update an existing avenue in .bth/closures.toml under flock with reopen guards."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)
    aid = avenue_id.strip()
    now_iso = datetime.now(UTC).isoformat()
    actor = (declared_by or "").strip() or os.environ.get("USER", "unknown")

    reopened = False
    old_status_for_event = ""

    with _closures_write_lock(ws_root):
        records = parse_closures_file(closures_path)
        idx = next((i for i, r in enumerate(records) if r.id == aid), None)
        if idx is None:
            raise AvenueNotFoundError(f"Avenue '{aid}' not found in {closures_path}", avenue_id=aid)

        old = records[idx]
        old_status_for_event = old.status

        # Compute candidate scope
        has_scope_flags = (
            scope is not None
            or (scope_n is not None and scope_n != "")
            or bool(scope_model)
            or bool(scope_regime)
            or bool(scope_notes)
        )
        if scope is not None:
            new_scope = parse_scope_input(
                scope,
                scope_n=scope_n,
                scope_model=scope_model,
                scope_regime=scope_regime,
                scope_notes=scope_notes,
                avenue_id=aid,
            )
        elif has_scope_flags:
            merged_scope = old.scope.to_dict()
            new_scope = parse_scope_input(
                merged_scope,
                scope_n=scope_n,
                scope_model=scope_model,
                scope_regime=scope_regime,
                scope_notes=scope_notes,
                avenue_id=aid,
            )
        else:
            new_scope = AvenueScope(
                n=old.scope.n,
                model=old.scope.model,
                regime=old.scope.regime,
                notes=old.scope.notes,
            )

        new_title = title.strip() if title is not None and title != "" else old.title
        new_status = status.strip() if status is not None and status != "" else old.status
        new_lm = (
            limiting_mechanism.strip()
            if limiting_mechanism is not None
            else old.limiting_mechanism
        )
        new_strength = (
            evidence_strength.strip()
            if evidence_strength is not None and evidence_strength != ""
            else old.evidence_strength
        )
        new_rc = (
            reopen_condition.strip()
            if reopen_condition is not None
            else old.reopen_condition
        )
        new_supersedes = supersedes.strip() if supersedes is not None else old.supersedes

        def _merge_links(base: list[str], replace: list[str] | None, add: list[str] | None, name: str) -> list[str]:
            items = _normalize_str_list(replace, name, aid) if replace is not None else list(base)
            if add:
                for x in _normalize_str_list(add, name, aid):
                    if x not in items:
                        items.append(x)
            return items

        new_run_ids = _merge_links(old.run_ids, run_ids, add_run_ids, "run_ids")
        new_finding_ids = _merge_links(old.finding_ids, finding_ids, add_finding_ids, "finding_ids")
        new_verdict_ids = _merge_links(old.verdict_ids, verdict_ids, add_verdict_ids, "verdict_ids")

        reason_clean = reopen_reason.strip()
        needs_guard = old.status in CLOSED_OR_VOID_STATUSES and (
            new_status != old.status
            or new_lm != old.limiting_mechanism
            or new_rc != old.reopen_condition
            or _scope_loosened(old.scope, new_scope)
        )

        if needs_guard and not reason_clean:
            raise AvenueReopenReasonRequiredError(
                f"Avenue '{aid}' is {old.status} (limiting_mechanism={old.limiting_mechanism!r}, "
                f"reopen_condition={old.reopen_condition!r}). Changing status, limiting_mechanism, "
                "reopen_condition, or loosening scope requires a non-empty reopen_reason.",
                avenue_id=aid,
                status=old.status,
                limiting_mechanism=old.limiting_mechanism,
                reopen_condition=old.reopen_condition,
            )

        new_history = list(old.history)
        if needs_guard:
            reopened = True
            new_history.append(
                AvenueTransition(
                    ts=now_iso,
                    actor=actor,
                    from_status=old.status,
                    to_status=new_status,
                    reason=reason_clean,
                    prior_limiting_mechanism=old.limiting_mechanism,
                )
            )

        updated_rec = AvenueRecord(
            id=aid,
            title=new_title,
            status=new_status,
            scope=new_scope,
            limiting_mechanism=new_lm,
            evidence_strength=new_strength,
            reopen_condition=new_rc,
            run_ids=new_run_ids,
            finding_ids=new_finding_ids,
            verdict_ids=new_verdict_ids,
            supersedes=new_supersedes,
            reopen_reason=reason_clean or old.reopen_reason,
            created_at=old.created_at or now_iso,
            updated_at=now_iso,
            declared_by=actor,
            history=new_history,
        )

        rec_errors = validate_avenue_record(updated_rec)
        if rec_errors:
            raise AvenueValidationError("; ".join(rec_errors), avenue_id=aid, errors=rec_errors)

        new_records = list(records)
        new_records[idx] = updated_rec
        graph_errs = _validate_supersedes_graph(new_records)
        if graph_errs:
            raise AvenueValidationError("; ".join(graph_errs), avenue_id=aid, errors=graph_errs)

        enforce_links = check_links or (
            updated_rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED")
            and _has_readable_catalog(cd)
        )
        if enforce_links:
            link_errs = _validate_record_links(
                updated_rec,
                ws_root,
                cd,
                require_run_and_finding_links=True,
                check_verdicts=check_links,
            )
            if link_errs:
                raise AvenueValidationError("; ".join(link_errs), avenue_id=aid, errors=link_errs)

        if (
            status is not None
            and updated_rec.status in ("CLOSED-MECHANISM", "CLOSED-SCOPED")
            and (
                (ws_root / "scripts").is_dir()
                or (catalog_dir is not None and _has_readable_catalog(cd))
            )
        ):
            from bathos.direction import check_avenue_closure_readiness

            check_avenue_closure_readiness(
                ws_root,
                cd if _has_readable_catalog(cd) else None,
                aid,
                updated_rec.status,
                ack_unresolved=ack_unresolved,
                strict=strict_direction,
            )

        _write_closures_atomic(closures_path, new_records)

    _apply_read_time_validity([updated_rec], ws_root, cd)
    with contextlib.suppress(Exception):
        event(
            "avenue.updated",
            avenue_id=updated_rec.id,
            status=updated_rec.status,
            reopened=reopened,
        )
        if reopened:
            event(
                "avenue.reopened",
                avenue_id=updated_rec.id,
                from_status=old_status_for_event,
                to_status=updated_rec.status,
                reason=reason_clean,
            )
    return updated_rec


def reopen_avenue(
    avenue_id: str,
    *,
    reason: str = "",
    status: str = "UNTESTED",
    scope_note: str = "",
    new_run_ids: list[str] | None = None,
    declared_by: str | None = None,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> AvenueRecord:
    """Explicit reopen verb for closed/void avenues; fails closed if reason is blank."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)
    aid = avenue_id.strip()

    reason_clean = reason.strip()
    if not reason_clean:
        # Look up avenue if present so error names stored limiting_mechanism and reopen_condition
        lm = ""
        rc = ""
        st = ""
        with contextlib.suppress(Exception):
            existing = parse_closures_file(closures_path)
            found = next((r for r in existing if r.id == aid), None)
            if found is not None:
                lm = found.limiting_mechanism
                rc = found.reopen_condition
                st = found.status
        raise AvenueReopenReasonRequiredError(
            f"Reopening avenue '{aid}' requires a non-empty reason"
            + (
                f" (stored limiting_mechanism={lm!r}, reopen_condition={rc!r})"
                if lm or rc
                else ""
            ),
            avenue_id=aid,
            status=st or None,
            limiting_mechanism=lm or None,
            reopen_condition=rc or None,
        )

    target_status = status.strip() or "UNTESTED"
    if target_status not in AVENUE_STATUSES:
        raise AvenueValidationError(
            f"Avenue '{aid}': invalid target status {target_status!r}; allowed: {AVENUE_STATUSES}",
            avenue_id=aid,
        )

    return update_avenue(
        aid,
        status=target_status,
        scope_notes=scope_note,
        add_run_ids=new_run_ids,
        reopen_reason=reason_clean,
        declared_by=declared_by,
        workspace_root=ws_root,
        catalog_dir=cd,
    )


def get_avenue(
    avenue_id: str,
    *,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> AvenueRecord:
    """Return a single AvenueRecord with read-time effective_validity (no disk mutation)."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)
    aid = avenue_id.strip()

    records = parse_closures_file(closures_path)
    rec = next((r for r in records if r.id == aid), None)
    if rec is None:
        raise AvenueNotFoundError(f"Avenue '{aid}' not found in {closures_path}", avenue_id=aid)

    _apply_read_time_validity([rec], ws_root, cd)
    return rec


def list_avenues(
    *,
    status: str = "",
    strength: str = "",
    needs_recheck_only: bool = False,
    weak_only: bool = False,
    include_untested: bool = True,
    check_validity: bool = True,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> list[AvenueRecord]:
    """List avenues with optional filters and read-time validity resolution."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)

    records = parse_closures_file(closures_path)
    if check_validity and records:
        _apply_read_time_validity(records, ws_root, cd)

    filtered: list[AvenueRecord] = []
    for rec in records:
        if not include_untested and rec.status == "UNTESTED":
            continue
        if status and rec.status != status:
            continue
        if strength and rec.evidence_strength != strength:
            continue
        if needs_recheck_only and rec.effective_validity != "needs_recheck":
            continue
        if weak_only and not rec.weak_closure:
            continue
        filtered.append(rec)

    return filtered


def validate_closures(
    workspace_root: Path | str | None = None,
    *,
    check_links: bool = False,
    catalog_dir: Path | str | None = None,
) -> ClosureValidityReport:
    """Validate .bth/closures.toml schema, supersedes acyclicity, and optional link resolution."""
    ws_root = _resolve_root(workspace_root)
    cd = _resolve_catalog_dir(catalog_dir)
    closures_path = get_closures_path(ws_root)

    if not closures_path.exists():
        return ClosureValidityReport(ok=True, errors=[], warnings=[], count=0)

    try:
        records = parse_closures_file(closures_path)
    except AvenueValidationError as exc:
        errs = list(exc.errors) if exc.errors else [str(exc)]
        return ClosureValidityReport(ok=False, errors=errs, warnings=[], count=0)
    except OSError as exc:
        return ClosureValidityReport(ok=False, errors=[str(exc)], warnings=[], count=0)

    errors: list[str] = []
    warnings: list[str] = []
    unlinked_findings: list[str] = []
    recheck_avenues: list[str] = []

    if check_links:
        for rec in records:
            link_errs = _validate_record_links(
                rec,
                ws_root,
                cd,
                require_run_and_finding_links=True,
                check_verdicts=True,
            )
            errors.extend(link_errs)

    _apply_read_time_validity(records, ws_root, cd)
    weak_closure_avenues: list[str] = []
    for rec in records:
        for adv in rec.advisories:
            warnings.append(adv)
        for vw in rec.validity_warnings:
            warnings.append(f"Avenue '{rec.id}': {vw}")
            if "not found" in vw and "finding" in vw:
                unlinked_findings.append(rec.id)
        if rec.effective_validity == "needs_recheck":
            recheck_avenues.append(rec.id)
        if rec.weak_closure:
            weak_closure_avenues.append(rec.id)
        if rec.status == "CLOSED-MECHANISM" and "undetermined" in rec.failure_classes:
            warnings.append(
                f"closure_weak_undetermined: Avenue '{rec.id}' is CLOSED-MECHANISM but linked to "
                f"undetermined failure_class ({', '.join(rec.weak_closure_reasons)})"
            )

    return ClosureValidityReport(
        ok=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        count=len(records),
        avenues=records,
        unlinked_findings=sorted(set(unlinked_findings)),
        recheck_avenues=sorted(set(recheck_avenues)),
        weak_closure_avenues=sorted(set(weak_closure_avenues)),
    )
