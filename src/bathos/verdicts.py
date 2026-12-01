"""Structured verdict scope, closure strength, addendum supersession banners, and failure taxonomy (#3352, #3354)."""

from __future__ import annotations

import contextlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.claim import is_negative_outcome
from bathos.errors import (
    BathosErrorCode,
    VerdictAddendumInvalidError,
    VerdictControlRequiredError,
    VerdictFailureClassInvalidError,
    VerdictInvalidError,
    VerdictNegativeUnbackedError,
    VerdictNotFoundError,
)
from bathos.walk import iter_project_files
from bathos.workspace import resolve_workspace

VERDICT_SCHEMA_VERSION = "1.0"

CLOSURE_STRENGTHS: tuple[str, ...] = (
    "mechanism",
    "testbed",
    "instrument-caveated",
)

SYNTHETIC_OR_REAL_VALUES: tuple[str, ...] = ("synthetic", "real", "both")

VERDICT_KINDS: tuple[str, ...] = (
    "",
    "positive",
    "negative",
    "neutral",
    "inconclusive",
)

FAILURE_CLASSES: tuple[str, ...] = (
    "objective_limited",
    "support_or_constraint_limited",
    "gradient_absent",
    "landscape_limited",
    "instrument_or_fitter",
    "undetermined",
)

STRUCTURED_TAXONOMY_KEYS: frozenset[str] = frozenset(
    {
        "scope",
        "mechanism",
        "closure_strength",
        "reopen_condition",
        "variables_never_varied",
        "failure_class",
        "establishing_control",
    }
)

_CORE_SCOPE_KEYS: frozenset[str] = frozenset(
    {"n", "L", "model", "regime", "synthetic_or_real"}
)

_PLACEHOLDER_EXACT_RE = re.compile(r"^(?:todo|tbd|n/?a|none)\.?$", re.IGNORECASE)
_PLACEHOLDER_PREFIX_RE = re.compile(r"^(?:todo|tbd|required)\s*[:\-—]", re.IGNORECASE)
_TEMPLATE_VAR_RE = re.compile(r"\$\{[^}]*\}")
_NONE_WITH_REASON_RE = re.compile(r"^none\s*[—–-]\s*(.+)$", re.IGNORECASE)


def is_placeholder_value(val: Any) -> bool:
    """Return True if *val* is empty or a known placeholder token (e.g. TODO, TBD, N/A, ${...}, bare none)."""
    if not isinstance(val, str):
        return True
    s = val.strip()
    if not s:
        return True
    if _TEMPLATE_VAR_RE.search(s):
        return True
    none_reason = _NONE_WITH_REASON_RE.match(s)
    if none_reason:
        reason = none_reason.group(1).strip()
        return not reason or bool(_PLACEHOLDER_EXACT_RE.match(reason)) or bool(
            _TEMPLATE_VAR_RE.search(reason)
        )
    if _PLACEHOLDER_EXACT_RE.match(s):
        return True
    return bool(_PLACEHOLDER_PREFIX_RE.match(s))


def _resolve_root(workspace_root: Path | str | None = None) -> Path:
    if workspace_root is not None and str(workspace_root).strip():
        return Path(workspace_root).expanduser().resolve()
    return resolve_workspace().fs_root


def _rel_path_str(path: Path | None, root: Path | None) -> str:
    if path is None:
        return ""
    if root is not None:
        with contextlib.suppress(ValueError):
            return path.resolve().relative_to(root.resolve()).as_posix()
    return path.as_posix()


def _normalize_str_list(
    raw: Any,
    field_name: str,
    *,
    allow_single_str: bool = False,
) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        if not allow_single_str:
            raise VerdictInvalidError(f"Field '{field_name}' must be a list of strings, got str")
        s = raw.strip()
        return [s] if s else []
    if not isinstance(raw, list):
        raise VerdictInvalidError(f"Field '{field_name}' must be a list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise VerdictInvalidError(
                f"Field '{field_name}' entries must be non-empty strings, got {item!r}"
            )
        cleaned = item.strip()
        if cleaned not in out:
            out.append(cleaned)
    return out


def _validate_scope_dim(raw: Any, key: str) -> int | str | list[int | str] | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise VerdictInvalidError(f"scope.{key} cannot be a boolean ({raw!r})")
    if isinstance(raw, int):
        if raw < 0:
            raise VerdictInvalidError(f"scope.{key} must be non-negative, got {raw}")
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise VerdictInvalidError(f"scope.{key} cannot be blank")
        if s.lower() in ("true", "false"):
            raise VerdictInvalidError(f"scope.{key} cannot be a boolean string ({s!r})")
        return s
    if isinstance(raw, list):
        if not raw:
            raise VerdictInvalidError(f"scope.{key} list cannot be empty")
        cleaned: list[int | str] = []
        for elem in raw:
            if isinstance(elem, bool) or not isinstance(elem, (int, str)):
                raise VerdictInvalidError(
                    f"scope.{key} list entries must be int or str (never bool), got {elem!r}"
                )
            if isinstance(elem, int):
                if elem < 0:
                    raise VerdictInvalidError(
                        f"scope.{key} list entries must be non-negative, got {elem}"
                    )
                cleaned.append(elem)
            else:
                es = elem.strip()
                if not es or es.lower() in ("true", "false"):
                    raise VerdictInvalidError(f"scope.{key} list contains invalid string {elem!r}")
                cleaned.append(es)
        return cleaned
    raise VerdictInvalidError(
        f"scope.{key} must be int, str, or list of int/str (never bool/float/table), got {type(raw).__name__}"
    )


def _is_valid_extra_value(val: Any) -> bool:
    if isinstance(val, (str, int, float, bool)):
        return True
    if isinstance(val, list):
        return all(isinstance(x, (str, int, float, bool)) for x in val)
    return False


@dataclass
class VerdictScope:
    """Structured scope bounds for a verdict record."""

    n: int | str | list[int | str] | None = None
    L: int | str | list[int | str] | None = None
    model: str = ""
    regime: str = ""
    synthetic_or_real: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def has_populated_axes(self) -> bool:
        if self.n is not None or self.L is not None:
            return True
        if self.model.strip() or self.regime.strip() or self.synthetic_or_real.strip():
            return True
        for val in self.extra.values():
            if isinstance(val, str):
                if val.strip():
                    return True
            elif isinstance(val, list):
                if val:
                    return True
            elif val is not None:
                return True
        return False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.n is not None:
            out["n"] = self.n
        if self.L is not None:
            out["L"] = self.L
        if self.model:
            out["model"] = self.model
        if self.regime:
            out["regime"] = self.regime
        if self.synthetic_or_real:
            out["synthetic_or_real"] = self.synthetic_or_real
        for k, v in self.extra.items():
            out[k] = v
        return out


def parse_verdict_scope(raw_scope: Any) -> VerdictScope:
    """Parse and validate a verdict `[scope]` mapping."""
    if raw_scope is None:
        return VerdictScope()
    if not isinstance(raw_scope, dict):
        raise VerdictInvalidError(
            f"Verdict 'scope' must be a table/dict, got {type(raw_scope).__name__}"
        )

    n_val = _validate_scope_dim(raw_scope.get("n"), "n")
    l_val = _validate_scope_dim(raw_scope.get("L"), "L")

    def _str_axis(key: str) -> str:
        val = raw_scope.get(key)
        if val is None:
            return ""
        if isinstance(val, bool) or not isinstance(val, str):
            raise VerdictInvalidError(
                f"scope.{key} must be a string, got {type(val).__name__}"
            )
        return val.strip()

    model_val = _str_axis("model")
    regime_val = _str_axis("regime")
    sor_val = _str_axis("synthetic_or_real")
    if sor_val and sor_val not in SYNTHETIC_OR_REAL_VALUES:
        raise VerdictInvalidError(
            f"scope.synthetic_or_real must be one of {SYNTHETIC_OR_REAL_VALUES}, got {sor_val!r}"
        )

    extra: dict[str, Any] = {}
    for k, v in raw_scope.items():
        if k in _CORE_SCOPE_KEYS:
            continue
        if not _is_valid_extra_value(v):
            raise VerdictInvalidError(
                f"scope.{k} has unsupported value type {type(v).__name__}"
            )
        extra[k] = v.strip() if isinstance(v, str) else v

    return VerdictScope(
        n=n_val,
        L=l_val,
        model=model_val,
        regime=regime_val,
        synthetic_or_real=sor_val,
        extra=extra,
    )


@dataclass
class VerdictRecord:
    """Normalized structured verdict parsed from TOML or markdown frontmatter."""

    id: str
    title: str = ""
    schema_version: str = ""
    outcome: str = ""
    outcome_declared: bool = False
    verdict_kind: str = ""
    locked: bool = False
    scope: VerdictScope = field(default_factory=VerdictScope)
    scope_present: bool = False
    mechanism: str = ""
    closure_strength: str = ""
    reopen_condition: str = ""
    variables_never_varied: list[str] = field(default_factory=list)
    variables_never_varied_present: bool = False
    failure_class: str = ""
    establishing_control: str = ""
    run_ids: list[str] = field(default_factory=list)
    campaign_ids: list[str] = field(default_factory=list)
    avenue_ids: list[str] = field(default_factory=list)
    finding_ids: list[str] = field(default_factory=list)
    postmortem_paths: list[str] = field(default_factory=list)
    backlog_ids: list[Any] = field(default_factory=list)
    sprint_id: str = ""
    status: str = ""
    hypothesis_status: str = ""
    hedged: bool = False
    caveat: str = ""
    acknowledged_addenda: list[str] = field(default_factory=list)
    source_kind: str = "bth_verdict"
    file_path: Path | None = None
    rel_path: str = ""
    has_taxonomy_keys: bool = False
    parse_errors: list[tuple[str, str]] = field(default_factory=list)
    supersession_banners: list[dict[str, Any]] = field(default_factory=list)
    superseded_claims: list[str] = field(default_factory=list)
    is_superseded: bool = False

    def is_structured_enforced(self) -> bool:
        """True if fail-closed structured rules apply (not an exempted legacy fixture)."""
        if self.source_kind == "bth_verdict":
            return True
        if self.locked:
            return True
        if bool(self.schema_version.strip()):
            return True
        return self.has_taxonomy_keys

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "schema_version": self.schema_version,
            "outcome": self.outcome,
            "verdict_kind": self.verdict_kind,
            "locked": self.locked,
            "scope": self.scope.to_dict(),
            "mechanism": self.mechanism,
            "closure_strength": self.closure_strength,
            "reopen_condition": self.reopen_condition,
            "variables_never_varied": list(self.variables_never_varied),
            "failure_class": self.failure_class,
            "establishing_control": self.establishing_control,
            "run_ids": list(self.run_ids),
            "campaign_ids": list(self.campaign_ids),
            "avenue_ids": list(self.avenue_ids),
            "finding_ids": list(self.finding_ids),
            "postmortem_paths": list(self.postmortem_paths),
            "backlog_ids": list(self.backlog_ids),
            "sprint_id": self.sprint_id,
            "status": self.status,
            "hypothesis_status": self.hypothesis_status,
            "hedged": self.hedged,
            "caveat": self.caveat,
            "acknowledged_addenda": list(self.acknowledged_addenda),
            "source_kind": self.source_kind,
            "path": str(self.file_path) if self.file_path else "",
            "rel_path": self.rel_path,
            "supersession_banners": list(self.supersession_banners),
            "superseded_claims": list(self.superseded_claims),
            "is_superseded": self.is_superseded,
        }


@dataclass
class AddendumRecord:
    """Parsed addendum record declaring `amends` and optional `supersedes_claim` / `supersedes`."""

    id: str
    amends: str
    supersedes: bool = False
    supersedes_claim: list[str] = field(default_factory=list)
    reason: str = ""
    addendum_date: str = ""
    sprint_id: str = ""
    evidence_runs: list[str] = field(default_factory=list)
    file_path: Path | None = None
    rel_path: str = ""
    source_kind: str = "bth_verdict"

    def is_retracting(self) -> bool:
        return bool(self.supersedes_claim) or self.supersedes

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "amends": self.amends,
            "supersedes": self.supersedes,
            "supersedes_claim": list(self.supersedes_claim),
            "reason": self.reason,
            "addendum_date": self.addendum_date,
            "sprint_id": self.sprint_id,
            "evidence_runs": list(self.evidence_runs),
            "path": str(self.file_path) if self.file_path else "",
            "rel_path": self.rel_path,
            "source_kind": self.source_kind,
            "is_retracting": self.is_retracting(),
        }


@dataclass(frozen=True)
class SupersessionBanner:
    """Read-time banner injected whenever an addendum retracts a claim in a parent verdict/doc."""

    parent_id: str
    addendum_id: str
    addendum_path: str
    addendum_date: str
    supersedes_claim: list[str]
    reason: str
    banner_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "addendum_id": self.addendum_id,
            "addendum_path": self.addendum_path,
            "addendum_date": self.addendum_date,
            "supersedes_claim": list(self.supersedes_claim),
            "reason": self.reason,
            "banner_text": self.banner_text,
        }


@dataclass
class VerdictValidationIssue:
    """Single validation diagnostic on a VerdictRecord."""

    issue: str
    severity: str  # "error" | "warning" | "info"
    message: str
    error_code: str = BathosErrorCode.VERDICT_INVALID.value


@dataclass
class VerdictValidationResult:
    """Validation result for a verdict or addendum."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)
    issues: list[VerdictValidationIssue] = field(default_factory=list)
    error_code: str | None = None
    is_legacy: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "infos": list(self.infos),
            "is_legacy": self.is_legacy,
        }
        if self.error_code:
            out["error_code"] = self.error_code
        if not self.ok:
            out["error"] = "; ".join(self.errors) if self.errors else "Verdict validation failed"
        return out


def _infer_source_kind(path: Path, root: Path | None = None) -> str:
    rel = _rel_path_str(path, root)
    norm = rel.replace("\\", "/")
    if "/.bth/verdicts/" in f"/{norm}" or norm.startswith(".bth/verdicts/"):
        return "bth_verdict"
    if "/.praxia/verdicts/" in f"/{norm}" or norm.startswith(".praxia/verdicts/"):
        return "praxia_verdict"
    if "/.bth/findings/" in f"/{norm}" or norm.startswith(".bth/findings/"):
        return "finding"
    if path.suffix == ".md":
        return "doc"
    return "bth_verdict"


def _is_addendum_mapping(data: dict[str, Any]) -> bool:
    if isinstance(data.get("addendum"), dict):
        return True
    if "verdict" in data and isinstance(data["verdict"], dict):
        return False
    return bool("amends" in data and data.get("amends") is not None)


def _is_verdict_markdown_meta(meta: dict[str, Any]) -> bool:
    if not meta:
        return False
    if _is_addendum_mapping(meta):
        return False
    doc_kind = str(meta.get("doc_kind") or meta.get("kind") or meta.get("type") or "").strip().lower()
    if doc_kind == "verdict":
        return True
    if isinstance(meta.get("verdict"), dict):
        return True
    verdict_keys = {
        "outcome",
        "verdict",
        "verdict_kind",
        "locked",
        "schema_version",
        *STRUCTURED_TAXONOMY_KEYS,
    }
    return bool(set(meta) & verdict_keys)


def _extract_str_field(
    tbl: dict[str, Any],
    key: str,
    parse_errors: list[tuple[str, str]],
    *,
    error_code: str = BathosErrorCode.VERDICT_INVALID.value,
) -> str:
    if key not in tbl or tbl[key] is None:
        return ""
    val = tbl[key]
    if not isinstance(val, str):
        parse_errors.append((error_code, f"Field '{key}' must be a string, got {type(val).__name__}"))
        return ""
    return val.strip()


def _parse_verdict_mapping(
    data: dict[str, Any],
    *,
    default_id: str,
    source_kind: str,
    file_path: Path | None = None,
    rel_path: str = "",
    raise_on_shape_error: bool = True,
) -> VerdictRecord:
    verdict_sub = data.get("verdict")
    if isinstance(verdict_sub, dict):
        tbl: dict[str, Any] = dict(verdict_sub)
        # Allow top-level metadata fallback when subtable omits it
        for fallback_key in (
            "schema_version",
            "id",
            "verdict_id",
            "scope",
            "mechanism",
            "closure_strength",
            "reopen_condition",
            "variables_never_varied",
            "failure_class",
            "establishing_control",
            "run_ids",
            "campaign_ids",
            "avenue_ids",
            "finding_ids",
            "postmortem_paths",
            "verdict_kind",
            "locked",
        ):
            if fallback_key not in tbl and fallback_key in data:
                tbl[fallback_key] = data[fallback_key]
    else:
        tbl = dict(data)

    parse_errors: list[tuple[str, str]] = []

    raw_id = (
        tbl.get("id")
        or tbl.get("verdict_id")
        or tbl.get("finding_id")
        or tbl.get("question_slug")
        or default_id
    )
    vid = str(raw_id).strip() if raw_id is not None else default_id

    schema_version = _extract_str_field(tbl, "schema_version", parse_errors)
    title = _extract_str_field(tbl, "title", parse_errors) or _extract_str_field(
        tbl, "question", parse_errors
    )

    outcome_declared = "outcome" in tbl or (
        isinstance(data.get("verdict"), str) and bool(str(data.get("verdict")).strip())
    )
    if "outcome" in tbl:
        outcome = _extract_str_field(tbl, "outcome", parse_errors)
    elif isinstance(tbl.get("verdict"), str):
        outcome = str(tbl["verdict"]).strip()
        outcome_declared = True
    else:
        outcome = ""

    verdict_kind = _extract_str_field(tbl, "verdict_kind", parse_errors).lower()

    raw_locked = tbl.get("locked", False)
    if isinstance(raw_locked, bool):
        locked = raw_locked
    else:
        parse_errors.append(
            (BathosErrorCode.VERDICT_INVALID.value, f"Field 'locked' must be a boolean, got {raw_locked!r}")
        )
        locked = False

    scope_present = "scope" in tbl
    scope = VerdictScope()
    if scope_present:
        try:
            scope = parse_verdict_scope(tbl["scope"])
        except VerdictInvalidError as exc:
            if raise_on_shape_error:
                raise
            parse_errors.append((BathosErrorCode.VERDICT_INVALID.value, str(exc)))

    mechanism = _extract_str_field(tbl, "mechanism", parse_errors)
    closure_strength = _extract_str_field(tbl, "closure_strength", parse_errors)
    reopen_condition = _extract_str_field(tbl, "reopen_condition", parse_errors)
    failure_class = _extract_str_field(
        tbl,
        "failure_class",
        parse_errors,
        error_code=BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value,
    )
    establishing_control = _extract_str_field(tbl, "establishing_control", parse_errors)

    vnv_present = "variables_never_varied" in tbl
    vnv: list[str] = []
    if vnv_present:
        raw_vnv = tbl["variables_never_varied"]
        if not isinstance(raw_vnv, list):
            msg = "Field 'variables_never_varied' must be a list of non-empty strings"
            if raise_on_shape_error:
                raise VerdictInvalidError(msg)
            parse_errors.append((BathosErrorCode.VERDICT_INVALID.value, msg))
        else:
            for item in raw_vnv:
                if not isinstance(item, str):
                    msg = f"Field 'variables_never_varied' entries must be strings, got {item!r}"
                    if raise_on_shape_error:
                        raise VerdictInvalidError(msg)
                    parse_errors.append((BathosErrorCode.VERDICT_INVALID.value, msg))
                else:
                    vnv.append(item.strip())

    def _safe_list(key: str, *, allow_single_str: bool = False) -> list[str]:
        if key not in tbl or tbl[key] is None:
            return []
        try:
            return _normalize_str_list(tbl[key], key, allow_single_str=allow_single_str)
        except VerdictInvalidError as exc:
            if raise_on_shape_error:
                raise
            parse_errors.append((BathosErrorCode.VERDICT_INVALID.value, str(exc)))
            return []

    run_ids = _safe_list("run_ids", allow_single_str=True)
    for extra_rk in ("run_id", "supporting_runs"):
        for r in _safe_list(extra_rk, allow_single_str=True):
            if r not in run_ids:
                run_ids.append(r)

    campaign_ids = _safe_list("campaign_ids", allow_single_str=True)
    for extra_ck in ("campaign_id", "cited_campaigns"):
        for c in _safe_list(extra_ck, allow_single_str=True):
            if c not in campaign_ids:
                campaign_ids.append(c)

    avenue_ids = _safe_list("avenue_ids", allow_single_str=True)
    finding_ids = _safe_list("finding_ids", allow_single_str=True)
    postmortem_paths = _safe_list("postmortem_paths", allow_single_str=True)
    ack_addenda = _safe_list("acknowledged_addenda", allow_single_str=True)
    for ack in _safe_list("acknowledged_overrides", allow_single_str=True):
        if ack not in ack_addenda:
            ack_addenda.append(ack)

    backlog_raw = tbl.get("backlog_ids", [])
    backlog_ids = list(backlog_raw) if isinstance(backlog_raw, list) else []

    has_taxonomy = bool(set(tbl) & STRUCTURED_TAXONOMY_KEYS) or bool(
        set(data) & STRUCTURED_TAXONOMY_KEYS
    )

    if raise_on_shape_error and parse_errors:
        first_code, first_msg = parse_errors[0]
        if first_code == BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value:
            raise VerdictFailureClassInvalidError(first_msg, verdict_id=vid, path=rel_path)
        raise VerdictInvalidError(first_msg, verdict_id=vid, path=rel_path)

    return VerdictRecord(
        id=vid,
        title=title,
        schema_version=schema_version,
        outcome=outcome,
        outcome_declared=outcome_declared,
        verdict_kind=verdict_kind,
        locked=locked,
        scope=scope,
        scope_present=scope_present,
        mechanism=mechanism,
        closure_strength=closure_strength,
        reopen_condition=reopen_condition,
        variables_never_varied=vnv,
        variables_never_varied_present=vnv_present,
        failure_class=failure_class,
        establishing_control=establishing_control,
        run_ids=run_ids,
        campaign_ids=campaign_ids,
        avenue_ids=avenue_ids,
        finding_ids=finding_ids,
        postmortem_paths=postmortem_paths,
        backlog_ids=backlog_ids,
        sprint_id=str(tbl.get("sprint_id") or "").strip(),
        status=str(tbl.get("status") or "").strip(),
        hypothesis_status=str(tbl.get("hypothesis_status") or "").strip(),
        hedged=bool(tbl.get("hedged", False)),
        caveat=str(tbl.get("caveat") or "").strip(),
        acknowledged_addenda=ack_addenda,
        source_kind=source_kind,
        file_path=file_path,
        rel_path=rel_path,
        has_taxonomy_keys=has_taxonomy,
        parse_errors=parse_errors,
    )


def _parse_addendum_mapping(
    data: dict[str, Any],
    *,
    default_id: str,
    source_kind: str,
    file_path: Path | None = None,
    rel_path: str = "",
) -> AddendumRecord:
    raw_sub = data.get("addendum")
    if raw_sub is not None and not isinstance(raw_sub, dict):
        raise VerdictAddendumInvalidError(
            f"[addendum] must be a table, got {type(raw_sub).__name__}",
            path=rel_path,
        )
    tbl: dict[str, Any] = dict(raw_sub) if isinstance(raw_sub, dict) else dict(data)

    raw_amends = tbl.get("amends")
    if not isinstance(raw_amends, str) or not raw_amends.strip():
        raise VerdictAddendumInvalidError(
            "Addendum requires a non-empty 'amends' target string",
            path=rel_path,
        )
    amends = raw_amends.strip()

    raw_supersedes = tbl.get("supersedes", False)
    if not isinstance(raw_supersedes, bool):
        raise VerdictAddendumInvalidError(
            f"Addendum 'supersedes' must be a boolean, got {raw_supersedes!r}",
            path=rel_path,
        )

    raw_claims = tbl.get("supersedes_claim")
    claims: list[str] = []
    if raw_claims is None:
        pass
    elif isinstance(raw_claims, str):
        if raw_claims != "" and not raw_claims.strip():
            raise VerdictAddendumInvalidError(
                "Addendum 'supersedes_claim' cannot be whitespace-only",
                path=rel_path,
            )
        if raw_claims.strip():
            claims = [raw_claims.strip()]
    elif isinstance(raw_claims, list):
        for item in raw_claims:
            if not isinstance(item, str) or not item.strip():
                raise VerdictAddendumInvalidError(
                    f"Addendum 'supersedes_claim' list entries must be non-empty strings, got {item!r}",
                    path=rel_path,
                )
            cleaned = item.strip()
            if cleaned not in claims:
                claims.append(cleaned)
    else:
        raise VerdictAddendumInvalidError(
            f"Addendum 'supersedes_claim' must be a string or list of strings, got {type(raw_claims).__name__}",
            path=rel_path,
        )

    raw_reason = tbl.get("reason", "")
    if raw_reason is None:
        reason = ""
    elif not isinstance(raw_reason, str):
        raise VerdictAddendumInvalidError(
            f"Addendum 'reason' must be a string, got {type(raw_reason).__name__}",
            path=rel_path,
        )
    else:
        reason = raw_reason.strip()

    is_retracting = bool(claims) or raw_supersedes
    if is_retracting and (not reason or is_placeholder_value(reason)):
        raise VerdictAddendumInvalidError(
            "Addendum retracting a claim (supersedes_claim or supersedes=true) requires a non-empty, non-placeholder 'reason'",
            path=rel_path,
        )

    addendum_id = str(tbl.get("id") or tbl.get("addendum_id") or default_id).strip()
    addendum_date = str(tbl.get("addendum_date") or "").strip()
    sprint_id = str(tbl.get("sprint_id") or "").strip()

    ev_runs: list[str] = []
    ev_tbl = tbl.get("evidence") if isinstance(tbl.get("evidence"), dict) else data.get("evidence")
    if isinstance(ev_tbl, dict) and isinstance(ev_tbl.get("runs"), list):
        ev_runs = [str(r).strip() for r in ev_tbl["runs"] if isinstance(r, str) and r.strip()]
    elif isinstance(tbl.get("evidence_runs"), list):
        ev_runs = [
            str(r).strip() for r in tbl["evidence_runs"] if isinstance(r, str) and r.strip()
        ]

    return AddendumRecord(
        id=addendum_id,
        amends=amends,
        supersedes=raw_supersedes,
        supersedes_claim=claims,
        reason=reason,
        addendum_date=addendum_date,
        sprint_id=sprint_id,
        evidence_runs=ev_runs,
        file_path=file_path,
        rel_path=rel_path,
        source_kind=source_kind,
    )


def _load_raw_doc(path: Path) -> tuple[dict[str, Any], bool]:
    """Load TOML or markdown frontmatter mapping. Returns (data, is_markdown)."""
    if not path.is_file():
        raise VerdictNotFoundError(f"Verdict file not found: {path}", path=str(path))
    if path.suffix.lower() == ".md":
        from bathos.doc_store import parse_doc_frontmatter

        meta, _body, _delim = parse_doc_frontmatter(path.read_text(encoding="utf-8"))
        return meta, True
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise VerdictInvalidError(f"Failed to parse TOML in {path}: {exc}", path=str(path)) from exc
    if not isinstance(data, dict):
        raise VerdictInvalidError(f"Expected TOML table in {path}", path=str(path))
    return data, False


def parse_verdict_file(
    path: Path | str,
    *,
    workspace_root: Path | str | None = None,
    raise_on_shape_error: bool = True,
) -> VerdictRecord:
    """Parse a verdict TOML or markdown frontmatter file into a VerdictRecord."""
    p = Path(path)
    root = _resolve_root(workspace_root) if workspace_root is not None else None
    rel = _rel_path_str(p, root)
    source_kind = _infer_source_kind(p, root)
    data, _ = _load_raw_doc(p)
    if _is_addendum_mapping(data):
        raise VerdictInvalidError(
            f"{p} is an addendum ([addendum] / amends), not a verdict record",
            path=str(p),
        )
    return _parse_verdict_mapping(
        data,
        default_id=p.stem,
        source_kind=source_kind,
        file_path=p,
        rel_path=rel,
        raise_on_shape_error=raise_on_shape_error,
    )


def parse_addendum_file(
    path: Path | str,
    *,
    workspace_root: Path | str | None = None,
) -> AddendumRecord:
    """Parse an addendum TOML or markdown frontmatter file into an AddendumRecord."""
    p = Path(path)
    root = _resolve_root(workspace_root) if workspace_root is not None else None
    rel = _rel_path_str(p, root)
    source_kind = _infer_source_kind(p, root)
    data, _ = _load_raw_doc(p)
    if not _is_addendum_mapping(data):
        raise VerdictAddendumInvalidError(
            f"{p} is not an addendum (missing [addendum] table or 'amends' field)",
            path=str(p),
        )
    return _parse_addendum_mapping(
        data,
        default_id=p.stem,
        source_kind=source_kind,
        file_path=p,
        rel_path=rel,
    )


def is_verdict_negative(
    verdict: VerdictRecord,
    negative_pattern: re.Pattern[str] | None = None,
) -> bool:
    """Return True if *verdict* asserts a negative outcome."""
    if verdict.verdict_kind == "negative":
        return True
    if verdict.hypothesis_status.lower() == "refuted":
        return True
    return bool(verdict.outcome and is_negative_outcome(verdict.outcome, negative_pattern))


def validate_verdict(
    verdict: VerdictRecord,
    *,
    strict_legacy: bool = False,
    force_structured: bool = False,
    legacy: bool = False,
    negative_pattern: re.Pattern[str] | None = None,
    raise_on_error: bool = False,
) -> VerdictValidationResult:
    """Validate a VerdictRecord against #3352 and #3354 rules.

    When *legacy* is True, exempts pre-existing `.bth/findings/`, `.praxia/verdicts/`,
    and doc fixtures that lack `schema_version`, `locked = true`, and `#3352`/`#3354` keys.
    Otherwise, `.bth/verdicts/*.toml`, `locked = true`, `schema_version`, taxonomy keys,
    and explicit `force_structured=True` (`bth verdict validate`) are enforced fail-closed.
    """
    issues: list[VerdictValidationIssue] = []

    is_exempt_source = verdict.source_kind in ("finding", "praxia_verdict", "doc")
    is_unstructured_legacy = (
        is_exempt_source
        and not verdict.locked
        and not verdict.schema_version.strip()
        and not verdict.has_taxonomy_keys
    )

    if is_unstructured_legacy and (legacy or not force_structured):
        if strict_legacy:
            issues.append(
                VerdictValidationIssue(
                    issue="legacy_verdict_unstructured",
                    severity="error",
                    message=(
                        f"Legacy verdict '{verdict.id}' lacks schema_version='1.0' and structured "
                        "scope/closure_strength metadata (strict_legacy enabled)"
                    ),
                    error_code=BathosErrorCode.VERDICT_INVALID.value,
                )
            )
            res = VerdictValidationResult(
                ok=False,
                errors=[i.message for i in issues],
                issues=issues,
                error_code=BathosErrorCode.VERDICT_INVALID.value,
                is_legacy=True,
            )
            if raise_on_error:
                raise VerdictInvalidError(res.errors[0], verdict_id=verdict.id, errors=res.errors)
            return res

        info_msg = (
            f"Legacy verdict '{verdict.id}' has no schema_version or structured taxonomy keys; "
            "migrate to schema_version='1.0'"
        )
        issues.append(
            VerdictValidationIssue(
                issue="legacy_verdict_unstructured",
                severity="info",
                message=info_msg,
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )
        return VerdictValidationResult(
            ok=True,
            infos=[info_msg],
            issues=issues,
            is_legacy=True,
        )

    # Structured / fail-closed validation
    for code, msg in verdict.parse_errors:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_parse_error",
                severity="error",
                message=msg,
                error_code=code,
            )
        )

    if verdict.schema_version and verdict.schema_version != VERDICT_SCHEMA_VERSION:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_schema_version_invalid",
                severity="error",
                message=(
                    f"Unsupported verdict schema_version {verdict.schema_version!r}; "
                    f"expected {VERDICT_SCHEMA_VERSION!r}"
                ),
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    # Rule N4: outcome must be declared and non-empty
    if not verdict.outcome_declared or not verdict.outcome.strip():
        issues.append(
            VerdictValidationIssue(
                issue="verdict_outcome_missing",
                severity="error",
                message=f"Verdict '{verdict.id}' is missing a non-empty 'outcome' field",
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    if verdict.verdict_kind and verdict.verdict_kind not in VERDICT_KINDS:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_kind_invalid",
                severity="error",
                message=f"Invalid verdict_kind {verdict.verdict_kind!r}; expected one of {VERDICT_KINDS[1:]}",
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    if verdict.closure_strength and verdict.closure_strength not in CLOSURE_STRENGTHS:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_closure_strength_invalid",
                severity="error",
                message=(
                    f"Invalid closure_strength {verdict.closure_strength!r}; "
                    f"expected one of {CLOSURE_STRENGTHS}"
                ),
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    has_scope = verdict.scope.has_populated_axes()
    if verdict.scope_present and not has_scope:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_scope_empty",
                severity="error",
                message=f"Verdict '{verdict.id}' declares an empty [scope] table",
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )
    elif verdict.schema_version == VERDICT_SCHEMA_VERSION and not has_scope:
        issues.append(
            VerdictValidationIssue(
                issue="verdict_scope_missing",
                severity="error",
                message=f"Structured verdict '{verdict.id}' (schema_version='1.0') requires non-empty [scope]",
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    # Placeholder checks on populated string fields
    for fname in ("reopen_condition", "mechanism", "establishing_control"):
        fval = getattr(verdict, fname)
        if fval and is_placeholder_value(fval):
            code = (
                BathosErrorCode.VERDICT_CONTROL_REQUIRED.value
                if fname == "establishing_control"
                else BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value
            )
            issues.append(
                VerdictValidationIssue(
                    issue=f"verdict_{fname}_placeholder",
                    severity="error",
                    message=f"Verdict '{verdict.id}': '{fname}' cannot be a placeholder ({fval!r})",
                    error_code=code,
                )
            )

    if verdict.variables_never_varied_present:
        bad_vars = [v for v in verdict.variables_never_varied if is_placeholder_value(v)]
        if bad_vars:
            issues.append(
                VerdictValidationIssue(
                    issue="negative_scoped_missing_variables_never_varied",
                    severity="error",
                    message=(
                        f"Verdict '{verdict.id}': variables_never_varied contains blank or "
                        f"placeholder entry {bad_vars!r}"
                    ),
                    error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                )
            )

    # Failure-class taxonomy (#3354)
    if verdict.failure_class:
        if verdict.failure_class not in FAILURE_CLASSES:
            issues.append(
                VerdictValidationIssue(
                    issue="verdict_failure_class_invalid",
                    severity="error",
                    message=(
                        f"Verdict '{verdict.id}': invalid failure_class {verdict.failure_class!r}; "
                        f"expected one of {FAILURE_CLASSES}"
                    ),
                    error_code=BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value,
                )
            )
        elif verdict.failure_class == "undetermined":
            issues.append(
                VerdictValidationIssue(
                    issue="weak_closure_undetermined",
                    severity="warning",
                    message=(
                        f"weak_closure: verdict '{verdict.id}' has failure_class='undetermined'; "
                        "linked closures are flagged weak_closure=True"
                    ),
                )
            )
        elif not verdict.establishing_control.strip() or is_placeholder_value(
            verdict.establishing_control
        ):
            issues.append(
                VerdictValidationIssue(
                    issue="verdict_control_required",
                    severity="error",
                    message=(
                        f"Verdict '{verdict.id}': failure_class={verdict.failure_class!r} requires "
                        "non-empty, non-placeholder establishing_control"
                    ),
                    error_code=BathosErrorCode.VERDICT_CONTROL_REQUIRED.value,
                )
            )
    elif verdict.establishing_control.strip():
        issues.append(
            VerdictValidationIssue(
                issue="verdict_failure_class_missing",
                severity="error",
                message=f"Verdict '{verdict.id}': establishing_control requires failure_class",
                error_code=BathosErrorCode.VERDICT_INVALID.value,
            )
        )

    # Negative-claim lint rules (Rules N1-N3)
    if is_verdict_negative(verdict, negative_pattern):
        if not verdict.closure_strength:
            issues.append(
                VerdictValidationIssue(
                    issue="negative_missing_closure_strength",
                    severity="error",
                    message=(
                        f"Negative verdict '{verdict.id}' must declare closure_strength "
                        f"({', '.join(CLOSURE_STRENGTHS)})"
                    ),
                    error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                )
            )

        # Rule N1: testbed (and structured negative verdicts) require non-empty reopen_condition & scope
        if verdict.closure_strength == "testbed":
            if not has_scope:
                issues.append(
                    VerdictValidationIssue(
                        issue="negative_testbed_missing_reopen_condition",
                        severity="error",
                        message=(
                            f"Negative verdict '{verdict.id}' with closure_strength='testbed' "
                            "requires non-empty [scope]"
                        ),
                        error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                    )
                )
            if not verdict.reopen_condition.strip() or is_placeholder_value(
                verdict.reopen_condition
            ):
                issues.append(
                    VerdictValidationIssue(
                        issue="negative_testbed_missing_reopen_condition",
                        severity="error",
                        message=(
                            f"Negative verdict '{verdict.id}' with closure_strength='testbed' "
                            "requires non-empty, non-placeholder reopen_condition"
                        ),
                        error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                    )
                )
        else:
            if not verdict.reopen_condition.strip() or is_placeholder_value(
                verdict.reopen_condition
            ):
                issues.append(
                    VerdictValidationIssue(
                        issue="negative_missing_reopen_condition",
                        severity="error",
                        message=(
                            f"Negative verdict '{verdict.id}' requires non-empty, "
                            "non-placeholder reopen_condition"
                        ),
                        error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                    )
                )
            if verdict.closure_strength == "instrument-caveated" and not has_scope:
                issues.append(
                    VerdictValidationIssue(
                        issue="negative_instrument_caveated_missing_scope",
                        severity="error",
                        message=(
                            f"Negative verdict '{verdict.id}' with closure_strength='instrument-caveated' "
                            "requires non-empty [scope]"
                        ),
                        error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                    )
                )

        # Rule N2: scoped negative verdicts require non-empty variables_never_varied
        is_scoped = verdict.closure_strength in ("testbed", "instrument-caveated") or has_scope
        if is_scoped and (
            not verdict.variables_never_varied
            or any(is_placeholder_value(v) for v in verdict.variables_never_varied)
        ):
            issues.append(
                VerdictValidationIssue(
                    issue="negative_scoped_missing_variables_never_varied",
                    severity="error",
                    message=(
                        f"Scoped negative verdict '{verdict.id}' requires non-empty "
                        "variables_never_varied (use 'none — <reason>' only when zero axes held fixed)"
                    ),
                    error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                )
            )

        # Rule N3: mechanism closure requires mechanism, reopen_condition, determined failure_class, control
        if verdict.closure_strength == "mechanism":
            n3_reasons: list[str] = []
            if not verdict.mechanism.strip() or is_placeholder_value(verdict.mechanism):
                n3_reasons.append("non-empty non-placeholder mechanism")
            if not verdict.reopen_condition.strip() or is_placeholder_value(
                verdict.reopen_condition
            ):
                n3_reasons.append("non-empty non-placeholder reopen_condition")
            if not verdict.failure_class or verdict.failure_class == "undetermined":
                n3_reasons.append("determined failure_class (!= 'undetermined')")
            if not verdict.establishing_control.strip() or is_placeholder_value(
                verdict.establishing_control
            ):
                n3_reasons.append("non-empty non-placeholder establishing_control")
            if n3_reasons:
                issues.append(
                    VerdictValidationIssue(
                        issue="negative_mechanism_missing_justification",
                        severity="error",
                        message=(
                            f"Negative verdict '{verdict.id}' with closure_strength='mechanism' "
                            f"requires: {', '.join(n3_reasons)}"
                        ),
                        error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                    )
                )

        if verdict.schema_version == VERDICT_SCHEMA_VERSION and not verdict.failure_class:
            issues.append(
                VerdictValidationIssue(
                    issue="negative_missing_failure_class",
                    severity="error",
                    message=(
                        f"Structured v1 negative verdict '{verdict.id}' must declare failure_class"
                    ),
                    error_code=BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
                )
            )

    errors = [i.message for i in issues if i.severity == "error"]
    warnings = [i.message for i in issues if i.severity == "warning"]
    infos = [i.message for i in issues if i.severity == "info"]
    error_issues = [i for i in issues if i.severity == "error"]
    primary_code = error_issues[0].error_code if error_issues else None
    if len(error_issues) > 1:
        # Preserve specific failure_class / control_required / negative_unbacked codes over generic invalid
        priority = (
            BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value,
            BathosErrorCode.VERDICT_CONTROL_REQUIRED.value,
            BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value,
            BathosErrorCode.VERDICT_INVALID.value,
        )
        codes_present = {i.error_code for i in error_issues}
        for pcode in priority:
            if pcode in codes_present:
                primary_code = pcode
                break

    result = VerdictValidationResult(
        ok=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        infos=infos,
        issues=issues,
        error_code=primary_code,
        is_legacy=False,
    )
    if raise_on_error and not result.ok:
        msg = "; ".join(errors)
        if primary_code == BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value:
            raise VerdictFailureClassInvalidError(msg, verdict_id=verdict.id, errors=errors)
        if primary_code == BathosErrorCode.VERDICT_CONTROL_REQUIRED.value:
            raise VerdictControlRequiredError(msg, verdict_id=verdict.id, errors=errors)
        if primary_code == BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value:
            raise VerdictNegativeUnbackedError(msg, verdict_id=verdict.id, errors=errors)
        raise VerdictInvalidError(msg, verdict_id=verdict.id, errors=errors)
    return result


def _scan_verdict_sources(
    root: Path,
    *,
    include_findings: bool = True,
    include_docs: bool = True,
) -> list[tuple[Path, str, dict[str, Any]]]:
    """Scan `.bth/verdicts`, `.praxia/verdicts`, `.bth/findings`, and decision docs read-only."""
    items: list[tuple[Path, str, dict[str, Any]]] = []
    seen: set[Path] = set()

    def _add_toml_dir(directory: Path, source_kind: str) -> None:
        if not directory.is_dir():
            return
        for p in iter_project_files(directory, ".toml", event_name="verdicts.boundary_pruned"):
            res = p.resolve()
            if res in seen:
                continue
            seen.add(res)
            try:
                data = tomllib.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict):
                items.append((p, source_kind, data))

    _add_toml_dir(root / ".bth" / "verdicts", "bth_verdict")
    _add_toml_dir(root / ".praxia" / "verdicts", "praxia_verdict")
    if include_findings:
        _add_toml_dir(root / ".bth" / "findings", "finding")

    if include_docs:
        from bathos.doc_store import parse_doc_frontmatter

        for doc_dir in (root / ".bth" / "docs", root / ".praxia" / "docs" / "decisions"):
            if not doc_dir.is_dir():
                continue
            for p in iter_project_files(doc_dir, ".md", event_name="verdicts.boundary_pruned"):
                if "archive" in p.parts:
                    continue
                res = p.resolve()
                if res in seen:
                    continue
                seen.add(res)
                try:
                    meta, _body, _delim = parse_doc_frontmatter(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(meta, dict) and (_is_addendum_mapping(meta) or _is_verdict_markdown_meta(meta)):
                    items.append((p, "doc", meta))

    return items


def discover_addenda(workspace_root: Path | str | None = None) -> list[AddendumRecord]:
    """Discover all valid addendum records under workspace_root (read-only)."""
    root = _resolve_root(workspace_root)
    addenda: list[AddendumRecord] = []
    for p, source_kind, data in _scan_verdict_sources(root, include_findings=True, include_docs=True):
        if not _is_addendum_mapping(data):
            continue
        rel = _rel_path_str(p, root)
        try:
            addenda.append(
                _parse_addendum_mapping(
                    data,
                    default_id=p.stem,
                    source_kind=source_kind,
                    file_path=p,
                    rel_path=rel,
                )
            )
        except VerdictAddendumInvalidError:
            continue
    return addenda


def discover_verdicts(
    workspace_root: Path | str | None = None,
    *,
    include_findings: bool = True,
    include_docs: bool = True,
    attach_banners: bool = True,
    raise_on_shape_error: bool = False,
) -> list[VerdictRecord]:
    """Discover verdict records across `.bth/verdicts/`, `.praxia/verdicts/`, `.bth/findings/`, and docs."""
    root = _resolve_root(workspace_root)
    raw_items = _scan_verdict_sources(
        root, include_findings=include_findings, include_docs=include_docs
    )

    verdicts: list[VerdictRecord] = []
    addenda: list[AddendumRecord] = []
    for p, source_kind, data in raw_items:
        rel = _rel_path_str(p, root)
        if _is_addendum_mapping(data):
            with contextlib.suppress(VerdictAddendumInvalidError):
                addenda.append(
                    _parse_addendum_mapping(
                        data,
                        default_id=p.stem,
                        source_kind=source_kind,
                        file_path=p,
                        rel_path=rel,
                    )
                )
            continue
        if source_kind == "doc" and not _is_verdict_markdown_meta(data):
            continue
        rec = _parse_verdict_mapping(
            data,
            default_id=p.stem,
            source_kind=source_kind,
            file_path=p,
            rel_path=rel,
            raise_on_shape_error=raise_on_shape_error,
        )
        verdicts.append(rec)

    if attach_banners and addenda:
        for rec in verdicts:
            banners = _match_addenda_to_verdict(rec, addenda)
            if banners:
                rec.supersession_banners = [b.to_dict() for b in banners]
                rec.superseded_claims = _collect_claims_from_banners(rec.supersession_banners)
                rec.is_superseded = True

    return verdicts


def _id_or_path_matches(target: str, candidate: str) -> bool:
    t = target.strip().lower().replace("\\", "/")
    c = candidate.strip().lower().replace("\\", "/")
    if not t or not c:
        return False
    if t == c:
        return True
    if "/" in t and c.endswith("/" + t):
        return True
    if "/" in c and t.endswith("/" + c):
        return True
    if Path(t).name == Path(c).name and Path(t).name:
        return True
    if Path(t).stem == c or t == Path(c).stem:
        return True
    if len(c) >= 8 and t.startswith(c):
        return True
    return bool(len(t) >= 8 and c.startswith(t))


def _collect_claims_from_banners(banners: list[dict[str, Any]]) -> list[str]:
    claims: list[str] = []
    for b in banners:
        for c in b.get("supersedes_claim", []) or []:
            if c not in claims:
                claims.append(c)
    return claims


def _build_banner(parent_id: str, addendum: AddendumRecord) -> SupersessionBanner:
    claims_disp = (
        ", ".join(addendum.supersedes_claim)
        if addendum.supersedes_claim
        else "full verdict"
    )
    add_path = addendum.rel_path or (str(addendum.file_path) if addendum.file_path else "")
    add_date = addendum.addendum_date or "undated"
    banner_text = (
        f"SUPERSEDED CLAIM BANNER: Claim(s) [{claims_disp}] in {parent_id} "
        f"RETRACTED by addendum {addendum.id} ({add_path}, {add_date}): {addendum.reason}"
    )
    return SupersessionBanner(
        parent_id=parent_id,
        addendum_id=addendum.id,
        addendum_path=add_path,
        addendum_date=addendum.addendum_date,
        supersedes_claim=list(addendum.supersedes_claim),
        reason=addendum.reason,
        banner_text=banner_text,
    )


def _match_addenda_to_verdict(
    verdict: VerdictRecord,
    addenda: list[AddendumRecord],
) -> list[SupersessionBanner]:
    targets = [
        verdict.id,
        verdict.rel_path,
        str(verdict.file_path) if verdict.file_path else "",
        verdict.file_path.name if verdict.file_path else "",
        verdict.file_path.stem if verdict.file_path else "",
        *verdict.finding_ids,
        *verdict.postmortem_paths,
    ]
    banners: list[SupersessionBanner] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for add in addenda:
        if not add.is_retracting():
            continue
        if any(_id_or_path_matches(add.amends, t) for t in targets if t):
            key = (verdict.id, add.id, tuple(add.supersedes_claim))
            if key not in seen:
                seen.add(key)
                banners.append(_build_banner(verdict.id, add))
    return banners


def resolve_supersession_banners(
    workspace_root: Path | str | None = None,
    *,
    verdict: VerdictRecord | None = None,
    parent_id: str = "",
    parent_path: str = "",
    finding_id: str = "",
    question_slug: str = "",
    run_ids: list[str] | tuple[str, ...] = (),
    campaign_ids: list[str] | tuple[str, ...] = (),
    postmortem_path: str = "",
    doc_path: str = "",
) -> list[dict[str, Any]]:
    """Resolve active addendum supersession banners for a verdict, finding, run, campaign, postmortem, or doc.

    Never mutates any file on disk. Resolves workspace_root via `resolve_workspace().fs_root`
    when omitted.
    """
    root = _resolve_root(workspace_root)
    verdicts = discover_verdicts(root, include_findings=True, include_docs=True, attach_banners=False)
    addenda = discover_addenda(root)
    if not addenda:
        return []

    retracting = [a for a in addenda if a.is_retracting()]
    if not retracting:
        return []

    banners: list[SupersessionBanner] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()

    def _add_banner(b: SupersessionBanner) -> None:
        key = (b.parent_id, b.addendum_id, tuple(b.supersedes_claim))
        if key not in seen:
            seen.add(key)
            banners.append(b)

    if verdict is not None:
        for b in _match_addenda_to_verdict(verdict, retracting):
            _add_banner(b)

    direct_targets = [
        t
        for t in (
            parent_id,
            parent_path,
            finding_id,
            question_slug,
            postmortem_path,
            doc_path,
            *run_ids,
            *campaign_ids,
        )
        if t and str(t).strip()
    ]
    if direct_targets:
        for add in retracting:
            for t in direct_targets:
                if _id_or_path_matches(add.amends, t):
                    pid = parent_id or finding_id or question_slug or doc_path or postmortem_path or t
                    _add_banner(_build_banner(pid, add))
                    break

    # Transitive resolution through discovered parent verdicts whose run_ids/campaign_ids/finding_ids/
    # postmortem_paths/doc_path match the queried entity.
    run_set = [r for r in run_ids if r and str(r).strip()]
    camp_set = [c for c in campaign_ids if c and str(c).strip()]
    for v in verdicts:
        matches_query = False
        if parent_id and _id_or_path_matches(parent_id, v.id):
            matches_query = True
        if parent_path and (
            _id_or_path_matches(parent_path, v.rel_path)
            or (v.file_path and _id_or_path_matches(parent_path, str(v.file_path)))
        ):
            matches_query = True
        if finding_id and (
            _id_or_path_matches(finding_id, v.id)
            or any(_id_or_path_matches(finding_id, f) for f in v.finding_ids)
        ):
            matches_query = True
        if question_slug and _id_or_path_matches(question_slug, v.id):
            matches_query = True
        if postmortem_path and any(
            _id_or_path_matches(postmortem_path, pm) for pm in v.postmortem_paths
        ):
            matches_query = True
        if doc_path and (
            _id_or_path_matches(doc_path, v.rel_path)
            or (v.file_path and _id_or_path_matches(doc_path, str(v.file_path)))
        ):
            matches_query = True
        if run_set and any(
            _id_or_path_matches(q_r, v_r) for q_r in run_set for v_r in v.run_ids
        ):
            matches_query = True
        if camp_set and any(
            _id_or_path_matches(q_c, v_c) for q_c in camp_set for v_c in v.campaign_ids
        ):
            matches_query = True
        if matches_query:
            for b in _match_addenda_to_verdict(v, retracting):
                _add_banner(b)

    return [b.to_dict() for b in banners]


def get_verdict(
    verdict_id_or_path: str,
    *,
    workspace_root: Path | str | None = None,
) -> VerdictRecord:
    """Resolve a single verdict by ID, filename, or path and attach supersession banners."""
    root = _resolve_root(workspace_root)
    query = verdict_id_or_path.strip()
    if not query:
        raise VerdictNotFoundError("verdict_id_or_path is required")

    candidate = Path(query)
    if not candidate.is_absolute():
        candidate = root / candidate
    if candidate.is_file():
        rec = parse_verdict_file(candidate, workspace_root=root, raise_on_shape_error=False)
        banners = resolve_supersession_banners(root, verdict=rec)
        rec.supersession_banners = banners
        rec.superseded_claims = _collect_claims_from_banners(banners)
        rec.is_superseded = bool(banners)
        return rec

    for v in discover_verdicts(root, include_findings=True, include_docs=True, attach_banners=True):
        if (
            _id_or_path_matches(query, v.id)
            or _id_or_path_matches(query, v.rel_path)
            or (v.file_path and _id_or_path_matches(query, v.file_path.name))
        ):
            return v

    raise VerdictNotFoundError(f"Verdict '{verdict_id_or_path}' not found in {root}", verdict_id=query)


def list_verdicts(
    *,
    workspace_root: Path | str | None = None,
    closure_strength: str = "",
    failure_class: str = "",
    superseded_only: bool = False,
    include_findings: bool = True,
    include_docs: bool = True,
) -> list[VerdictRecord]:
    """List discovered verdicts with optional filters and read-time supersession banners."""
    root = _resolve_root(workspace_root)
    verdicts = discover_verdicts(
        root,
        include_findings=include_findings,
        include_docs=include_docs,
        attach_banners=True,
    )
    out: list[VerdictRecord] = []
    for v in verdicts:
        if closure_strength and v.closure_strength != closure_strength:
            continue
        if failure_class and v.failure_class != failure_class:
            continue
        if superseded_only and not v.is_superseded:
            continue
        out.append(v)
    return out


def validate_verdict_file(
    path: Path | str,
    *,
    workspace_root: Path | str | None = None,
    legacy: bool = False,
    strict_legacy: bool = False,
) -> dict[str, Any]:
    """Validate a verdict or addendum file by path, returning a structured result dict."""
    raw_path = Path(path)
    root = _resolve_root(workspace_root) if workspace_root is not None else None
    p = raw_path if raw_path.is_absolute() or root is None else (root / raw_path)
    if not p.is_file():
        raise VerdictNotFoundError(f"Verdict or addendum file not found: {path}", path=str(path))

    data, _ = _load_raw_doc(p)
    rel = _rel_path_str(p, root)
    source_kind = _infer_source_kind(p, root)

    if _is_addendum_mapping(data):
        add = _parse_addendum_mapping(
            data,
            default_id=p.stem,
            source_kind=source_kind,
            file_path=p,
            rel_path=rel,
        )
        warnings: list[str] = []
        if workspace_root is not None or root is not None:
            ws_root = root or _resolve_root(None)
            verdicts = discover_verdicts(
                ws_root, include_findings=True, include_docs=True, attach_banners=False
            )
            matched = any(
                _id_or_path_matches(add.amends, t)
                for v in verdicts
                for t in (
                    v.id,
                    v.rel_path,
                    str(v.file_path) if v.file_path else "",
                    v.file_path.name if v.file_path else "",
                    v.file_path.stem if v.file_path else "",
                )
                if t
            )
            # Also check postmortems & findings/docs directly if not already in verdicts
            if not matched and not (ws_root / add.amends).exists():
                warnings.append(
                    f"Addendum '{add.id}' amends={add.amends!r} did not resolve to any parent verdict/doc in {ws_root}"
                )
        return {
            "ok": True,
            "kind": "addendum",
            "id": add.id,
            "path": str(p),
            "addendum": add.to_dict(),
            "errors": [],
            "warnings": warnings,
            "infos": [],
        }

    verdict = _parse_verdict_mapping(
        data,
        default_id=p.stem,
        source_kind=source_kind,
        file_path=p,
        rel_path=rel,
        raise_on_shape_error=False,
    )
    res = validate_verdict(
        verdict,
        strict_legacy=strict_legacy,
        force_structured=not legacy,
        legacy=legacy,
    )
    out = res.to_dict()
    out["kind"] = "verdict"
    out["id"] = verdict.id
    out["path"] = str(p)
    out["verdict"] = verdict.to_dict()
    return out
