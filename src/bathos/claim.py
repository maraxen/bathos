"""Claim-tier rigor: discriminability maps and union gates for confirmatory campaigns."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shlex
import tomllib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from bathos.errors import (
    LaunderingTripwireError,
    ParityEvidenceChangedError,
    ParityInputLostError,
    ParityRunsMissingError,
    ParityVerifyError,
)
from bathos.schema import lookup_run_failed_reason, run_failed_reason
from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS
from bathos.telemetry import event

if TYPE_CHECKING:
    from bathos.parity.store import ParityStore

logger = logging.getLogger(__name__)


class ValidationError:
    """Single validation error."""

    def __init__(self, message: str):
        self.message = message

    def __repr__(self):
        return f"ValidationError({self.message!r})"


@dataclass
class ValidationResult:
    """Result of claim validation."""

    ok: bool
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)


# The literal an unbound parity confound carries in a scaffolded claim. The write
# path in attest_parity is a text edit, so this exact spelling is load-bearing.
_EMPTY_PARITY_RUN_ID = 'parity_run_id = ""'
_EMPTY_PARITY_RECORD = 'parity_record = ""'
_PARITY_RECORD_REF_RE = re.compile(
    r"^(?P<record_id>[a-z0-9][a-z0-9._-]{2,80})@(?P<sha12>[0-9a-f]{12})\Z"
)
_OPAQUE_ID_RE = re.compile(r"^[A-Z][0-9]+$")
_PLACEHOLDER_LABEL_RE = re.compile(r"^REQUIRED:\s*", re.IGNORECASE)

# BP-3: default vocabulary of outcome labels considered a "strong negative" claim, requiring a
# --negative-check attestation at `bth campaign conclude`. Ported from asr's C5 NEGATIVE_PAT
# (scripts/gates/claim_hygiene.py); override per-project via `.bth.toml` [claim] negative_outcome_pattern.
DEFAULT_NEGATIVE_OUTCOME_PATTERN = re.compile(
    r"\b(fail(?:ed)?|falsified|void|no-?go|not-a-fair-test|dead[- ]?end|reversed|null|neutral|marginal)\b",
    re.IGNORECASE,
)


def is_negative_outcome(outcome_label: str, pattern: re.Pattern | None = None) -> bool:
    """True if outcome_label matches the negative-outcome vocabulary (BP-3, C5 port).

    Args:
        outcome_label: The --outcome value passed to `bth campaign conclude`
        pattern: Optional compiled override pattern (from .bth.toml [claim] negative_outcome_pattern);
            defaults to DEFAULT_NEGATIVE_OUTCOME_PATTERN
    """
    effective = pattern or DEFAULT_NEGATIVE_OUTCOME_PATTERN
    return bool(effective.search(outcome_label or ""))


def display_label(entity: dict) -> str:
    """Return human-facing label for a claim entity, falling back to id."""
    label = str(entity.get("label") or "").strip()
    entity_id = str(entity.get("id") or "").strip()
    if label:
        return label
    return entity_id if entity_id else "unknown"


def format_hypothesis_ref(claim: ClaimFile, hypothesis_id: str) -> str:
    """Resolve a hypothesis id to a human-readable reference string."""
    for hypothesis in claim.hypotheses:
        if hypothesis.get("id") == hypothesis_id:
            label = str(hypothesis.get("label") or "").strip()
            if label and label != hypothesis_id:
                return f"{label} ({hypothesis_id})"
            return display_label(hypothesis)
    return hypothesis_id


def format_clause_ref(clause: dict) -> str:
    """Return human-facing union-gate clause reference."""
    clause_id = str(clause.get("id") or "?").strip()
    description = str(clause.get("description") or "").strip()
    if description and description != clause_id:
        return f"{description} ({clause_id})"
    return description if description else clause_id


def format_clause_list(claim: ClaimFile, clause_ids: list[str]) -> list[str]:
    """Map union-gate clause ids to human-readable references."""
    by_id = {c.get("id"): c for c in claim.union_gate_clauses}
    return [format_clause_ref(by_id.get(cid, {"id": cid})) for cid in clause_ids]


def is_placeholder_label(entity_id: str, label: str) -> bool:
    """True when label is still a scaffold placeholder."""
    stripped = label.strip()
    if not stripped:
        return False
    if stripped == entity_id:
        return True
    return bool(_PLACEHOLDER_LABEL_RE.match(stripped))


@dataclass
class ClaimFile:
    """Parsed claim.bth.toml file."""

    headline: str
    kill_condition: str
    kill_condition_satisfiable_by_null: bool | None  # debt #1071, AC-23
    regime: str | None
    hypotheses: list[dict]  # {id, label, predicted_signature?}
    assumptions: list[dict]
    confounds: list[dict]
    discriminability: list[
        dict
    ]  # {hypothesis_a, hypothesis_b, planned_run_label, predicted_outcome}
    union_gate_clauses: list[dict]  # {id, description, hypothesis_ids}
    path: Path
    sha256: str
    decision_scope: dict[str, Any] = field(default_factory=dict)  # debt #2199
    formulation: dict[str, Any] = field(default_factory=dict)  # #3315
    has_formulation: bool = False
    reproduces_defect_acknowledged: bool = False  # #4126

    def __post_init__(self) -> None:
        if self.formulation:
            self.has_formulation = True


def parse_claim(path: Path) -> ClaimFile:
    """Parse a claim.bth.toml file.

    Args:
        path: Path to claim.bth.toml

    Returns:
        ClaimFile dataclass

    Raises:
        ValueError: If file cannot be parsed or is malformed
        FileNotFoundError: If file does not exist
    """
    if not path.exists():
        raise FileNotFoundError(f"Claim file not found at {path}")

    try:
        with open(path, "rb") as f:
            content = f.read()
            data = tomllib.loads(content.decode("utf-8"))
    except Exception as e:
        raise ValueError(f"Failed to parse claim TOML at {path}: {e}") from e

    if "premises" in data:
        raise ValueError(
            f"{path}: [premises]/[[premises]] are forbidden in claim.bth.toml; "
            "declare them in per-script <stem>.bth.toml sidecars"
        )

    claim_section = data.get("claim", {})

    headline = claim_section.get("headline", "")
    kill_condition = claim_section.get("kill_condition", "")
    kill_condition_satisfiable_by_null = claim_section.get("kill_condition_satisfiable_by_null")
    regime = claim_section.get("regime")

    hypotheses = data.get("hypotheses", [])
    assumptions = data.get("assumptions", [])
    confounds = data.get("confounds", [])
    discriminability = claim_section.get("discriminability", [])
    union_gate = claim_section.get("union_gate", {})
    union_gate_clauses = union_gate.get("clauses", [])
    raw_scope = (
        claim_section["decision_scope"]
        if "decision_scope" in claim_section
        else data.get("decision_scope", {})
    )
    if isinstance(raw_scope, dict):
        decision_scope: Any = {}
        for axis, levels in raw_scope.items():
            if isinstance(levels, (list, tuple)):
                decision_scope[str(axis)] = [str(lv) for lv in levels]
            elif isinstance(levels, str):
                decision_scope[str(axis)] = [levels]
            else:
                decision_scope[str(axis)] = levels
    else:
        decision_scope = raw_scope

    # Compute SHA256 of file content
    sha256_hex = hashlib.sha256(content).hexdigest()

    claim_formulation = claim_section.get("formulation")
    has_nonempty_claim_formulation = "formulation" in claim_section and (
        bool(claim_formulation)
        if isinstance(claim_formulation, dict)
        else claim_formulation is not None
    )
    if has_nonempty_claim_formulation:
        raw_formulation = claim_formulation
        has_explicit_formulation = True
    elif "formulation" in data:
        raw_formulation = data["formulation"]
        has_explicit_formulation = True
    elif "formulation" in claim_section:
        raw_formulation = claim_formulation
        has_explicit_formulation = True
    else:
        raw_formulation = {}
        has_explicit_formulation = False
    formulation: Any = (
        dict(raw_formulation) if isinstance(raw_formulation, dict) else raw_formulation
    )

    reproduces_defect_acknowledged = bool(
        claim_section.get("reproduces_defect_acknowledged")
        if "reproduces_defect_acknowledged" in claim_section
        else data.get("reproduces_defect_acknowledged", False)
    )

    return ClaimFile(
        headline=headline,
        kill_condition=kill_condition,
        kill_condition_satisfiable_by_null=kill_condition_satisfiable_by_null,
        regime=regime,
        hypotheses=hypotheses,
        assumptions=assumptions,
        confounds=confounds,
        discriminability=discriminability,
        union_gate_clauses=union_gate_clauses,
        path=path,
        sha256=sha256_hex,
        decision_scope=decision_scope,
        formulation=formulation,
        has_formulation=has_explicit_formulation,
        reproduces_defect_acknowledged=reproduces_defect_acknowledged,
    )


def load_registered_claim(
    db: duckdb.DuckDBPyConnection, campaign_id: str, workspace_root: Path | None = None
) -> ClaimFile | None:
    """Resolve + load the claim registered to a campaign, or None if it has none. (#3719)

    Mirrors the resolution `conclude_campaign` already does inline (campaigns.claim_path /
    claim_sha256 -> check_sha -> parse_claim), factored out so other call sites -- like
    `validate_sidecar`'s new claim-discriminability cross-check -- don't duplicate it.

    Args:
        db: DuckDB connection
        campaign_id: Campaign ID (prefix or full UUID)
        workspace_root: Project workspace root; defaults to resolve_workspace().fs_root

    Returns:
        The parsed ClaimFile, or None if the campaign has no registered claim
        (claim_path IS NULL — the opt-in adoption ladder, same as conclude_campaign).

    Raises:
        CampaignError: If campaign_id does not resolve
        FileNotFoundError: If the registered claim file is missing
        ValueError: If the claim file's SHA256 no longer matches the registered value
    """
    from bathos.campaigns import _resolve_campaign_id
    from bathos.workspace import resolve_workspace

    full_id = _resolve_campaign_id(db, campaign_id)

    row = db.execute(
        "SELECT claim_path, claim_sha256 FROM campaigns WHERE id=?", [full_id]
    ).fetchone()
    if not row or not row[0] or not row[1]:
        return None
    claim_path_rel, registered_sha = row[0], row[1]

    if workspace_root is None:
        workspace_root = resolve_workspace(Path.cwd()).fs_root

    abs_path = resolve_claim_path(claim_path_rel, workspace_root)
    if not abs_path.exists():
        raise FileNotFoundError(
            f"claim.bth.toml not found at {abs_path} — file may have been moved or deleted."
        )

    check_sha(claim_path_rel, registered_sha, workspace_root)
    return parse_claim(abs_path)


_BOOLEAN_REGIME_AXES = frozenset({"multichain", "ligand_context", "side_chain_context"})
_SCORED_SCOPE_VALUES = frozenset({"all", "designable_only"})
_DECODING_ORDER_SYNONYMS: dict[str, str] = {
    "fixed": "explicit",
    "deterministic": "explicit",
    "unconstrained": "arbitrary",
    "random": "arbitrary",
}


def _normalize_device_token(token: str) -> str:
    t = token.strip().lower()
    if not t:
        raise ValueError("device token must not be empty")
    if t == "cuda" or t.startswith("cuda:") or t == "rocm" or t.startswith("rocm:"):
        return "gpu"
    return t


def _normalize_decoding_token(token: str) -> str:
    t = token.strip().lower()
    if not t:
        raise ValueError("decoding_order token must not be empty")
    return _DECODING_ORDER_SYNONYMS.get(t, t)


def _scalar_token(val: Any) -> tuple[str, Any]:
    if isinstance(val, bool):
        return ("bool", val)
    if isinstance(val, int):
        return ("num", val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"regime float must be finite, got {val!r}")
        return ("num", val)
    if isinstance(val, str):
        s = val.strip().lower()
        if not s:
            raise ValueError("regime string value must not be empty")
        return ("str", s)
    raise ValueError(f"unsupported regime scalar type {type(val).__name__}")


def _custom_sort_key(val: Any) -> tuple[int, Any]:
    if isinstance(val, bool):
        return (0, val)
    if isinstance(val, (int, float)):
        return (1, val)
    return (2, str(val))


def canonicalize_regime(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize a `[parity.regime]` or `[confounds.reference_parity.regime]` mapping."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"regime must be a mapping, got {type(raw).__name__}")

    canon: dict[str, Any] = {}
    for raw_key, raw_val in raw.items():
        axis = str(raw_key).strip()
        if not axis:
            raise ValueError("regime axis name must not be blank")

        if axis in _BOOLEAN_REGIME_AXES:
            if not isinstance(raw_val, bool):
                raise ValueError(f"{axis}: expected bool, got {type(raw_val).__name__}")
            canon[axis] = raw_val
        elif axis == "scored_scope":
            if isinstance(raw_val, str):
                s = raw_val.strip().lower()
                if s not in _SCORED_SCOPE_VALUES:
                    raise ValueError(
                        f"scored_scope: invalid value {raw_val!r} "
                        f"(expected one of {sorted(_SCORED_SCOPE_VALUES)})"
                    )
                canon[axis] = s
            elif isinstance(raw_val, (list, tuple, set, frozenset)):
                if not raw_val:
                    raise ValueError("scored_scope collection must not be empty")
                scopes: set[str] = set()
                for item in raw_val:
                    if not isinstance(item, str):
                        raise ValueError(
                            f"scored_scope: invalid value {item!r} "
                            f"(expected one of {sorted(_SCORED_SCOPE_VALUES)})"
                        )
                    s = item.strip().lower()
                    if s not in _SCORED_SCOPE_VALUES:
                        raise ValueError(
                            f"scored_scope: invalid value {item!r} "
                            f"(expected one of {sorted(_SCORED_SCOPE_VALUES)})"
                        )
                    scopes.add(s)
                canon[axis] = "all" if "all" in scopes else "designable_only"
            else:
                raise ValueError(f"scored_scope: expected str, got {type(raw_val).__name__}")
        elif axis in ("decoding_order", "device"):
            norm_fn = (
                _normalize_decoding_token if axis == "decoding_order" else _normalize_device_token
            )
            if isinstance(raw_val, str):
                canon[axis] = norm_fn(raw_val)
            elif isinstance(raw_val, (list, tuple, set, frozenset)):
                if not raw_val:
                    raise ValueError(f"{axis}: collection must not be empty")
                normed: list[str] = []
                seen: set[str] = set()
                for item in raw_val:
                    if not isinstance(item, str):
                        raise ValueError(
                            f"{axis}: expected string entry, got {type(item).__name__}"
                        )
                    tok = norm_fn(item)
                    if tok not in seen:
                        seen.add(tok)
                        normed.append(tok)
                normed.sort()
                canon[axis] = normed[0] if len(normed) == 1 else normed
            else:
                raise ValueError(
                    f"{axis}: expected str or list of str, got {type(raw_val).__name__}"
                )
        elif isinstance(raw_val, (bool, int)):
            canon[axis] = raw_val
        elif isinstance(raw_val, float):
            if not math.isfinite(raw_val):
                raise ValueError(f"{axis}: float must be finite, got {raw_val!r}")
            canon[axis] = raw_val
        elif isinstance(raw_val, str):
            s = raw_val.strip().lower()
            if not s:
                raise ValueError(f"{axis}: string must not be empty")
            canon[axis] = s
        elif isinstance(raw_val, (list, tuple, set, frozenset)):
            if not raw_val:
                raise ValueError(f"{axis}: collection must not be empty")
            seen_tokens: set[tuple[str, Any]] = set()
            items_out: list[Any] = []
            for item in raw_val:
                kind, val = _scalar_token(item)
                tok = (kind, val)
                if tok not in seen_tokens:
                    seen_tokens.add(tok)
                    items_out.append(val)
            items_out.sort(key=_custom_sort_key)
            canon[axis] = items_out[0] if len(items_out) == 1 else items_out
        else:
            raise ValueError(f"{axis}: unsupported value type {type(raw_val).__name__}")

    return canon


def _active_regime_axes(canon: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in canon.items() if not isinstance(v, bool) or v is True}


def _check_parity_scope_comparison_kind(meta: Mapping[str, Any], run_id: str) -> str | None:
    """Reject `[confounds.reference_parity]` attestation on non-reference runs (`#2322`)."""
    raw_scope = meta.get("parity_scope")
    if raw_scope is None:
        return None
    if not isinstance(raw_scope, Mapping):
        return f"parity run '{run_id}' has malformed parity_scope metadata"
    comp_kind = str(raw_scope.get("comparison_kind", "") or "").strip()
    if comp_kind and comp_kind != "reference":
        return (
            f"parity run '{run_id}' has comparison_kind={comp_kind!r}; "
            "only 'reference' comparisons can satisfy [confounds.reference_parity]"
        )
    return None


def _parse_parity_record_ref(ref: str) -> tuple[str, str]:
    """Parse ``<record_id>@<sha12>`` for WP51 claim binding."""
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise ValueError(
            f"parity_record must have format '<record_id>@<sha12>' (12 lowercase hex chars), got {ref!r}"
        )
    m = _PARITY_RECORD_REF_RE.match(ref)
    if m is None:
        raise ValueError(
            f"parity_record must have format '<record_id>@<sha12>' (12 lowercase hex chars), got {ref!r}"
        )
    return m.group("record_id"), m.group("sha12")


def _clause_is_passing(result_val: str) -> bool:
    val = str(result_val or "").strip()
    return (
        val == "PASSES"
        or val.startswith("PASSES EXCEPT DECLARED DEVIATIONS")
        or val == "VALID"
        or val.startswith("VALID EXCEPT DECLARED DEVIATIONS")
    )


def _clause_is_protocol_controlled(result_val: str) -> bool:
    val = str(result_val or "").strip()
    return val.startswith(("PASSES EXCEPT DECLARED DEVIATIONS", "VALID EXCEPT DECLARED DEVIATIONS"))


def _collect_counted_scope(
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    has_registered_declaration: bool,
) -> dict[str, set[str]]:
    """Collect ``axis -> set(levels)`` covered by counted passing cells of a parity record."""
    from bathos.parity.schema import DATA_TIER_RANK

    raw_parity = declaration.get("parity")
    parity_sec: Mapping[str, Any] = raw_parity if isinstance(raw_parity, Mapping) else {}
    badge_min_tier = str(parity_sec.get("badge_min_tier") or "production_shape")
    min_rank = DATA_TIER_RANK.get(badge_min_tier, 2)

    scope: dict[str, set[str]] = {}

    def _add(axis: str, val: Any) -> None:
        if val is None:
            return
        bucket = scope.setdefault(axis, set())
        if isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                bucket.add(str(item))
        elif isinstance(val, Mapping):
            for k, v in val.items():
                _add(str(k), v)
        else:
            bucket.add(str(val))

    for cell in result.get("cells") or ():
        if not isinstance(cell, Mapping):
            continue
        dt = str(cell.get("data_tier") or "")
        if DATA_TIER_RANK.get(dt, -1) < min_rank:
            continue
        if bool(cell.get("exploratory", False)) and has_registered_declaration:
            continue
        verdict = str(cell.get("verdict") or "")
        if verdict not in ("pass", "declared_deviation"):
            continue
        _add("data_tier", dt)
        _add("pairing", cell.get("pairing"))
        _add("component_id", cell.get("component_id"))
        _add("use_id", cell.get("use_id"))
        av = cell.get("axis_value")
        if isinstance(av, Mapping):
            for ak, av_val in av.items():
                _add(str(ak), av_val)
        ks = cell.get("knob_setting")
        if isinstance(ks, Mapping):
            for kk, kv in ks.items():
                _add(str(kk), kv)

    return scope


CONTROL_RECORD_TEXT = (
    "is a control ([parity] control = true): it shows that the comparison works, not that a port "
    "matches, so no claim can rest on it"
)


def _newest_local_result(
    files: list[tuple[int, Path]],
    record_id: str,
    decl_sha: str,
    store: ParityStore,
    seen: Mapping[Path, Any],
) -> tuple[dict[str, Any] | None, str, Path | None, str]:
    """``(result, its file sha256, its path, problem)`` for the newest of this store's results.

    Which one is newest is history's rule (:func:`bathos.parity.history.unordered_results`).
    A non-empty *problem* means it cannot be told or read, so the result must not back a claim.
    """
    from bathos.parity.history import (
        NOT_STORED,
        NOT_STORED_TEXT,
        ResultSummary,
        _summarise_result,
        only_not_stored,
        unordered_remedy,
        unordered_results,
    )

    cache: dict[Path, ResultSummary | None] = dict(seen)  # holds the registered blobs
    for _version, path in files:
        if path not in cache:
            cache[path] = _summarise_result(path)
    own = [
        (version, path, summary[2])
        for version, path in files
        if (summary := cache[path]) is not None and summary[:2] == (record_id, decl_sha)
    ]
    result: dict[str, Any] | None = None
    file_sha = ""
    top: Path | None = None
    if own:
        # At one version a file is preferred to the store's blob of the registered result.
        _version, top, file_sha = max(
            own, key=lambda entry: (entry[0], entry[1] not in seen, str(entry[1]))
        )
        result = json.loads(_result_bytes(top, store, seen))
    unreadable, rivals, untimed = unordered_results(file_sha, files, record_id, decl_sha, cache)
    if only_not_stored(unreadable, cache):
        return result, file_sha, top, NOT_STORED_TEXT[0].upper() + NOT_STORED_TEXT[1:]
    if unreadable:
        unreadable = [u for u in unreadable if cache[u[1]] != NOT_STORED]
        why = "a local result cannot be read"
    elif rivals and own:
        names = ", ".join(sorted({str(path) for _v, path, _sha in own}))
        why = f"the file versions and grading times do not show which of these is newest: {names}"
    else:
        return result, file_sha, top, ""
    remedy = unordered_remedy(unreadable, untimed)
    return result, file_sha, top, f"{why}. {remedy[0].upper()}{remedy[1:]}"


def _result_bytes(path: Path, store: ParityStore, blobs: Mapping[Path, Any]) -> bytes:
    """A result's bytes; a registered blob may be packed, so the store reads it."""
    return store.get_bytes(path.name) if path in blobs else path.read_bytes()


def _fail_here_behind_another_store(
    files: list[tuple[int, Path]],
    newest: Path,
    record_id: str,
    decl_sha: str,
    store: ParityStore,
    seen: Mapping[Path, Any],
) -> str:
    """Why a newest result graded in another store cannot stand, or ``""``.

    It cannot while this store's own newest result does not pass.
    """
    from bathos.parity.history import other_store

    store_root = store.root
    stored = (store_root / "results").resolve()

    def graded_in(path: Path) -> str:
        if path in seen or path.resolve().parent == stored:
            return ""  # a registered blob is listed only if it was graded here
        try:
            return other_store(json.loads(path.read_bytes()), store_root)
        except (OSError, ValueError, AttributeError, RecursionError):
            return ""  # an unreadable file is handled by the ordering rule

    elsewhere = graded_in(newest)
    if not elsewhere:
        return ""
    here, _sha, path, problem = _newest_local_result(
        [entry for entry in files if not graded_in(entry[1])], record_id, decl_sha, store, seen
    )
    if not problem and (here is None or _result_passes(here)):
        return ""
    if path is None:
        return f"the newest result, {newest}, was graded in another store ({elsewhere}). {problem}"
    return (
        f"the newest result, {newest}, was graded in another store ({elsewhere}), and the newest "
        f"result of this store ({store_root}), {path}, does not pass: "
        f"{problem or _clause_results(here)}. Regrade the record in this store"
    )


def _clause_results(result: Mapping[str, Any] | None) -> list[str]:
    return [
        str(((c.get("axes") or {}).get("result") or {}).get("value") or "")
        for c in (result or {}).get("clauses") or ()
    ]


def _result_passes(result: Mapping[str, Any]) -> bool:
    return all(map(_clause_is_passing, _clause_results(result)))


def _resolve_parity_record_bundle(
    ref: str,
    *,
    parity_store: Path | str | None = None,
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve and validate ``<record_id>@<sha12>`` against the parity store (WP51)."""
    from bathos.parity.history import (
        brought_by_import,
        configured_declaration,
        local_record_files,
        this_store_results,
        unreadable_import_list,
    )
    from bathos.parity.ledger import (
        KIND_DECLARATION,
        KIND_REGISTRATION,
        LEDGER_DIRNAME,
        latest_per_record,
        read_entries,
    )
    from bathos.parity.store import ParityStore, require_parity_store, resolve_start_dir

    record_id, sha12 = _parse_parity_record_ref(ref)
    start_dir = resolve_start_dir(workspace_root)
    store, _store_res = require_parity_store(explicit=parity_store, start_dir=start_dir)

    decl_shas: set[str] = set()
    reg_meta: dict[str, Any] | None = None
    reg_decl_sha: str | None = None
    decl_paths_by_sha: dict[str, Path] = {}
    result_paths_by_sha: dict[str, Path] = {}
    result_shas_by_decl: dict[str, str] = {}
    if damaged := unreadable_import_list(store.root):
        raise ValueError(
            f"Parity record '{ref}': the import list {damaged} cannot be read, so this store's own "
            "results cannot be told from imported ones. Restore that file; if you remove it, "
            "the files it listed count as this store's own"
        )
    brought = brought_by_import(store.root)  # an imported base result is not a local grading
    # Paths this store itself recorded; an imported entry holds the exporter's paths.
    own_decl_paths: list[str] = []
    own_result_paths: list[str] = []

    def _note_own_paths(payload: Mapping[str, Any]) -> None:
        own_decl_paths.extend(
            str(payload[k]) for k in ("source_path", "decl_path") if payload.get(k)
        )
        if payload.get("result_path"):
            own_result_paths.append(str(payload["result_path"]))

    ledger_entries = read_entries(store.root)
    for le in ledger_entries:
        if le.record_id != record_id:
            continue
        dsha = str(le.declaration_sha256 or "").strip().lower()
        try:
            payload = json.loads(le.payload) if le.payload else {}
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        if le.kind in (KIND_DECLARATION, KIND_REGISTRATION) and not brought(
            store.root / LEDGER_DIRNAME / f"entry_{le.entry_id}.parquet"
        ):
            _note_own_paths(payload)
        if le.kind == KIND_DECLARATION and dsha:
            decl_shas.add(dsha)
            sp = payload.get("source_path")
            if isinstance(sp, str) and sp.strip():
                decl_paths_by_sha[dsha] = Path(sp)
        elif le.kind == KIND_REGISTRATION and dsha:
            decl_shas.add(dsha)
            reg_decl_sha = dsha
            reg_meta = dict(payload)
            dp = payload.get("decl_path")
            if isinstance(dp, str) and dp.strip():
                decl_paths_by_sha[dsha] = Path(dp)
            rp = payload.get("result_path")
            if isinstance(rp, str) and rp.strip():
                result_paths_by_sha[dsha] = Path(rp)
            rsha = payload.get("result_sha256")
            if isinstance(rsha, str) and rsha.strip():
                result_shas_by_decl[dsha] = rsha.strip().lower()

    decl_dir = store.root / "declarations" / record_id
    if decl_dir.is_dir():
        for mf in sorted(decl_dir.glob("*.json")):
            try:
                mobj = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(mobj, Mapping):
                continue
            dsha = str(mobj.get("declaration_sha256") or "").strip().lower()
            if dsha:
                decl_shas.add(dsha)
                sp = mobj.get("source_path")
                if isinstance(sp, str) and sp.strip() and dsha not in decl_paths_by_sha:
                    decl_paths_by_sha[dsha] = Path(sp)

    reg_file = store.root / "registrations" / f"{record_id}.json"
    if reg_file.is_file():
        try:
            rmeta = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            rmeta = {}
        if isinstance(rmeta, Mapping):
            if not brought(reg_file):
                _note_own_paths(rmeta)
            dsha = str(rmeta.get("declaration_sha256") or "").strip().lower()
            if dsha:
                decl_shas.add(dsha)
                reg_decl_sha = dsha
                reg_meta = dict(rmeta)
                dp = rmeta.get("decl_path")
                if isinstance(dp, str) and dp.strip():
                    decl_paths_by_sha[dsha] = Path(dp)
                rp = rmeta.get("result_path")
                if isinstance(rp, str) and rp.strip():
                    result_paths_by_sha[dsha] = Path(rp)
                rsha = rmeta.get("result_sha256")
                if isinstance(rsha, str) and rsha.strip():
                    result_shas_by_decl[dsha] = rsha.strip().lower()

    cand_result_files: list[Path] = []
    rdir = store.root / "results"
    if rdir.is_dir():
        for name in (
            f"{record_id}.result.json",
            f"{record_id}.parity.result.json",
            f"{record_id}.json",
        ):
            p = rdir / name
            if p.is_file() and not brought(p):
                cand_result_files.append(p)
        for p in sorted(rdir.glob(f"{record_id}*.json")):
            if p not in cand_result_files and not brought(p):
                cand_result_files.append(p)

    if not decl_shas and not cand_result_files:
        raise ValueError(f"Parity record '{record_id}' not found in parity store {store.root}")

    if reg_decl_sha is not None and not reg_decl_sha.startswith(sha12):
        raise ValueError(
            f"Parity record '{ref}' sha12 '{sha12}' does not match registered declaration '{reg_decl_sha[:12]}'"
        )

    matching_shas = sorted({s for s in decl_shas if s.startswith(sha12)})
    if len(matching_shas) > 1:
        raise ValueError(
            f"Ambiguous parity_record sha12 prefix '{sha12}' for '{record_id}' ({len(matching_shas)} matches)"
        )
    if not matching_shas:
        raise ValueError(
            f"Parity record '{ref}' declaration sha12 '{sha12}' does not match any declared version of '{record_id}'"
        )
    decl_sha = matching_shas[0]

    decl_path = decl_paths_by_sha.get(decl_sha)
    if reg_decl_sha == decl_sha and decl_path is not None and decl_path.is_file():
        disk_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        if disk_sha != decl_sha:
            raise ValueError(
                f"Registered parity declaration for '{ref}' was modified on disk: "
                f"expected sha256 {decl_sha[:12]}, got {disk_sha[:12]}"
            )

    declaration: dict[str, Any] | None = None
    if store.has(decl_sha):
        declaration = tomllib.loads(store.get_bytes(decl_sha).decode("utf-8"))
    elif decl_path is not None and decl_path.is_file():
        raw_d = decl_path.read_bytes()
        if hashlib.sha256(raw_d).hexdigest() == decl_sha:
            declaration = tomllib.loads(raw_d.decode("utf-8"))
    if declaration is None:
        raise ValueError(
            f"Declaration blob for '{ref}' ({decl_sha[:12]}) missing from store {store.root}"
        )

    result_obj: dict[str, Any] | None = None
    mismatched_result_shas: list[str] = []

    def _try_load_result(cand_obj: Mapping[str, Any]) -> dict[str, Any] | None:
        if str(cand_obj.get("record_id") or "") != record_id:
            return None
        rsha = str(cand_obj.get("record_sha256") or "").strip().lower()
        if rsha == decl_sha:
            return dict(cand_obj)
        if rsha:
            mismatched_result_shas.append(rsha)
        return None

    configured = configured_declaration(record_id, start_dir)
    if configured:
        own_decl_paths.append(configured)
    local_reports, local_results = local_record_files(record_id, own_decl_paths, own_result_paths)
    def _own_results(sha: str) -> tuple[list[tuple[int, Path]], dict[Path, Any]]:
        blobs: dict[Path, Any] = {}
        listed = this_store_results(
            store, ledger_entries, record_id, sha, local_results, brought, blobs
        )
        return listed, blobs

    local_files, blobs = _own_results(decl_sha)
    result_obj, local_sha, newest_path, result_problem = _newest_local_result(
        local_files, record_id, decl_sha, store, blobs
    )
    # The bytes this claim rests on, and the file they belong to: what the replay checks.
    result_bytes = b""
    result_path: Path | None = None
    if newest_path is not None:
        result_bytes = _result_bytes(newest_path, store, blobs)
        result_obj = json.loads(result_bytes)
        # A blob has no name of its own; it stands for the registered file.
        result_path = (
            newest_path
            if newest_path not in blobs
            else result_paths_by_sha.get(decl_sha)
        )
        # Said first: it names both results and both stores.
        result_problem = (
            _fail_here_behind_another_store(
                local_files, newest_path, record_id, decl_sha, store, blobs
            )
            or result_problem
        )

    search_paths: list[Path] = []
    if decl_sha in result_paths_by_sha:
        search_paths.append(result_paths_by_sha[decl_sha])
    if decl_path is not None:
        stem = (
            decl_path.name[: -len(".parity.bth.toml")]
            if decl_path.name.endswith(".parity.bth.toml")
            else decl_path.stem
        )
        search_paths.append(decl_path.parent / f"{stem}.parity.result.json")
        search_paths.append(decl_path.parent / f"{record_id}.parity.result.json")
    search_paths.extend(cand_result_files)
    for rp in search_paths if result_obj is None else ():
        if not rp.is_file():
            continue
        try:
            raw_cand = rp.read_bytes()
            cand = json.loads(raw_cand)
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(cand, Mapping):
            loaded = _try_load_result(cand)
            if loaded is not None:
                result_obj, result_bytes, result_path = loaded, raw_cand, rp
                break

    if result_obj is None:
        res_blob_sha = result_shas_by_decl.get(decl_sha)
        if res_blob_sha and store.has(res_blob_sha):
            result_bytes = store.get_bytes(res_blob_sha)
            parsed_res = json.loads(result_bytes.decode("utf-8"))
            if isinstance(parsed_res, Mapping):
                result_obj = _try_load_result(parsed_res)
                result_path = result_paths_by_sha.get(decl_sha)

    if result_obj is None:
        if result_problem:
            raise ValueError(f"Parity record '{ref}': {result_problem}")
        if mismatched_result_shas:
            raise ValueError(
                f"Parity record '{ref}' is ungraded for declaration '{sha12}' "
                f"(latest result is for '{mismatched_result_shas[0][:12]}')"
            )
        for imported in sorted((store.root / "imported" / record_id).glob("*.result.json")):
            beside = _declaration_beside(imported, decl_sha)
            if beside is not None:
                raise ValueError(
                    f"Parity record '{ref}' is only imported, not registered in this store. Register "
                    f"it with `bth parity register {beside} --result-path {imported}`"
                )
        register = (
            "`bth parity register <declaration> --result-path <result> "
            f"--parity-store {shlex.quote(str(store.root))}`"
        )
        if _declaration_was_imported(store, record_id, brought):
            raise ValueError(
                f"Parity record '{ref}' is only imported, not registered in this store. Register it "
                f"with {register}. After `bth parity import --out-dir` both files are in that folder; "
                "if they are nowhere, import the record's own bundle again"
            )
        raise ValueError(
            f"Parity record '{ref}' is ungraded, as far as this store knows. Grade it with "
            "`bth parity grade <declaration>` and register it, or, if a result was written "
            f"elsewhere, by `--out` or by `bth parity import --out-dir`, register that with {register}"
        )

    report_obj: dict[str, Any] | None = None
    report_candidates: list[Path] = [
        store.root / "reports" / f"{record_id}.parity.report.json",
        store.root / "reports" / f"{record_id}.report.json",
    ]
    if decl_path is not None:
        stem = (
            decl_path.name[: -len(".parity.bth.toml")]
            if decl_path.name.endswith(".parity.bth.toml")
            else decl_path.stem
        )
        report_candidates.insert(0, decl_path.parent / f"{stem}.parity.report.json")
        report_candidates.insert(1, decl_path.parent / f"{record_id}.parity.report.json")
    if local_sha:
        report_candidates += [p for _v, p in local_reports]
    for rep_p in report_candidates:
        if not rep_p.is_file():
            continue
        try:
            cand_rep = json.loads(rep_p.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if (
            isinstance(cand_rep, Mapping)
            and str(cand_rep.get("record_id") or "") == record_id
            and str(cand_rep.get("record_sha256") or "").strip().lower() == decl_sha
            and (not local_sha or str(cand_rep.get("result_sha256") or "").lower() == local_sha)
        ):
            report_obj = dict(cand_rep)
            break

    # The claim pins a declaration. Say when a later declaration's newest result does not pass.
    newer_note = ""
    latest = latest_per_record(ledger_entries).get(record_id)
    newer_sha = str(latest.declaration_sha256).lower() if latest is not None else decl_sha
    if newer_sha != decl_sha:
        newer_files, newer_blobs = _own_results(newer_sha)
        newer, _sha, _path, newer_problem = _newest_local_result(
            newer_files, record_id, newer_sha, store, newer_blobs
        )
        clause_values = _clause_results(newer)
        if newer_problem or (newer and not _result_passes(newer)):
            newer_note = (
                f"Parity record '{ref}' pins an older declaration; the newest result of "
                f"declaration {newer_sha[:12]} does not pass: "
                f"{newer_problem or clause_values}"
            )

    assert isinstance(store, ParityStore)
    return {
        "ref": ref,
        "store": store,
        "record_id": record_id,
        "decl_sha": decl_sha,
        "sha12": sha12,
        "declaration": declaration,
        "result": result_obj,
        "report": report_obj,
        "reg_meta": reg_meta,
        "decl_path": decl_path,
        "result_bytes": result_bytes,
        "result_path": result_path,
        "own_decl_paths": [Path(p) for p in own_decl_paths],
        "start_dir": start_dir,
        "has_registered_declaration": reg_decl_sha is not None,
        "catalog_dir": catalog_dir,
        "result_problem": result_problem,
        "newer_note": newer_note,
    }


def _declaration_was_imported(
    store: ParityStore, record_id: str, brought: Callable[[Path], bool]
) -> bool:
    """Whether an import brought what this store holds of the record's declaration."""
    from bathos.parity.ledger import KIND_DECLARATION, LEDGER_DIRNAME, readable_entries

    held = [
        store.root / LEDGER_DIRNAME / f"entry_{e.entry_id}.parquet"
        for e in readable_entries(store.root)
        if e.record_id == record_id and e.kind == KIND_DECLARATION
    ]
    held += (store.root / "declarations" / record_id).glob("*.json")
    return bool(held) and all(map(brought, held))


def _declaration_beside(result_path: Path, decl_sha: str) -> Path | None:
    """The declaration file in a result's folder that has *decl_sha*."""
    for path in sorted(result_path.parent.glob("*.toml")):
        with suppress(OSError):
            if hashlib.sha256(path.read_bytes()).hexdigest() == decl_sha:
                return path
    return None


def _replay_declaration_path(bundle: Mapping[str, Any]) -> tuple[Path, bool]:
    """``(path, holds)``: where the pinned declaration belongs, and whether that file holds it.

    The replay reads the project settings from its folder. An older declaration was replaced
    in its file since, so there the folder is what counts.
    """
    decl_sha = str(bundle["decl_sha"])
    result_path = bundle["result_path"]
    named = [p for p in (bundle["decl_path"], *reversed(bundle["own_decl_paths"])) if p is not None]
    from bathos.parity.history import is_imported_file

    if result_path is not None and is_imported_file(result_path, bundle["store"].root / "imported"):
        beside = _declaration_beside(result_path, decl_sha)
        if beside is not None:
            return beside, True
    for path in named:
        with suppress(OSError):
            if hashlib.sha256(path.read_bytes()).hexdigest() == decl_sha:
                return path, True
    for path in named:
        if path.parent.is_dir():
            return path, False
    return Path(bundle["start_dir"]) / f"{bundle['record_id']}.parity.bth.toml", False


def _replay_refusal(
    bundle: Mapping[str, Any], catalog_dir: Path | None, replays: dict[tuple[str, ...], str]
) -> str:
    """Why ``bth parity grade --verify`` refuses the result a claim rests on, or ``""``.

    It runs that same replay, on the very bytes the claim read. A replay that cannot run here
    is no support either. *replays* holds one command's answers, so that several clauses or
    campaigns on one record cost one replay.
    """
    from bathos.parity.grader import grade_parity_record
    from bathos.parity.history import IMPORT_MARKER_SUFFIX, is_imported_file, other_store
    from bathos.parity.record_config import load_record_config
    from bathos.parity.store import ParityStoreUnavailableError

    store, decl_sha = bundle["store"], str(bundle["decl_sha"])
    raw = bundle["result_bytes"]
    decl, holds = _replay_declaration_path(bundle)
    result = bundle["result_path"]
    if result is None:
        stem = decl.name.removesuffix(".toml").removesuffix(".bth").removesuffix(".parity")
        result = decl.parent / f"{stem}.parity.result.json"
    try:
        # As `parity grade --record` does: a record's own catalog setting comes first.
        cfg = load_record_config(str(bundle["record_id"]), start_dir=bundle["start_dir"])
    except ValueError as exc:
        return f"its settings cannot be read, so it was not checked and supports nothing: {exc}"
    catalog = cfg.catalog if cfg is not None and cfg.catalog is not None else catalog_dir
    key = (str(store.root), decl_sha, hashlib.sha256(raw).hexdigest(), str(result), str(catalog))
    if key in replays:
        return replays[key]
    try:
        grade_parity_record(
            decl,
            parity_store=store.root,
            catalog_dir=catalog,
            output_path=result,
            verify=True,
            track_run=False,
            stored_bytes=raw,
            declaration_bytes=store.get_bytes(decl_sha) if store.has(decl_sha) else None,
        )
        replays[key] = ""
        return ""
    except Exception as exc:  # noqa: BLE001 - whatever stops the replay, nothing was shown
        why = str(exc) or type(exc).__name__
        # These say themselves what to do; a grade over missing or changed evidence would do harm.
        says_how = (
            isinstance(
                exc, (ParityRunsMissingError, ParityEvidenceChangedError, ParityInputLostError)
            )
            or "`bth parity register" in why
        )
        # Anything else that stops the replay stops a new grade over the same evidence too.
        can_grade = isinstance(exc, ParityVerifyError)
        refused = not isinstance(exc, (OSError, duckdb.Error, ParityStoreUnavailableError))
    where = f"--parity-store {store.root}" + (f" --catalog-dir {catalog}" if catalog else "")
    elsewhere = other_store(bundle["result"], store.root)
    if says_how:
        advice = ""
    elif not refused:
        advice = "Remove that cause and run this command again"
    elif result.with_name(result.name + IMPORT_MARKER_SUFFIX).is_file():
        # `parity import --out-dir` wrote it, and does not overwrite it if it was edited since.
        advice = (
            f"If {result} was edited, move it away; then restore the imported files by importing "
            f"the bundle again with `--out-dir {result.parent}`"
        )
    elif is_imported_file(result, store.root / "imported"):
        advice = "Restore the imported files by importing the bundle again"
    elif not holds and elsewhere and bundle["result_path"] and not result.is_file():
        advice = (
            f"{result} and its declaration are not there any more. Restore them; if they were "
            f"imported, import the bundle again with `--out-dir {shlex.quote(str(result.parent))}`"
        )
    elif not holds and bundle.get("is_base"):
        advice = (
            f"Restore what this names. {decl} has another declaration by now; leave it as it is, "
            f"because declaration {decl_sha[:12]} was read from the store"
        )
    elif not holds:
        advice = (
            f"The claim pins declaration {decl_sha[:12]}, which {decl} no longer holds. Bind the "
            "claim to the record's current declaration"
        )
    elif not can_grade:
        advice = "Restore what this names"
    else:
        advice = (
            f"{f'It was graded in another store ({elsewhere}). ' if elsewhere else ''}"
            f"Restore what changed, or grade it here with `bth parity grade {decl} --out {result} "
            f"{where}` and register that with `bth parity register {decl} --result-path {result} "
            f"{where}`"
        )
    found = "does not verify" if refused else "could not be checked here"
    replays[key] = (
        f"the result {found}, so it supports nothing (checked as `bth parity grade --verify` "
        f"does, {where}): {why.rstrip('.')}. {advice}"
    ).rstrip()
    return replays[key]


def _not_registered(bundle: Mapping[str, Any], catalog: Path | None) -> str:
    """Why the result a claim rests on is not one registered in this store, or ``""``."""
    from bathos.parity.registered import not_registered_note, register_command, registered_results

    store = bundle["store"]
    decl, holds = _replay_declaration_path(bundle)
    path = bundle["result_path"] or decl
    note = not_registered_note(
        store,
        registered_results(store, bundle["record_id"], bundle["decl_sha"]),
        hashlib.sha256(bundle["result_bytes"]).hexdigest(),
        path,
        register_command(decl, path, store.root, catalog),
    )
    if note and not holds:
        return (
            f"a claim rests only on a registered result, and {path} is not registered here. The "
            f"claim pins declaration {str(bundle['decl_sha'])[:12]}, which {decl} no longer holds. "
            "Bind the claim to the record's current declaration, with its result registered"
        )
    return f"a claim rests only on a registered result. {note}" if note else ""


def _disclosures(bundle: Mapping[str, Any], catalog: Path | None) -> list[str]:
    """What the cited result says it does not show, and what qualifies its pass."""
    from bathos.parity.base_gaps import with_base_gaps
    from bathos.parity.headline import headline_qualifier, record_headline
    from bathos.parity.input_store import not_held_note
    from bathos.parity.judgement import LOOSER_SAME_AGENT_RULES
    from bathos.parity.superseded_note import superseded_line

    out: list[str] = []
    view = with_base_gaps(bundle["result"], bundle["store"].root)
    if headline_qualifier(view):
        out.append(record_headline(view))
    bases, _unread = _chained_bases(
        bundle["declaration"], bundle["store"], Path(bundle["start_dir"])
    )
    for source, prefix in ((bundle, ""), *((b, f"base '{b['ref']}': ") for b in bases)):
        result = source["result"]
        rule = str((result.get("grade_inputs") or {}).get("same_agent_rule") or "")
        if rule in LOOSER_SAME_AGENT_RULES:
            out.append(f"{prefix}same_agent_rule={rule!r} is looser than the default 'session'")
        block = result.get("what_this_run_can_and_cannot_establish") or {}
        out += [f"{prefix}Cannot establish: {line}" for line in block.get("cannot_establish") or ()]
        if note := not_held_note(result):
            out.append(f"{prefix}{note}")
        if line := superseded_line(
            result,
            parity_store=bundle["store"].root,
            catalog_dir=catalog,
            decl_path=source.get("decl_path"),
        ):
            out.append(f"{prefix}{line}")
    return list(dict.fromkeys(out))


def _parity_record_support(
    bundle: Mapping[str, Any],
    *,
    replays: dict[tuple[str, ...], str],
    catalog_dir: Path | None = None,
    **evaluate: Any,
) -> dict[str, Any]:
    """The one answer to "does this record support the claim?" for every command that asks.

    :func:`_evaluate_parity_record_for_claim` reads the stored result. If that would support
    the claim, the result must also verify now, so an earlier attestation is never repeated
    after its evidence changed; it must be the registered one, which alone shows that nobody
    changed it; and each base it is chained to must verify too.
    """
    res = _evaluate_parity_record_for_claim(bundle, catalog_dir=catalog_dir, **evaluate)
    if res["flagged"]:
        return res
    catalog = _infer_catalog_dir(evaluate.get("db"), catalog_dir, bundle["start_dir"])
    refusal = (
        _replay_refusal(bundle, catalog, replays)
        or _not_registered(bundle, catalog)
        or _base_refusal(bundle, catalog, replays)
    )
    res["disclosures"] = [] if refusal else _disclosures(bundle, catalog)
    if refusal:
        reason = f"Parity record '{bundle['ref']}': {refusal}"
        res.update(
            status="uncontrolled", flagged=True, refusal_reasons=[reason], flag_reasons=[reason]
        )
    return res


def _extract_unprobed_load_bearing_assumptions(
    declaration: Mapping[str, Any],
    *,
    parity_record_ref: str,
) -> list[dict[str, Any]]:
    """Map parity declaration unprobed load-bearing assumptions to claim untested assumptions (§3.16)."""
    out: list[dict[str, Any]] = []
    for a in declaration.get("assumption") or ():
        if not isinstance(a, Mapping):
            continue
        if not bool(a.get("load_bearing")):
            continue
        status_val = str(a.get("status") or "").strip()
        if status_val == "probed":
            continue
        aid = str(a.get("id") or "?")
        out.append(
            {
                "id": aid,
                "label": str(a.get("text") or aid),
                "status": "untested",
                "load_bearing": True,
                "source": "parity_record",
                "parity_record": parity_record_ref,
                "probe": str(a.get("probe") or ""),
            }
        )
    return out


def _own_record_paths(
    store: ParityStore, record_id: str, decl_sha: str, result_sha: str, start_dir: Path
) -> tuple[list[Path], Path | None]:
    """Where this store says the declaration files of a record are, and the file of one result.

    What an import brought names the exporter's paths. The imported files themselves are found in
    the store, or, after ``parity import --out-dir``, through ``registrations/``: registering the
    record here writes their paths there, also when the ledger has the exporter's entry already.
    """
    from bathos.parity.history import (
        brought_by_import,
        configured_declaration,
        is_imported_file,
    )
    from bathos.parity.ledger import (
        KIND_DECLARATION,
        KIND_REGISTRATION,
        LEDGER_DIRNAME,
        read_entries,
    )

    brought = brought_by_import(store.root)
    stated: list[tuple[str, Mapping[str, Any]]] = []
    meta = store.root / "registrations" / f"{record_id}.json"
    if meta.is_file() and not brought(meta):
        with suppress(OSError, ValueError):
            payload = json.loads(meta.read_bytes())
            if isinstance(payload, Mapping):
                stated.append((str(payload.get("declaration_sha256")), payload))
    for entry in read_entries(store.root):
        if (
            entry.record_id != record_id
            or entry.kind not in (KIND_DECLARATION, KIND_REGISTRATION)
            or brought(store.root / LEDGER_DIRNAME / f"entry_{entry.entry_id}.parquet")
        ):
            continue
        try:
            payload = json.loads(entry.payload)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, Mapping):
            stated.append((str(entry.declaration_sha256), payload))
    decls: list[Path] = []
    results: list[Path] = []
    for sha, payload in stated:
        decls += [Path(str(payload[k])) for k in ("source_path", "decl_path") if payload.get(k)]
        if (
            sha.lower() == decl_sha
            and str(payload.get("result_sha256")).lower() == result_sha
            and payload.get("result_path")
        ):
            results.append(Path(str(payload["result_path"])))
    imported_root = store.root / "imported"
    # A file that is still there, then one of this store's own, then the latest.
    ranked = sorted(results, key=lambda p: (p.is_file(), not is_imported_file(p, imported_root)))
    result = ranked[-1] if ranked else None
    if configured := configured_declaration(record_id, start_dir):
        decls.append(Path(configured))
    if result is None or not result.is_file():
        for path in sorted((store.root / "imported" / record_id).rglob("*.result.json")):
            with suppress(OSError):
                if hashlib.sha256(path.read_bytes()).hexdigest() == result_sha:
                    result = path
    return decls, result


def _chained_bases(
    declaration: Mapping[str, Any], store: ParityStore, start_dir: Path
) -> tuple[list[dict[str, Any]], str]:
    """``(the pinned result of every base below a record, why one cannot be read)``.

    Each is what :func:`_replay_refusal` takes. A base is what the chained declaration names by
    sha256, never a newer result of the same record.
    """
    from bathos.parity.grader_env import resolve_chained_base_result

    found: list[dict[str, Any]] = []
    queue: list[Mapping[str, Any]] = [declaration]
    seen: set[str] = set()
    while queue:
        for ref in queue.pop(0).get("reference") or ():
            if not isinstance(ref, Mapping) or ref.get("kind") != "chained_record":
                continue
            identity = ref.get("identity") if isinstance(ref.get("identity"), Mapping) else {}
            name = str(identity.get("base_record") or "?")
            sha = str(identity.get("base_result_sha256") or "").strip().lower()
            if sha in seen:
                continue
            seen.add(sha)
            info = resolve_chained_base_result(ref, store.root)
            base = info.get("result")
            decl_sha = str((base or {}).get("record_sha256") or "").lower()
            if info.get("status") != "ok" or not decl_sha or not store.has(decl_sha):
                return found, (
                    f"its base '{name}' cannot be read from the parity store {store.root}. Restore "
                    "the base's result and declaration there"
                )
            record_id = str((base or {})["record_id"])
            decls, result_path = _own_record_paths(store, record_id, decl_sha, sha, start_dir)
            base_decl = tomllib.loads(store.get_bytes(decl_sha).decode("utf-8"))
            queue.append(base_decl)
            stored = store.root / "results" / f"{record_id}.json"
            found.append(
                {
                    "ref": name,
                    "is_base": True,
                    "record_id": record_id,
                    "decl_sha": decl_sha,
                    "declaration": base_decl,
                    "result": base,
                    "result_bytes": (
                        store.get_bytes(sha) if store.has(sha) else stored.read_bytes()
                    ),
                    "result_path": result_path,
                    "decl_path": decls[-1] if decls else None,
                    "own_decl_paths": decls,
                    "store": store,
                    "start_dir": start_dir,
                }
            )
    return found, ""


def unusable_base_note(
    declaration: Mapping[str, Any], store: ParityStore, catalog: Path | None, start_dir: Path
) -> str:
    """Why no claim takes a record yet because of a base that this store lacks, or ``""``.

    For ``bth parity register``, which registers such a record all the same. Only a base whose files
    are not known here is replayed; a claim replays the others.
    """
    try:
        bases, unread = _chained_bases(declaration, store, start_dir)
        lacking = [b for b in bases if not b["decl_path"] and b["result_path"] is None]
        why = unread or next((w for b in lacking if (w := _one_base_refusal(b, catalog, {}))), "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        why = f"its chained base cannot be read: {exc}"
    if not why:
        return ""
    if unread and not why.startswith("its chained base"):
        root = shlex.quote(str(store.root))
        why += f", or import its own bundle with `bth parity import <bundle> --parity-store {root}`"
    return f"No claim takes this record yet: {why.rstrip('.')}."


def _base_refusal(
    bundle: Mapping[str, Any], catalog: Path | None, replays: dict[tuple[str, ...], str]
) -> str:
    """Why a base below this record gives no support, or ``""``. Each base is replayed too:
    the replay of the record itself reads only its base's stored result."""
    try:
        bases, unread = _chained_bases(
            bundle["declaration"], bundle["store"], Path(bundle["start_dir"])
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"its chained base cannot be read: {exc}"
    for base in bases:
        if why := _one_base_refusal(base, catalog, replays):
            return why
    return unread


def _one_base_refusal(
    base: Mapping[str, Any], catalog: Path | None, replays: dict[tuple[str, ...], str]
) -> str:
    """Why one base from :func:`_chained_bases` gives no support, or ``""``."""
    named = f"it is chained to '{base['ref']}'"
    if (base["declaration"].get("parity") or {}).get("control") is True:
        return f"{named}, which {CONTROL_RECORD_TEXT}. Chain it to a record that compares a port"
    if not (why := _replay_refusal(base, catalog, replays)):
        return ""
    if not base["decl_path"] and base["result_path"] is None:
        # Without its files the replay ran in this project's folder: what it said is not so.
        root = shlex.quote(str(base["store"].root))
        return (
            f"{named}, and this store does not know where that base's declaration and result "
            "files are, so the base was not checked. If its own bundle is not imported yet, "
            f"import it with `bth parity import <bundle> --parity-store {root}`. If it was "
            "imported with `--out-dir`, register it with `bth parity register <declaration> "
            f"--result-path <result> --parity-store {root}`, or import it again without "
            "`--out-dir`"
        )
    return (
        f"{named}, and of that base {why.rstrip('.')}. If this gives the base a new result, "
        "declare this record again with the sha256 of that result as base_result_sha256, run and grade it, "
        "register it, and bind the claim to it"
    )


def _chained_base_not_run(
    declaration: Mapping[str, Any], store: Any
) -> list[tuple[str, int | None]]:
    """Each base down a ``chained_record`` chain that has required cells never run.

    Returns ``(base_record, count)`` pairs. ``count`` is None when the base result cannot be
    resolved or counted, which a claim must treat as unknown. An empty list means every base
    in the chain ran all its required cells.
    """
    from bathos.parity.grader_env import resolve_chained_base_result
    from bathos.parity.not_run import required_not_run
    from bathos.parity.schema import resolve_authoritative_reference

    found: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    decl: Mapping[str, Any] = declaration
    while decl.get("reference"):
        ref_entry = resolve_authoritative_reference(decl)
        if ref_entry.get("kind") != "chained_record":
            break
        name = str((ref_entry.get("identity") or {}).get("base_record") or "?")
        info = resolve_chained_base_result(ref_entry, store.root)
        base = info.get("result")
        if info.get("status") != "ok" or not isinstance(base, Mapping):
            found.append((name, None))
            break
        sha = str(base.get("record_sha256") or "")
        if not sha or not store.has(sha):
            found.append((name, None))
            break
        if sha in seen:
            break
        seen.add(sha)
        decl = tomllib.loads(store.get_bytes(sha).decode("utf-8"))
        tier = str((decl.get("parity") or {}).get("badge_min_tier") or "production_shape")
        count, _src = required_not_run(base, badge_min_tier=tier)
        if count != 0:
            found.append((name, count))
    return found


def _evaluate_parity_record_for_claim(
    bundle: Mapping[str, Any],
    *,
    claim: ClaimFile | None = None,
    confound: Mapping[str, Any] | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    catalog_dir: Path | None = None,
    campaign_id: str | None = None,
    bar: str | None = None,
) -> dict[str, Any]:
    """Evaluate mode, C11/AMENDED, graded badge clauses, staleness, decision_scope, and regime."""
    from bathos.parity.not_run import required_not_run
    from bathos.parity.pins import assess_record_staleness
    from bathos.parity.readiness import VALID_BARS, _evaluate_c11

    ref = str(bundle["ref"])
    record_id = str(bundle["record_id"])
    store = bundle["store"]
    declaration = bundle["declaration"]
    result_obj = bundle["result"]
    report_obj = bundle.get("report")
    decl_path = bundle.get("decl_path")
    has_reg_decl = bool(bundle.get("has_registered_declaration"))

    parity_sec = declaration.get("parity") if isinstance(declaration.get("parity"), Mapping) else {}
    mode = str(parity_sec.get("mode") or "").strip()

    from bathos.parity.base_gaps import with_base_gaps
    from bathos.parity.headline import (
        headline_qualifier,
        is_partial,
        partial_reason,
        qualify,
        record_headline,
    )

    refusal_reasons: list[str] = []
    flag_reasons: list[str] = []

    if mode == "exploratory":
        refusal_reasons.append(
            f"Parity record '{ref}' has mode='exploratory' and cannot back a claim (spec §3.13, §3.17.2)"
        )
    if parity_sec.get("control") is True:
        refusal_reasons.append(f"Parity record '{ref}' {CONTROL_RECORD_TEXT}")
    if bundle.get("result_problem"):
        refusal_reasons.append(f"Parity record '{ref}': {bundle['result_problem']}")

    clauses = [c for c in (result_obj.get("clauses") or ()) if isinstance(c, Mapping)]
    reg_values = {
        str(((c.get("axes") or {}).get("registration") or {}).get("value") or "") for c in clauses
    }
    chained_base = result_obj.get("chained_base") or (
        (result_obj.get("grade_inputs") or {}).get("chained_base")
        if isinstance(result_obj.get("grade_inputs"), Mapping)
        else None
    )
    has_amended_clause = ("amended" in reg_values) or (
        isinstance(chained_base, Mapping) and chained_base.get("registration") == "amended"
    )

    explicit_bar: str | None = bar.strip() if isinstance(bar, str) and bar.strip() else None
    if explicit_bar is None and isinstance(confound, Mapping):
        rp_raw = confound.get("reference_parity")
        if isinstance(rp_raw, Mapping) and rp_raw.get("bar") is not None:
            explicit_bar = str(rp_raw.get("bar") or "").strip()
    if explicit_bar is not None and explicit_bar not in VALID_BARS:
        refusal_reasons.append(
            f"Invalid parity bar {explicit_bar!r} on [confounds.reference_parity]; expected one of {sorted(VALID_BARS)}"
        )
    eval_bar: Any = explicit_bar if explicit_bar in VALID_BARS else "submission"

    c11_res, _c11_labels, _c11_waivers, _reg_state = _evaluate_c11(
        bar=eval_bar,
        declaration=declaration,
        result_obj=result_obj,
        report_obj=report_obj,
    )
    if has_amended_clause and not c11_res["met"]:
        refusal_reasons.append(
            f"Parity record '{ref}' has AMENDED registration and fails C11 at the {eval_bar} bar: "
            f"{c11_res['summary']}"
        )
    elif explicit_bar is not None and not c11_res["met"]:
        refusal_reasons.append(
            f"Parity record '{ref}' fails C11 at the {eval_bar} bar: {c11_res['summary']}"
        )

    clause_results = [
        str(((c.get("axes") or {}).get("result") or {}).get("value") or "") for c in clauses
    ]
    headline_obj = with_base_gaps(result_obj, getattr(bundle.get("store"), "root", None))
    qualifier = headline_qualifier(headline_obj)
    if not clause_results or any(not _clause_is_passing(rv) for rv in clause_results):
        shown = [qualify(rv, qualifier) for rv in clause_results] or ["NO RESULT"]
        flag_reasons.append(f"Parity record '{ref}' badge clauses do not pass: {shown}")
    elif is_partial(headline_obj):
        flag_reasons.append(
            f"Parity record '{ref}' {partial_reason(headline_obj)}: {record_headline(headline_obj)}"
        )

    # A record with required cells that never ran answers only part of its question, whatever
    # the clause result says. Stored grades keep the verdict; claims and campaigns refuse it here.
    raw_decl_min_tier = parity_sec.get("badge_min_tier")
    not_run_count, _not_run_src = required_not_run(
        result_obj,
        badge_min_tier=str(raw_decl_min_tier) if raw_decl_min_tier else "production_shape",
        has_registered_declaration=has_reg_decl,
    )
    if not_run_count is None:
        flag_reasons.append(
            f"Parity record '{ref}' is undetermined: the graded result has no coverage count of "
            "required cells that never ran and no cells to count them from, so a claim cannot "
            "rest on it. Grade it again with `bth parity grade <declaration> --json` and register "
            "the new result with `bth parity register <declaration>`"
        )
    elif not_run_count > 0:
        flag_reasons.append(
            f"Parity record '{ref}' has {not_run_count} required cell(s) that never ran, so a claim "
            "or campaign cannot rest on it. To see them, run `bth parity grade <declaration> --json` "
            'and look for cells with verdict "not_run". To clear it, run the missing cells, grade '
            "again with `bth parity grade <declaration>`, and register the new result with "
            "`bth parity register <declaration>`"
        )

    for base_ref, base_count in _chained_base_not_run(declaration, store):
        flag_reasons.append(
            f"Parity record '{ref}' is chained to '{base_ref}', which has "
            f"{'an unknown number of' if base_count is None else base_count} required cell(s) that "
            "never ran, so a claim or campaign cannot rest on it. Complete the base record, then "
            "declare a new record chained to its new result"
        )

    is_stale = any(
        str(((c.get("axes") or {}).get("freshness") or {}).get("value") or "") == "stale"
        for c in clauses
    ) or any(
        str(ov).startswith("stale(")
        for c in (result_obj.get("cells") or ())
        if isinstance(c, Mapping)
        for ov in (c.get("overlays") or ())
    )
    stale_reasons: list[str] = []
    if is_stale:
        stale_reasons.append("graded result has stale cells/clauses")
    try:
        stale_res = assess_record_staleness(
            record_id,
            decl_path=decl_path,
            parity_store=store.root,
            catalog_dir=catalog_dir or bundle.get("catalog_dir"),
            _result_obj=result_obj,
            _declaration=declaration,
        )
        if stale_res.get("is_stale"):
            is_stale = True
            for r in stale_res.get("reasons") or ():
                if str(r) not in stale_reasons:
                    stale_reasons.append(str(r))
    except Exception as exc:
        logger.debug("Staleness check skipped for parity record %s: %s", record_id, exc)
    if is_stale:
        flag_reasons.append(
            f"Parity record '{ref}' is stale ({'; '.join(stale_reasons) or 'pin drift'})"
        )

    uncovered_scope: list[dict[str, Any]] = []
    if (
        claim is not None
        and getattr(claim, "decision_scope", None)
        and isinstance(claim.decision_scope, Mapping)
    ):
        counted_scope = _collect_counted_scope(
            declaration,
            result_obj,
            has_registered_declaration=has_reg_decl,
        )
        for axis, levels in claim.decision_scope.items():
            if not isinstance(levels, (list, tuple)):
                continue
            req = {str(lv) for lv in levels}
            covered = counted_scope.get(str(axis), set())
            missing = sorted(req - covered)
            if missing:
                uncovered_scope.append(
                    {
                        "axis": str(axis),
                        "missing_levels": missing,
                        "covered_levels": sorted(covered),
                    }
                )
        if uncovered_scope:
            parts = [
                f"{u['axis']} missing {u['missing_levels']} (covered: {u['covered_levels']})"
                for u in uncovered_scope
            ]
            flag_reasons.append(
                f"Claim decision_scope not covered by counted cells of parity record '{ref}': {'; '.join(parts)}"
            )

    regime_status = "not_declared"
    regime_mismatches: list[str] = []
    raw_decl_regime = parity_sec.get("regime")
    parity_regime = dict(raw_decl_regime) if isinstance(raw_decl_regime, Mapping) else None
    if confound is not None:
        try:
            prod_regime = resolve_production_regime(
                confound,
                db=db,
                catalog_dir=catalog_dir,
                campaign_id=campaign_id,
            )
            active_prod = _active_regime_axes(canonicalize_regime(prod_regime))
            if active_prod:
                regime_ok, r_mismatches = check_regime_compatibility(prod_regime, parity_regime)
                if not regime_ok:
                    regime_status = "scope-differs"
                    regime_mismatches = list(r_mismatches)
                    flag_reasons.append(
                        f"Parity record '{ref}' regime scope-differs: {'; '.join(r_mismatches)}"
                    )
                else:
                    regime_status = "compatible"
        except ValueError as exc:
            regime_status = "scope-differs"
            regime_mismatches = [str(exc)]
            flag_reasons.append(f"Parity record '{ref}' regime error: {exc}")

    untested = _extract_unprobed_load_bearing_assumptions(declaration, parity_record_ref=ref)

    # Attribution & discrepancy prediction readiness (#4126, §5.4)
    cells_list = [c for c in (result_obj.get("cells") or ()) if isinstance(c, Mapping)]
    is_bug_compat_rec = any(bool(c.get("reproduces_defect")) for c in cells_list)
    attr_block = (
        result_obj.get("attribution")
        if isinstance(result_obj.get("attribution"), Mapping)
        else None
    )
    if attr_block is not None:
        if attr_block.get("verified") is False:
            refusal_reasons.append(
                f"Parity record '{ref}' has unverified [[attribution]] arm evidence: "
                f"{'; '.join(str(e) for e in (attr_block.get('errors') or ())[:3]) or 'verification failed'}"
            )
        unexp_cnt = int(attr_block.get("ablation_unexplained_count") or 0)
        if unexp_cnt > 0:
            if is_bug_compat_rec:
                has_ack = bool(getattr(claim, "reproduces_defect_acknowledged", False))
                if not has_ack and claim is not None:
                    has_ack = any(
                        isinstance(a, Mapping)
                        and (
                            ref in str(a.get("text", "") or a.get("description", ""))
                            or "reproduces_defect" in str(a.get("id", "") or a.get("text", ""))
                        )
                        for a in (getattr(claim, "assumptions", ()) or ())
                    )
                if not has_ack:
                    flag_reasons.append(
                        f"Parity record '{ref}' has reproduces_defect with {unexp_cnt} unexplained failure(s) "
                        "without reproduces_defect_acknowledged = true or matching assumption clause on claim"
                    )
            else:
                flag_reasons.append(
                    f"Parity record '{ref}' has ablation_unexplained_count={unexp_cnt} (> 0)"
                )

    adjs_block = (
        result_obj.get("discrepancy_adjudications")
        if isinstance(result_obj.get("discrepancy_adjudications"), Mapping)
        else None
    )
    if adjs_block is not None and not is_bug_compat_rec:
        refuted_ids = sorted(
            str(did)
            for did, info in adjs_block.items()
            if isinstance(info, Mapping) and info.get("adjudication_status") == "refuted"
        )
        if refuted_ids:
            flag_reasons.append(
                f"Parity record '{ref}' has refuted discrepancy prediction(s): {refuted_ids}"
            )

    flagged = bool(refusal_reasons or flag_reasons)
    if flagged:
        status = "uncontrolled"
    elif any(_clause_is_protocol_controlled(rv) for rv in clause_results):
        status = "controlled-by-protocol"
    else:
        status = "controlled"

    return {
        "status": status,
        "flagged": flagged,
        "refusal_reasons": refusal_reasons,
        "flag_reasons": [*refusal_reasons, *flag_reasons],
        "clause_results": [qualify(rv, qualifier) for rv in clause_results],
        "c11": c11_res,
        "is_stale": is_stale,
        "stale_reasons": stale_reasons,
        "decision_scope_uncovered": uncovered_scope,
        "untested_assumptions": untested,
        "regime_status": regime_status,
        "regime_mismatches": regime_mismatches,
    }


def _inherited_parity_untested_assumptions(
    claim: ClaimFile,
    *,
    parity_store: Path | str | None = None,
    workspace_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect unprobed load-bearing assumptions inherited from cited ``parity_record`` confounds."""
    from bathos.parity.store import resolve_parity_store, resolve_start_dir

    refs: list[str] = []
    for confound in claim.confounds:
        if not isinstance(confound, Mapping):
            continue
        rp = confound.get("reference_parity")
        if isinstance(rp, Mapping):
            pr = str(rp.get("parity_record") or "").strip()
            if pr:
                refs.append(pr)
    if not refs:
        return []

    ws_hint = workspace_root or (claim.path.parent if getattr(claim, "path", None) else None)
    try:
        store_res = resolve_parity_store(
            explicit=parity_store, start_dir=resolve_start_dir(ws_hint)
        )
    except Exception:
        return []
    if store_res.path is None:
        return []

    waived_or_tested: set[str] = set()
    for a in claim.assumptions:
        if not isinstance(a, Mapping):
            continue
        aid = str(a.get("id") or "").strip()
        if not aid:
            continue
        if _assumption_is_waived(dict(a)) or str(a.get("status") or "").strip() == "tested":
            waived_or_tested.add(aid)

    inherited: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ref in refs:
        try:
            bundle = _resolve_parity_record_bundle(
                ref,
                parity_store=store_res.path,
                workspace_root=ws_hint,
            )
        except Exception:
            continue
        for item in _extract_unprobed_load_bearing_assumptions(
            bundle["declaration"], parity_record_ref=ref
        ):
            aid = item["id"]
            if aid in waived_or_tested or aid in seen_ids:
                continue
            seen_ids.add(aid)
            inherited.append(item)
    return inherited


def _claim_is_registered(
    db: duckdb.DuckDBPyConnection | None, campaign_id: str | None, claim_sha256: str | None
) -> bool:
    """True when the campaign's registered `claim_sha256` equals THIS claim's own sha256.

    `register_claim` stores the sha256 of the claim file bytes, which is `ClaimFile.sha256`, so a
    different draft validated against a campaign that already has a claim is not registered.
    """
    if db is None or not campaign_id or not claim_sha256:
        return False
    try:
        row = db.execute(
            "SELECT claim_sha256 FROM campaigns WHERE id = ?", [campaign_id]
        ).fetchone()
    except Exception:
        return False
    return bool(row and row[0] and str(row[0]) == claim_sha256)


def _check_port_provenance_for_claim(
    meta: Mapping[str, Any],
    confound: Mapping[str, Any],
    run_id: str,
    *,
    project_root: Path | None = None,
    registered: bool = False,
) -> tuple[list[str], list[str]]:
    """Verify `#2314` `[port_provenance]` metadata on a cited parity run.

    Enforces 'parity proves behaviour, never independence' and checks upstream revision
    against `[confounds.reference_parity]` declarations when present. A claim that asserts
    independence is also refused unless a clean-room assessment backs it (CR-8); that check
    runs before the early return below and resolves the parity store only for such claims.
    The existing note stays first in the returned notes; the clean-room lines follow it.
    """
    from bathos.parity.cleanroom_claim import (
        check_independence_claim,
        check_label_without_claim,
        claims_independence,
        refusal_error,
    )

    claims_independent = claims_independence(confound)
    extra_errors: list[str] = []
    extra_lines: list[str] = []
    if claims_independent:
        indep = check_independence_claim(
            meta, run_id, project_root=project_root, registered=registered
        )
        if indep.refused:
            extra_errors.append(refusal_error(indep, run_id))
        extra_lines.extend(indep.lines)
        extra_lines.extend(f"finding: {f}" for f in indep.findings)
    else:
        label = check_label_without_claim(meta)
        extra_lines.extend(label.lines)
        extra_lines.extend(f"finding: {f}" for f in label.findings)

    raw_pp = meta.get("port_provenance")
    if raw_pp is None:
        return extra_errors, extra_lines
    if not isinstance(raw_pp, Mapping):
        return [
            *extra_errors,
            f"parity run '{run_id}' has malformed port_provenance metadata",
        ], extra_lines

    entries: list[Mapping[str, Any]] = []
    if raw_pp.get("upstream") or raw_pp.get("relationship"):
        entries.append(raw_pp)
    raw_mods = raw_pp.get("modules")
    if isinstance(raw_mods, list):
        entries.extend(m for m in raw_mods if isinstance(m, Mapping))

    ref_par_raw = confound.get("reference_parity")
    ref_par: Mapping[str, Any] = ref_par_raw if isinstance(ref_par_raw, Mapping) else {}
    expected_rev = str(
        ref_par.get("upstream_revision")
        or ref_par.get("expected_revision")
        or ref_par.get("revision")
        or ""
    ).strip()
    expected_upstream = str(ref_par.get("upstream") or "").strip()

    errors: list[str] = []
    for entry in entries:
        rel = str(entry.get("relationship") or "").strip()
        rev = str(entry.get("revision") or "").strip()
        up = str(entry.get("upstream") or "").strip()
        rus = entry.get("read_upstream_source")
        if rel == "clean_room" and rus is True:
            errors.append(
                f"parity run '{run_id}' has contradictory port_provenance: "
                "relationship='clean_room' with read_upstream_source=true"
            )
        if claims_independent and (rel != "clean_room" or rus is True):
            errors.append(
                f"parity proves behaviour, never independence — run '{run_id}' declares "
                f"port_provenance relationship={rel!r}, read_upstream_source={rus!r} and cannot attest independence"
            )
        if expected_rev and rev and rev != expected_rev:
            errors.append(
                f"port_provenance upstream revision mismatch for run '{run_id}': "
                f"expected {expected_rev!r}, got {rev!r}"
            )
        if expected_upstream and up and up != expected_upstream:
            errors.append(
                f"port_provenance upstream mismatch for run '{run_id}': "
                f"expected {expected_upstream!r}, got {up!r}"
            )

    notes = ["parity proves behaviour, never independence", *extra_lines]
    return [*extra_errors, *errors], notes


def check_regime_compatibility(
    prod_regime: Mapping[str, Any],
    parity_regime: Mapping[str, Any] | None,
) -> tuple[bool, list[str]]:
    """Check whether `parity_regime` covers every active constraint in `prod_regime`."""
    try:
        prod_canon = canonicalize_regime(prod_regime)
    except ValueError as exc:
        return (False, [str(exc)])

    active_prod = _active_regime_axes(prod_canon)
    if not active_prod:
        if parity_regime:
            try:
                canonicalize_regime(parity_regime)
            except ValueError as exc:
                return (False, [str(exc)])
        return (True, [])

    if not parity_regime:
        axes_desc = ", ".join(sorted(active_prod))
        return (
            False,
            [
                f"attested parity run declares no [parity.regime] covering active production axes: {axes_desc}"
            ],
        )

    try:
        parity_canon = canonicalize_regime(parity_regime)
    except ValueError as exc:
        return (False, [str(exc)])

    mismatches: list[str] = []
    for axis, req in sorted(active_prod.items()):
        if axis in _BOOLEAN_REGIME_AXES:
            p_val = parity_canon.get(axis)
            if p_val is not True:
                mismatches.append(f"{axis}: production=True requires parity=True (got {p_val!r})")
            continue

        if axis not in parity_canon:
            mismatches.append(
                f"{axis}: omitted in parity [parity.regime] (production requires {req!r})"
            )
            continue

        p_val = parity_canon[axis]
        if axis == "scored_scope":
            req_set = {req} if isinstance(req, str) else set(req)
            if p_val == "all":
                continue
            if p_val == "designable_only":
                if "all" in req_set:
                    mismatches.append(
                        f"scored_scope: parity='designable_only' does not cover production={req!r}"
                    )
            else:
                p_set = {p_val} if isinstance(p_val, str) else set(p_val)
                if not req_set.issubset(p_set):
                    mismatches.append(
                        f"scored_scope: parity={p_val!r} does not cover production={req!r}"
                    )
        elif axis == "decoding_order":
            p_set = {p_val} if isinstance(p_val, str) else set(p_val)
            req_set = {req} if isinstance(req, str) else set(req)
            if "all" in p_set or "any" in p_set:
                continue
            if not req_set.issubset(p_set):
                mismatches.append(
                    f"decoding_order: parity={p_val!r} does not cover production={req!r}"
                )
        elif axis == "device":
            p_set = {p_val} if isinstance(p_val, str) else set(p_val)
            req_set = {req} if isinstance(req, str) else set(req)
            if not req_set.issubset(p_set):
                mismatches.append(f"device: parity={p_val!r} does not cover production={req!r}")
        else:
            if isinstance(req, bool):
                if p_val is not True:
                    mismatches.append(
                        f"{axis}: production=True requires parity=True (got {p_val!r})"
                    )
            else:
                req_items = req if isinstance(req, (list, tuple, set, frozenset)) else [req]
                p_items = p_val if isinstance(p_val, (list, tuple, set, frozenset)) else [p_val]
                req_tokens = {_scalar_token(x) for x in req_items}
                p_tokens = {_scalar_token(x) for x in p_items}
                if not req_tokens.issubset(p_tokens):
                    mismatches.append(f"{axis}: parity={p_val!r} does not cover production={req!r}")

    return (len(mismatches) == 0, mismatches)


def _merge_canonical_regimes(sources: list[Mapping[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for src in sources:
        canon = canonicalize_regime(src)
        for axis, val in canon.items():
            if axis in _BOOLEAN_REGIME_AXES:
                merged[axis] = bool(merged.get(axis, False) or val)
            elif axis == "scored_scope":
                if merged.get("scored_scope") == "all" or val == "all":
                    merged["scored_scope"] = "all"
                else:
                    merged["scored_scope"] = "designable_only"
            elif axis in ("decoding_order", "device"):
                vals: set[str] = set()
                prev = merged.get(axis)
                if isinstance(prev, str):
                    vals.add(prev)
                elif isinstance(prev, list):
                    vals.update(prev)
                if isinstance(val, str):
                    vals.add(val)
                elif isinstance(val, list):
                    vals.update(val)
                svals = sorted(vals)
                merged[axis] = svals[0] if len(svals) == 1 else svals
            else:
                if axis not in merged:
                    merged[axis] = val
                elif isinstance(merged[axis], bool) and isinstance(val, bool):
                    merged[axis] = bool(merged[axis] or val)
                else:
                    prev_items = (
                        merged[axis]
                        if isinstance(merged[axis], (list, tuple, set, frozenset))
                        else [merged[axis]]
                    )
                    cur_items = val if isinstance(val, (list, tuple, set, frozenset)) else [val]
                    seen_tokens: set[tuple[str, Any]] = set()
                    combined: list[Any] = []
                    for item in [*prev_items, *cur_items]:
                        tok = _scalar_token(item)
                        if tok not in seen_tokens:
                            seen_tokens.add(tok)
                            combined.append(item)
                    combined.sort(key=_custom_sort_key)
                    merged[axis] = combined[0] if len(combined) == 1 else combined
    return merged


def _parse_metadata_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def resolve_production_regime(
    confound: Mapping[str, Any] | None,
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    catalog_dir: Path | None = None,
    campaign_id: str | None = None,
    coverage_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective production regime from confound declaration and campaign member runs."""
    sources: list[Mapping[str, Any]] = []
    if isinstance(confound, Mapping):
        ref_par = confound.get("reference_parity")
        if isinstance(ref_par, Mapping) and "regime" in ref_par and ref_par["regime"] is not None:
            raw_claim_regime = ref_par["regime"]
            if not isinstance(raw_claim_regime, Mapping):
                raise ValueError(
                    f"[confounds.reference_parity.regime] must be a table, got {type(raw_claim_regime).__name__}"
                )
            sources.append(raw_claim_regime)

    runs_with_regime: list[str] = []
    runs_without_regime: list[str] = []

    if campaign_id:
        from bathos.campaigns import union_campaign_member_ids

        cat_dir = _infer_catalog_dir(db, catalog_dir, None)
        member_ids = union_campaign_member_ids(db, campaign_id, cat_dir)

        hidden_ids: set[str] = set()
        if member_ids:
            with suppress(Exception):
                from bathos.validity import resolve_validity

                v_map = resolve_validity(member_ids, cat_dir or Path.cwd(), db=db)
                hidden_ids = {rid for rid, v in v_map.items() if v and v.is_hidden}

        cool_by_id: dict[str, Any] | None = None
        runs_tbl = _runs_table_name(db) if db is not None else "runs"

        for mid in member_ids:
            if mid in hidden_ids:
                continue

            outcome: str | None = None
            raw_meta: Any = None
            parity_run_type: str | None = None
            found_row = False

            if db is not None:
                try:
                    rows = db.execute(
                        f"SELECT outcome, metadata, parity_run_type FROM {runs_tbl} WHERE id = ?",
                        [mid],
                    ).fetchall()
                    if rows:
                        outcome, raw_meta, parity_run_type = rows[0]
                        found_row = True
                except Exception:
                    with suppress(Exception):
                        rows = db.execute(
                            f"SELECT outcome, metadata FROM {runs_tbl} WHERE id = ?",
                            [mid],
                        ).fetchall()
                        if rows:
                            outcome, raw_meta = rows[0]
                            found_row = True

            if not found_row and cat_dir is not None:
                if cool_by_id is None:
                    cool_by_id = {}
                    with suppress(Exception):
                        from bathos.catalog import read_runs

                        for cr in read_runs(cat_dir):
                            cool_by_id[cr.id] = cr
                cool_run = cool_by_id.get(mid)
                if cool_run is not None:
                    outcome = getattr(cool_run, "outcome", None)
                    raw_meta = getattr(cool_run, "metadata", None)
                    parity_run_type = getattr(cool_run, "parity_run_type", None)
                    found_row = True

            if not found_row:
                continue
            if (outcome or "").strip() in _NON_VERDICT_OUTCOMES:
                continue

            meta_dict = _parse_metadata_dict(raw_meta)
            raw_nested = meta_dict.get("metadata")
            nested_meta: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
            if (
                parity_run_type == "literature_parity"
                or nested_meta.get("parity_run_type") == "literature_parity"
            ):
                continue

            raw_pr = meta_dict.get("parity_regime")
            if isinstance(raw_pr, Mapping) and raw_pr:
                runs_with_regime.append(mid)
                sources.append(raw_pr)
            else:
                runs_without_regime.append(mid)

    if coverage_info is not None:
        coverage_info["partial_coverage"] = bool(runs_with_regime and runs_without_regime)
        coverage_info["runs_with_regime"] = runs_with_regime
        coverage_info["runs_without_regime"] = runs_without_regime

    return _merge_canonical_regimes(sources)


def _escape_sql_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _query_parity_run_rows(
    db: duckdb.DuckDBPyConnection,
    where_clause: str,
    params: list[Any],
    *,
    include_output_metadata: bool = False,
) -> list[tuple[str, Any, Any, Any, Any]]:
    if include_output_metadata:
        try:
            return db.execute(
                f"SELECT id, outcome, metadata, parity_run_type, output_metadata FROM runs WHERE {where_clause}",
                params,
            ).fetchall()
        except Exception as exc:
            logger.debug(
                "Parity run query with output_metadata failed; retrying without it: %s", exc
            )
    rows = db.execute(
        f"SELECT id, outcome, metadata, parity_run_type FROM runs WHERE {where_clause}",
        params,
    ).fetchall()
    return [(r[0], r[1], r[2], r[3], None) for r in rows]


def _lookup_parity_run(
    db: duckdb.DuckDBPyConnection,
    run_ref: str,
    *,
    include_output_metadata: bool = False,
) -> tuple[str, tuple[str, Any, Any, Any, Any] | None, int]:
    """Hardened run lookup: exact `id = ?` first, else escaped `LIKE ? ESCAPE '\\'`."""
    if not run_ref:
        return ("not_found", None, 0)
    exact = _query_parity_run_rows(
        db, "id = ?", [run_ref], include_output_metadata=include_output_metadata
    )
    if len(exact) == 1:
        return ("found", exact[0], 1)
    if len(exact) > 1:
        return ("ambiguous", None, len(exact))
    escaped = _escape_sql_like(run_ref)
    prefixed = _query_parity_run_rows(
        db,
        "id LIKE ? ESCAPE '\\'",
        [escaped + "%"],
        include_output_metadata=include_output_metadata,
    )
    if not prefixed:
        return ("not_found", None, 0)
    if len(prefixed) > 1:
        return ("ambiguous", None, len(prefixed))
    return ("found", prefixed[0], 1)


def _matching_campaign_ids_for_claim(
    db: duckdb.DuckDBPyConnection | None,
    claim_path: Path | str | None,
    *,
    workspace_root: Path | None = None,
) -> list[str]:
    """Return campaign IDs whose `claim_path` exactly matches `claim_path` after normalization."""
    if db is None or not claim_path:
        return []
    target_path = Path(str(claim_path))
    target_raw = target_path.as_posix()
    target_resolved: Path | None = None
    with suppress(OSError):
        target_resolved = target_path.resolve()
    ws_root = workspace_root
    if ws_root is None:
        with suppress(Exception):
            from bathos.workspace import resolve_workspace

            ws_root = resolve_workspace(target_path.parent).fs_root

    try:
        rows = db.execute(
            "SELECT id, claim_path FROM campaigns WHERE claim_path IS NOT NULL AND claim_path != ''"
        ).fetchall()
    except Exception:
        return []

    matches: list[str] = []
    for cid, raw_cp in rows:
        if not cid or not raw_cp:
            continue
        cp_str = str(raw_cp)
        cp_path = Path(cp_str)
        matched = cp_path.as_posix() == target_raw
        if not matched and target_resolved is not None and cp_path.is_absolute():
            with suppress(OSError):
                matched = cp_path.resolve() == target_resolved
        if (
            not matched
            and target_resolved is not None
            and ws_root is not None
            and not cp_path.is_absolute()
        ):
            with suppress(OSError):
                matched = (ws_root.resolve() / cp_path).resolve() == target_resolved
        if matched and str(cid) not in matches:
            matches.append(str(cid))
    return matches


def _infer_campaign_id_for_claim(
    db: duckdb.DuckDBPyConnection | None,
    claim_path: Path | str | None,
    *,
    workspace_root: Path | None = None,
) -> str | None:
    """Return the unique campaign ID for `claim_path`, or None if unlinked/ambiguous."""
    matches = _matching_campaign_ids_for_claim(db, claim_path, workspace_root=workspace_root)
    return matches[0] if len(matches) == 1 else None


def validate_claim(
    claim: ClaimFile,
    db: duckdb.DuckDBPyConnection | None = None,
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
    campaign_id: str | None = None,
    *,
    parity_store: Path | str | None = None,
) -> ValidationResult:
    """Validate a parsed claim file.

    Args:
        claim: ClaimFile to validate
        db: Optional DuckDB connection for regime coverage check (AC-07)
        workspace_root: Optional project workspace root, enables the BP-2
            [confounds.synthetic_recovery] gate-state check

    Returns:
        ValidationResult with ok=True if no errors, False otherwise
    """
    errors = []
    warnings = []
    infos = []
    replays: dict[tuple[str, ...], str] = {}  # one replay per parity record, not per confound

    # AC-03: Missing headline
    if not claim.headline or claim.headline.strip() == "":
        errors.append(ValidationError("Missing or blank headline"))

    # AC-03: Blank kill_condition
    if not claim.kill_condition or claim.kill_condition.strip() == "":
        errors.append(ValidationError("kill_condition is required and must not be blank"))

    # AC-03: Fewer than 2 hypotheses
    if len(claim.hypotheses) < 2:
        errors.append(
            ValidationError(f"At least 2 hypotheses required, found {len(claim.hypotheses)}")
        )

    # AC-03: No null/misspec hypothesis
    has_null_or_misspec = any(
        "null" in h.get("id", "").lower() or "misspec" in h.get("id", "").lower()
        for h in claim.hypotheses
    )
    if not has_null_or_misspec:
        errors.append(
            ValidationError(
                "No hypothesis with 'null' or 'misspec' in id — expected a null/misspecification hypothesis"
            )
        )

    # AC-03/AC-14: Check for opaque IDs with no label (using corrected regex pattern)
    for h in claim.hypotheses:
        h_id = h.get("id", "")
        h_label = h.get("label", "")
        if _OPAQUE_ID_RE.match(h_id) and (not h_label or h_label.strip() == ""):
            errors.append(
                ValidationError(
                    f"Opaque hypothesis id '{h_id}' must have a descriptive label field (found blank)"
                )
            )

    for c in claim.confounds:
        c_id = c.get("id", "")
        c_label = c.get("label", "")
        if _OPAQUE_ID_RE.match(c_id) and (not c_label or c_label.strip() == ""):
            errors.append(
                ValidationError(
                    f"Opaque confound id '{c_id}' must have a descriptive label field (found blank)"
                )
            )

    # AC-03: Check discriminability entries for missing predicted_outcome
    for disc in claim.discriminability:
        if "predicted_outcome" not in disc or not disc.get("predicted_outcome"):
            h_a = format_hypothesis_ref(claim, disc.get("hypothesis_a", "?"))
            h_b = format_hypothesis_ref(claim, disc.get("hypothesis_b", "?"))
            label = disc.get("planned_run_label", "?")
            errors.append(
                ValidationError(
                    f"Discriminability entry for {h_a} vs {h_b} (run {label}) missing predicted_outcome"
                )
            )

    # AC-13: Validate [confounds.reference_parity] sub-blocks in confounds
    eff_campaign_id: str | None = None
    if campaign_id:
        if db is not None:
            try:
                from bathos.campaigns import _resolve_campaign_id

                eff_campaign_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
            except Exception:
                eff_campaign_id = campaign_id
        else:
            eff_campaign_id = campaign_id
    elif db is not None and getattr(claim, "path", None):
        eff_campaign_id = _infer_campaign_id_for_claim(
            db, claim.path, workspace_root=workspace_root
        )

    from bathos.parity.cleanroom_claim import (
        check_claim_without_parity_run,
        claims_independence,
        is_cleanroom_text,
        refusal_error,
        with_claim_text,
    )

    def _refuse_without_parity_run(confound: Mapping[str, Any]) -> None:
        """CR-8: a claim that asserts independence is refused when no parity run is checked."""
        chk = check_claim_without_parity_run(
            registered=_claim_is_registered(db, eff_campaign_id, claim.sha256)
        )
        label = display_label(dict(confound))
        errors.append(ValidationError(with_claim_text(refusal_error(chk, None), label)))
        infos.extend(with_claim_text(line, label) for line in chk.lines)

    for confound in claim.confounds:
        ref_par = confound.get("reference_parity", {})
        asserts_independence = claims_independence(confound)
        if not ref_par:
            # No parity block for this confound; an assertion of independence still has no
            # assessment to stand on, and no parity run is resolved for it.
            if asserts_independence:
                _refuse_without_parity_run(confound)
            continue
        if not isinstance(ref_par, Mapping):
            errors.append(
                ValidationError(
                    with_claim_text(
                        "[confounds.reference_parity] must be a table", display_label(confound)
                    )
                )
            )
            if asserts_independence:
                _refuse_without_parity_run(confound)
            continue

        parity_run_id = ref_par.get("parity_run_id", "")
        parity_record_ref = str(ref_par.get("parity_record") or "").strip()
        reference_metric = ref_par.get("reference_metric", "")
        reference_value = ref_par.get("reference_value")
        equivalence_bound = ref_par.get("equivalence_bound")
        confound_label = display_label(confound)

        def _cl(text: str, _label: str = confound_label) -> str:
            """AC-8.4: the author's label rides in a delimited claim_text field only."""
            return with_claim_text(text, _label)

        if "regime" in ref_par and ref_par["regime"] is not None:
            raw_regime = ref_par["regime"]
            if not isinstance(raw_regime, Mapping):
                errors.append(
                    ValidationError(_cl("[confounds.reference_parity.regime] must be a table"))
                )
            else:
                try:
                    canonicalize_regime(raw_regime)
                except ValueError as exc:
                    errors.append(
                        ValidationError(_cl(f"[confounds.reference_parity.regime]: {exc}"))
                    )

        if parity_run_id and parity_record_ref:
            errors.append(
                ValidationError(
                    f"[confounds.reference_parity] for '{confound_label}' cannot set both "
                    "parity_run_id and parity_record"
                )
            )
            continue

        if parity_record_ref:
            from bathos.errors import ParityStoreError
            from bathos.parity.store import (
                ParityStoreConfigError,
                ParityStoreUnavailableError,
                resolve_parity_store,
                resolve_start_dir,
            )

            ws_hint = workspace_root or (
                claim.path.parent if getattr(claim, "path", None) else None
            )
            try:
                store_res = resolve_parity_store(
                    explicit=parity_store,
                    start_dir=resolve_start_dir(ws_hint),
                )
            except (ParityStoreConfigError, ParityStoreError) as exc:
                errors.append(
                    ValidationError(f"parity store config error for '{confound_label}': {exc}")
                )
                continue

            if store_res.path is None:
                if db is not None or parity_store is not None:
                    errors.append(
                        ValidationError(
                            f"cannot verify parity_record '{parity_record_ref}' for '{confound_label}': "
                            f"no parity store configured ({store_res.source})"
                        )
                    )
                else:
                    infos.append(
                        f"skipping parity_record check for '{confound_label}' — no parity store configured"
                    )
                if asserts_independence:
                    _refuse_without_parity_run(confound)
                continue

            try:
                bundle = _resolve_parity_record_bundle(
                    parity_record_ref,
                    parity_store=store_res.path,
                    workspace_root=ws_hint,
                    catalog_dir=catalog_dir,
                )
            except (
                ValueError,
                ParityStoreConfigError,
                ParityStoreUnavailableError,
                ParityStoreError,
            ) as exc:
                errors.append(
                    ValidationError(
                        f"reference_parity parity_record invalid for '{confound_label}': {exc}"
                    )
                )
                continue

            eval_res = _parity_record_support(
                bundle,
                replays=replays,
                claim=claim,
                confound=confound,
                db=db,
                catalog_dir=catalog_dir,
                campaign_id=eff_campaign_id,
            )
            if asserts_independence:
                _refuse_without_parity_run(confound)
            if bundle.get("newer_note"):
                infos.append(bundle["newer_note"])
            if eval_res["flag_reasons"]:
                for reason in eval_res["flag_reasons"]:
                    errors.append(
                        ValidationError(
                            f"reference_parity parity_record for '{confound_label}': {reason}"
                        )
                    )
            else:
                infos.append(
                    f"reference_parity {eval_res['status']} for '{confound_label}' "
                    f"(parity_record='{parity_record_ref}')"
                )
                infos.extend(f"{parity_record_ref}: {d}" for d in eval_res.get("disclosures") or ())
            continue

        # State 1: parity_run_id empty or missing
        if not parity_run_id:
            # A present [confounds.reference_parity] block asserts a literature baseline, so
            # parity_run_id is required. Name both ways out: bind a run, or drop the block.
            errors.append(
                ValidationError(
                    _cl(
                        "baseline admissibility not established: "
                        "[confounds.reference_parity] has no parity_run_id; bind a parity run "
                        "with `bth campaign attest-parity`, or delete the reference_parity block "
                        "if this confound has no literature baseline"
                    )
                )
            )
            if asserts_independence:
                _refuse_without_parity_run(confound)
            continue

        # State 2: parity_run_id set AND db is not None
        if db is not None:
            # F-1 graded-parity-run check: query BOTH metadata (for numeric metric, legacy path)
            # AND parity_run_type column (for graded path). The column is authoritative for
            # literature_parity runs; the legacy equivalence-bound path is retained for confounds
            # that use reference_metric/equivalence_bound without a parity run type.
            lookup_status, run_row, match_count = _lookup_parity_run(db, parity_run_id)

            if lookup_status == "ambiguous":
                errors.append(
                    ValidationError(
                        f"parity run prefix '{parity_run_id}' is ambiguous ({match_count} matches)"
                    )
                )
                if asserts_independence:
                    _refuse_without_parity_run(confound)
                continue

            if run_row is None:
                # Run not compacted (not in warm DB)
                errors.append(
                    ValidationError(
                        f"parity run '{parity_run_id}' not compacted — run `bth compact` to enable baseline parity check"
                    )
                )
                if asserts_independence:
                    _refuse_without_parity_run(confound)
            else:
                resolved_run_id, run_outcome, metadata_raw, run_parity_type, _ = run_row

                from bathos.errors import HIDDEN_STATE_TO_ERROR_CODE
                from bathos.validity import resolve_validity

                cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
                v_map = resolve_validity(
                    [str(resolved_run_id)], cat_dir or workspace_root or Path.cwd(), db=db
                )
                v = v_map.get(str(resolved_run_id))
                if v and v.is_hidden:
                    err_code = HIDDEN_STATE_TO_ERROR_CODE.get(v.state, "result_hidden")
                    errors.append(
                        ValidationError(
                            f"parity run '{parity_run_id}' is hidden ({v.state}): {v.reason or ''} (code: {err_code})"
                        )
                    )

                failed_reason = lookup_run_failed_reason(db, str(resolved_run_id))
                if failed_reason:
                    errors.append(
                        ValidationError(
                            _cl(
                                f"reference_parity run {resolved_run_id} is not counted: "
                                f"{failed_reason}"
                            )
                        )
                    )
                    if asserts_independence:
                        _refuse_without_parity_run(confound)
                    continue

                meta = _parse_metadata_dict(metadata_raw)
                scope_err = _check_parity_scope_comparison_kind(meta, str(resolved_run_id))
                if scope_err is not None:
                    errors.append(
                        ValidationError(
                            _cl(f"reference_parity invalid comparison_kind: {scope_err}")
                        )
                    )
                    if asserts_independence:
                        _refuse_without_parity_run(confound)
                    continue
                pp_errs, pp_notes = _check_port_provenance_for_claim(
                    meta,
                    confound,
                    str(resolved_run_id),
                    project_root=workspace_root,
                    registered=_claim_is_registered(db, eff_campaign_id, claim.sha256),
                )
                for pp_err in pp_errs:
                    if is_cleanroom_text(pp_err):
                        errors.append(ValidationError(with_claim_text(pp_err, confound_label)))
                    else:
                        errors.append(
                            ValidationError(_cl(f"reference_parity port_provenance: {pp_err}"))
                        )
                for pp_note in pp_notes:
                    if is_cleanroom_text(pp_note):
                        infos.append(with_claim_text(pp_note, confound_label))
                    else:
                        infos.append(_cl(f"port_provenance: {pp_note}"))
                if pp_errs:
                    continue
                raw_pr = meta.get("parity_regime")
                parity_regime: dict[str, Any] | None
                if "parity_regime" in meta and raw_pr is not None:
                    if isinstance(raw_pr, Mapping):
                        parity_regime = dict(raw_pr)
                    else:
                        parity_regime = {"__invalid__": raw_pr}
                else:
                    parity_regime = None

                # GRADED PATH (F-1): if the run is a literature_parity run, use graded verdict
                # (controlled/controlled-by-protocol/uncontrolled). This fires beside the legacy path.
                if run_parity_type == "literature_parity":
                    if run_outcome in ("pass", "partial"):
                        cov_info: dict[str, Any] = {}
                        try:
                            prod_regime = resolve_production_regime(
                                confound,
                                db=db,
                                catalog_dir=cat_dir,
                                campaign_id=eff_campaign_id,
                                coverage_info=cov_info,
                            )
                            regime_ok, mismatches = check_regime_compatibility(
                                prod_regime, parity_regime
                            )
                        except ValueError as exc:
                            prod_regime = {}
                            regime_ok = False
                            mismatches = [str(exc)]
                        if cov_info.get("partial_coverage"):
                            without = cov_info.get("runs_without_regime") or []
                            warnings.append(
                                _cl(
                                    "reference_parity partial_coverage: "
                                    f"{len(without)} sibling production run(s) omit [parity.regime]"
                                )
                            )
                        if not regime_ok:
                            errors.append(
                                ValidationError(
                                    _cl(
                                        "reference_parity regime scope-differs: "
                                        f"{'; '.join(mismatches)}"
                                    )
                                )
                            )
                        else:
                            status = (
                                "controlled" if run_outcome == "pass" else "controlled-by-protocol"
                            )
                            infos.append(
                                _cl(
                                    f"reference_parity {status} "
                                    f"(parity_run_type='literature_parity', outcome='{run_outcome}')"
                                )
                            )
                    else:
                        errors.append(
                            ValidationError(
                                _cl(
                                    f"parity run '{parity_run_id}' is a literature_parity run but "
                                    f"outcome='{run_outcome}' — not controlled"
                                )
                            )
                        )
                    continue  # graded path handled; skip legacy equivalence-bound path

                # LEGACY PATH: numeric reference_metric / equivalence_bound check.
                # Only fires when parity_run_type != 'literature_parity' (non-parity or NULL).
                # Requires metadata JSON for numeric comparison.
                if metadata_raw and not meta:
                    try:
                        json.loads(metadata_raw)
                    except json.JSONDecodeError as e:
                        errors.append(
                            ValidationError(f"failed to parse run metadata for parity check: {e}")
                        )
                        continue

                # State 2b: metric missing from metadata (HARD ERROR, not swallowed by exception)
                if reference_metric not in meta:
                    errors.append(
                        ValidationError(
                            f"parity_metric key '{reference_metric}' not found in baseline run metadata — check field name"
                        )
                    )
                else:
                    # Metric found, check equivalence bound
                    try:
                        result_val = float(meta[reference_metric])
                        if abs(result_val - reference_value) < equivalence_bound:
                            cov_info_leg: dict[str, Any] = {}
                            try:
                                prod_regime_leg = resolve_production_regime(
                                    confound,
                                    db=db,
                                    catalog_dir=cat_dir,
                                    campaign_id=eff_campaign_id,
                                    coverage_info=cov_info_leg,
                                )
                                regime_ok_leg, mismatches_leg = check_regime_compatibility(
                                    prod_regime_leg, parity_regime
                                )
                            except ValueError as exc:
                                regime_ok_leg = False
                                mismatches_leg = [str(exc)]
                            if cov_info_leg.get("partial_coverage"):
                                without_leg = cov_info_leg.get("runs_without_regime") or []
                                warnings.append(
                                    _cl(
                                        "reference_parity partial_coverage: "
                                        f"{len(without_leg)} sibling production run(s) "
                                        "omit [parity.regime]"
                                    )
                                )
                            if not regime_ok_leg:
                                errors.append(
                                    ValidationError(
                                        _cl(
                                            "reference_parity regime scope-differs: "
                                            f"{'; '.join(mismatches_leg)}"
                                        )
                                    )
                                )
                            else:
                                infos.append(
                                    _cl(
                                        f"baseline parity PASS (|{result_val:.4f} - "
                                        f"{reference_value}| < {equivalence_bound})"
                                    )
                                )
                        else:
                            errors.append(
                                ValidationError(
                                    _cl(
                                        f"parity run '{parity_run_id}' does not satisfy "
                                        "equivalence bound"
                                    )
                                )
                            )
                    except (ValueError, TypeError) as e:
                        errors.append(ValidationError(f"failed to compare parity metric: {e}"))
        else:
            # State 3: parity_run_id set, db is None
            infos.append(_cl("skipping baseline parity check — no catalog connection"))
            if asserts_independence:
                _refuse_without_parity_run(confound)

    # AC-23: kill_condition_satisfiable_by_null must be declared, and if true, a union_gate
    # clause tagged positive_control=true must exist (debt #1071). Schema-enforced instead of
    # remembered -- previously this was an ad hoc clause-naming convention with zero validation.
    if claim.kill_condition_satisfiable_by_null is None:
        errors.append(
            ValidationError(
                "kill_condition_satisfiable_by_null is required (AC-23) — declare whether a "
                "null result is a live possibility this claim's kill_condition needs to rule out"
            )
        )
    elif claim.kill_condition_satisfiable_by_null:
        has_positive_control_clause = any(
            clause.get("positive_control") is True for clause in claim.union_gate_clauses
        )
        if not has_positive_control_clause:
            errors.append(
                ValidationError(
                    "kill_condition_satisfiable_by_null=true but no union_gate clause is marked "
                    "positive_control=true (AC-23) — add one proving the instrument can detect a "
                    "known-real effect via the [differential] pre-flight"
                )
            )
    # BP-2: Validate [confounds.synthetic_recovery] sub-blocks in confounds
    for confound in claim.confounds:
        synth = confound.get("synthetic_recovery", {})
        if not synth:
            # No synthetic_recovery block for this confound
            continue

        confound_label = display_label(confound)
        gate_name = synth.get("gate_name", "")
        guards = synth.get("guards", [])

        if not gate_name:
            errors.append(
                ValidationError(
                    with_claim_text(
                        "synthetic_recovery block missing required 'gate_name'", confound_label
                    )
                )
            )
            continue
        if not guards:
            errors.append(
                ValidationError(
                    with_claim_text(
                        f"synthetic_recovery block (gate '{gate_name}') "
                        "missing required 'guards' (list of guarded source paths)",
                        confound_label,
                    )
                )
            )
            continue

        if workspace_root is not None:
            from bathos.gate import gate_state

            state = gate_state(workspace_root, gate_name, guards)
            if state == "GREEN":
                infos.append(
                    with_claim_text(f"synthetic_recovery gate '{gate_name}' GREEN", confound_label)
                )
            elif state == "STALE":
                warnings.append(
                    with_claim_text(
                        f"synthetic_recovery gate '{gate_name}' STALE — "
                        "a guarded source path changed since the last recorded pass; re-stamp with "
                        "`bth gate stamp` after re-verifying",
                        confound_label,
                    )
                )
            elif state == "RED":
                warnings.append(
                    with_claim_text(
                        f"synthetic_recovery gate '{gate_name}' RED — last recorded result was a failure",
                        confound_label,
                    )
                )
            else:
                warnings.append(
                    with_claim_text(
                        f"synthetic_recovery gate '{gate_name}' UNKNOWN — "
                        "never stamped; run `bth gate stamp` after verifying the pipeline component",
                        confound_label,
                    )
                )
        else:
            infos.append(
                with_claim_text(
                    "skipping synthetic_recovery gate-state check — no workspace root",
                    confound_label,
                )
            )

    # AC-04: zero-power lint — planned_run_label where all hypothesis pairs predict identical outcome
    from collections import defaultdict

    outcomes_by_label: dict[str, set[str]] = defaultdict(set)
    count_by_label: dict[str, int] = defaultdict(int)
    for disc in claim.discriminability:
        label = disc.get("planned_run_label", "")
        outcome = disc.get("predicted_outcome", "")
        if label and outcome:
            outcomes_by_label[label].add(outcome)
            count_by_label[label] += 1
    for label, outcome_set in outcomes_by_label.items():
        # Only fire if there are >=2 discriminability entries for that label
        if count_by_label[label] >= 2 and len(outcome_set) == 1:
            warnings.append(
                f"zero discriminative power for run '{label}' — all {count_by_label[label]} "
                f"hypothesis pairs predict identical outcome '{next(iter(outcome_set))}'"
            )

    # AC-05: positive-testing-bias lint — all rows predict the same outcome
    all_outcomes = {
        disc.get("predicted_outcome", "")
        for disc in claim.discriminability
        if disc.get("predicted_outcome")
    }
    if len(claim.discriminability) >= 2 and len(all_outcomes) == 1:
        warnings.append(
            f"positive-testing bias detected — all {len(claim.discriminability)} discriminability entries predict the same outcome '{next(iter(all_outcomes))}'; no run in the matrix challenges the primary hypothesis"
        )

    # #2199: structured decision_scope validation
    if claim.decision_scope:
        if not isinstance(claim.decision_scope, dict):
            errors.append(
                ValidationError(
                    "claim.decision_scope must be a table mapping configuration axes to level lists"
                )
            )
        else:
            for axis, levels in claim.decision_scope.items():
                if not str(axis).strip():
                    errors.append(ValidationError("decision_scope axis name must not be blank"))
                elif (
                    not isinstance(levels, (list, tuple))
                    or not levels
                    or any(not str(lv).strip() for lv in levels)
                ):
                    errors.append(
                        ValidationError(
                            f"decision_scope axis '{axis}' must map to a non-empty list of level names"
                        )
                    )
            if not (claim.regime or "").strip():
                warnings.append(
                    "claim.decision_scope is declared without a prose [claim] regime description"
                )

    # #2202: surface untested/non-tested assumption status early
    for assumption in claim.assumptions:
        if not isinstance(assumption, dict) or "status" not in assumption:
            continue
        status_val = assumption.get("status")
        if not isinstance(status_val, str):
            errors.append(
                ValidationError(f"assumption '{assumption.get('id', '?')}' status must be a string")
            )
        elif status_val.strip() != "tested" and not _assumption_is_waived(assumption):
            warnings.append(
                f"assumption '{assumption.get('id', '?')}' has status={status_val!r} != 'tested' — "
                "campaign conclude will block unless tested or explicitly waived"
            )
    for inh_ua in _inherited_parity_untested_assumptions(
        claim,
        parity_store=parity_store,
        workspace_root=workspace_root,
    ):
        warnings.append(
            f"assumption '{inh_ua['id']}' inherited from parity_record '{inh_ua.get('parity_record', '')}' "
            "has status='untested' (unprobed load-bearing) — campaign conclude will block unless probed or waived"
        )

    # #3315: validate campaign formulation when attached to claim
    if claim.has_formulation or claim.formulation:
        form_res = validate_claim_formulation(claim, require=True)
        errors.extend(form_res.errors)
        warnings.extend(form_res.warnings)

    # #3097: fail closed if linked campaign runs or claim/hypotheses fall under an active epistemic blocker
    if workspace_root is not None or db is not None or catalog_dir is not None:
        from bathos.epistemic import check_epistemic_blockers_for_claim
        from bathos.errors import EpistemicError

        linked_cids: list[str] = []
        linked_mids: list[str] = []
        if eff_campaign_id:
            linked_cids.append(eff_campaign_id)
        elif db is not None and getattr(claim, "path", None):
            linked_cids.extend(
                _matching_campaign_ids_for_claim(db, claim.path, workspace_root=workspace_root)
            )
        if db is not None and linked_cids:
            with suppress(Exception):
                from bathos.campaigns import union_campaign_member_ids

                for cid in linked_cids:
                    linked_mids.extend(union_campaign_member_ids(db, cid, catalog_dir))
        try:
            check_epistemic_blockers_for_claim(
                claim_path=getattr(claim, "path", None),
                claim_obj=claim,
                campaign_id=linked_cids[0] if linked_cids else "",
                member_run_ids=linked_mids,
                workspace_root=workspace_root,
                catalog_dir=catalog_dir,
                db=db,
            )
        except EpistemicError as exc:
            errors.append(ValidationError(str(exc)))

    return ValidationResult(ok=len(errors) == 0, errors=errors, warnings=warnings, infos=infos)


def validate_claim_formulation(
    claim: ClaimFile,
    formulation: Any = None,
    *,
    require: bool = False,
) -> ValidationResult:
    """Validate campaign formulation requirements attached to a claim (#3315).

    Opt-in by default: when ``formulation`` is None, ``claim.formulation`` is absent/empty,
    and ``require`` is False, returns ``ValidationResult(ok=True)``.
    """
    payload = formulation if formulation is not None else claim.formulation
    has_payload = bool(payload) if isinstance(payload, dict) else payload is not None
    explicitly_declared = formulation is not None or claim.has_formulation
    if not has_payload:
        if not require and not explicitly_declared:
            return ValidationResult(ok=True)
        return ValidationResult(
            ok=False,
            errors=[
                ValidationError(
                    "Campaign formulation is required (#3315): declare [formulation] with "
                    "matrix, decision_tree (bounded fallbacks), and reuse_table"
                )
            ],
        )

    from bathos.campaign_formulation import validate_formulation

    known_hypotheses = [
        str(h.get("id")).strip()
        for h in claim.hypotheses
        if isinstance(h, dict) and str(h.get("id") or "").strip()
    ]
    res = validate_formulation(
        payload,
        known_hypotheses=known_hypotheses or None,
    )
    return ValidationResult(
        ok=res.ok,
        errors=[ValidationError(msg) for msg in res.errors],
        warnings=list(res.warnings),
    )


def scaffold_claim(campaign_id: str, db: duckdb.DuckDBPyConnection, workspace_root: Path) -> Path:
    """Create a claim.bth.toml template for a campaign.

    Args:
        campaign_id: Campaign ID (short or full UUID)
        db: DuckDB connection
        workspace_root: Root of project workspace

    Returns:
        Path to created claim.bth.toml file

    Raises:
        RuntimeError: If campaign not found or directory cannot be created
    """
    from bathos.authoring.render import render_claim
    from bathos.authoring.scaffolds import scaffold_claim_payload
    from bathos.campaigns import CampaignError, _resolve_campaign_id

    try:
        full_id = _resolve_campaign_id(db, campaign_id)
    except CampaignError as e:
        raise RuntimeError(f"Campaign not found: {e}") from e

    # Get campaign details
    rows = db.execute("SELECT name, hypothesis FROM campaigns WHERE id = ?", [full_id]).fetchall()
    if not rows:
        raise RuntimeError(f"Campaign {campaign_id} not found")

    campaign_name, campaign_hypothesis = rows[0]

    # Create .bth/claims directory
    claims_dir = workspace_root / ".bth" / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)

    # Build the scaffold as a structured payload and render it. Emitting the
    # document from a model rather than a hand-written f-string is what makes a
    # structural mistake (such as the [claim.discriminability] /
    # [[claim.discriminability]] table-vs-array collision that made every scaffolded
    # claim unparseable) impossible to express in the first place.
    payload = scaffold_claim_payload()
    template = render_claim(
        payload,
        header=f"Claim for campaign: {campaign_name}\nGenerated via bth claim scaffold",
        guidance=True,
    )

    claim_path = claims_dir / f"{campaign_name}.claim.toml"
    claim_path.write_text(template)

    event("claim.scaffold", campaign_id=full_id, claim_path=str(claim_path))

    return claim_path


def resolve_claim_path(path_relative: str, workspace_root: Path) -> Path:
    """Resolve a claim path and reject escapes of workspace_root."""
    root = workspace_root.resolve()
    raw = Path(path_relative)
    candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    if not candidate.is_relative_to(root):
        raise RuntimeError(
            f"Claim file must be within workspace root. Path {path_relative} escapes {workspace_root}"
        )
    return candidate


def _refuse_independence_at_registration(
    db: duckdb.DuckDBPyConnection | None,
    campaign_id: str,
    claim: ClaimFile,
    claim_path: Path,
) -> None:
    """Raise `CampaignError` when any confound asserts independence (CR-8 / D11).

    Every refusal text starts with the fixed `independence: not evidenced` line, and the
    author's label rides in a delimited `claim_text` field only.
    """
    from bathos.campaigns import CampaignError
    from bathos.parity.cleanroom_claim import (
        check_claim_without_parity_run,
        claims_independence,
        refusal_error,
        with_claim_text,
    )

    asserting = [c for c in claim.confounds if claims_independence(c)]
    if not asserting:
        return
    sha = hashlib.sha256(claim_path.read_bytes()).hexdigest()
    chk = check_claim_without_parity_run(registered=_claim_is_registered(db, campaign_id, sha))
    raise CampaignError(
        "; ".join(
            with_claim_text(refusal_error(chk, None), display_label(dict(c))) for c in asserting
        )
    )


def register_claim(
    path: Path,
    campaign_id: str,
    db: duckdb.DuckDBPyConnection,
    workspace_root: Path,
    force: bool = False,
    catalog_dir: Path | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    formulation: Any = None,
    require_formulation: bool = False,
    allow_ignored_reason: str | None = None,
) -> None:
    """Register a claim file with a campaign.

    Args:
        path: Path to claim.bth.toml (relative or absolute)
        campaign_id: Campaign ID
        db: DuckDB connection
        workspace_root: Project workspace root
        force: If True, allow re-registration and write audit event

    Raises:
        RuntimeError: If path is absolute or escapes workspace, or campaign not found

    AC-25: two write sites behind the runlog flag -- `campaign.created` (the
    recovery insert when the campaign only exists in cool JSON, e.g. created
    before cut-over) and `campaign.claim_bound` (the claim_path/claim_sha256
    UPDATE, the Union Gate tamper anchor). `workspace_root` doubles as the
    runlog `cwd` for both.
    """
    from dataclasses import asdict as _asdict

    from bathos.campaigns import CampaignError, _resolve_campaign_id, ingest_cool_campaigns
    from bathos.runlog.emit import current_mode, emit_or_legacy, unit_of_work

    abs_path = resolve_claim_path(str(path), workspace_root)
    rel_path = abs_path.relative_to(workspace_root.resolve())

    if not abs_path.exists():
        raise FileNotFoundError(f"Claim file not found at {abs_path}")

    from bathos.doctor import check_claim_path_not_ignored
    from bathos.errors import ClaimPathIgnoredError
    from bathos.git_pin import repo_root

    ignored_waiver = ""
    hit = check_claim_path_not_ignored(abs_path, workspace_root)
    if hit is not None:
        waiver_clean = (allow_ignored_reason or "").strip()
        repo = repo_root(workspace_root)
        if repo is not None:
            try:
                rel_claim = abs_path.resolve().relative_to(repo.resolve()).as_posix()
            except ValueError:
                rel_claim = str(rel_path)
        else:
            rel_claim = str(rel_path)
        if not waiver_clean:
            source_label = hit.raw_source_path or hit.source
            rule_desc = f"{source_label}:{hit.line_number}:{hit.pattern}"
            raise ClaimPathIgnoredError(
                f"Cannot register claim {rel_claim!r}: path is gitignored by {rule_desc}, "
                "which prevents committing the claim tamper anchor. Run `bth doctor --fix-ignores` "
                "(or narrow your ignore rule) or pass --allow-ignored-reason '<rationale>'."
            )
        ignored_waiver = waiver_clean

    parsed_claim = parse_claim(abs_path)

    with unit_of_work(catalog_dir):
        try:
            full_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
        except CampaignError as e:
            raise RuntimeError(f"Campaign not found: {e}") from e

        # Spec 261209 D11: a claim that asserts independence cannot be registered. Runs before any
        # write to the campaign; `force` does not bypass it.
        _refuse_independence_at_registration(db, full_id, parsed_claim, abs_path)

        if (
            formulation is not None
            or parsed_claim.has_formulation
            or parsed_claim.formulation
            or require_formulation
        ):
            form_res = validate_claim_formulation(
                parsed_claim,
                formulation=formulation,
                require=True,
            )
            if not form_res.ok:
                raise CampaignError("; ".join(e.message for e in form_res.errors))
            event("claim.formulation_validated", campaign_id=full_id, claim_path=str(rel_path))

        # Flag on: events only -- the cool->warm ingest is a legacy write (spec "Mode").
        if catalog_dir is not None and not current_mode():
            ingest_cool_campaigns(db, catalog_dir)

        # Spec 261026 D3 breakdown gate: registering a claim makes every member run cited, so each
        # must already carry a covering [breakdown]/waiver in its run-time sidecar. Members come
        # from the warm and cool tiers alike; `force` re-registers a claim but never bypasses this.
        from bathos.breakdown_gate import check_runs, fetch_member_runs, refuse_on_findings
        from bathos.campaigns import _log_mode, union_campaign_member_ids

        member_ids = union_campaign_member_ids(db, full_id, catalog_dir)
        if member_ids:
            from bathos.errors import (
                HIDDEN_STATE_TO_EXCEPTION,
                EstimandBoundaryMixedError,
                ResultHiddenError,
                ResultSuspectUnacknowledgedError,
                ResultUnverifiableUnacknowledgedError,
            )
            from bathos.index import record_acknowledgment
            from bathos.validity import resolve_validity

            validity_map = resolve_validity(
                member_ids, catalog_dir or workspace_root, db=db, workspace_root=workspace_root
            )
            for mid, v in validity_map.items():
                if v.is_hidden:
                    exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
                    raise exc_cls(
                        f"Campaign member run {mid} is hidden ({v.state}): {v.reason or ''}",
                        run_id=mid,
                        state=v.state,
                        defect_id=v.defect_id,
                        reason=v.reason,
                        replacement_id=v.replacement_id,
                    )
                if v.state == "suspect":
                    if not ack_suspect.strip():
                        raise ResultSuspectUnacknowledgedError(
                            f"Campaign member run {mid} is suspect: {v.reason or ''}. Pass --ack-suspect '<reason>' to acknowledge.",
                            run_id=mid,
                            reason=v.reason,
                        )
                    record_acknowledgment(
                        catalog_dir,
                        kind="validity.acknowledged",
                        entity_type="campaign",
                        entity_id=full_id,
                        run_ids=[mid],
                        surface="claim_register",
                        reason=ack_suspect.strip(),
                    )
                elif v.state == "unverifiable":
                    if not ack_unverifiable.strip():
                        raise ResultUnverifiableUnacknowledgedError(
                            f"Campaign member run {mid} is unverifiable: {v.reason or ''}. Pass --ack-unverifiable '<reason>' to acknowledge.",
                            run_id=mid,
                            reason=v.reason,
                        )
                    record_acknowledgment(
                        catalog_dir,
                        kind="validity.acknowledged",
                        entity_type="campaign",
                        entity_id=full_id,
                        run_ids=[mid],
                        surface="claim_register",
                        reason=ack_unverifiable.strip(),
                    )

            # Estimand Boundary Check (OD-6):
            markers_by_pkg: dict[str, set[str]] = {}
            for mid, v in validity_map.items():
                if v.estimand_marker:
                    pkg = v.estimand_marker.split(":")[0]
                    markers_by_pkg.setdefault(pkg, set()).add(v.estimand_marker)

            for pkg, markers in markers_by_pkg.items():
                if len(markers) > 1:
                    if not allow_mixed_estimand.strip():
                        raise EstimandBoundaryMixedError(
                            f"Campaign member runs span multiple estimand epochs for {pkg}: {sorted(markers)}. "
                            "Pass --allow-mixed-estimand '<reason>' to justify pooling across the boundary.",
                            epochs=sorted(markers),
                        )
                    record_acknowledgment(
                        catalog_dir,
                        kind="validity.estimand_override_recorded",
                        entity_type="campaign",
                        entity_id=full_id,
                        run_ids=member_ids,
                        surface="claim_register",
                        reason=allow_mixed_estimand.strip(),
                    )
        refuse_on_findings(
            check_runs(
                fetch_member_runs(db, member_ids, catalog_dir, log_mode=_log_mode(catalog_dir)),
                workspace_root,
                db=db,
                log_mode=_log_mode(catalog_dir),
            ),
            f"Cannot register a claim for campaign {full_id[:8]}",
        )

        # #3711: Fail closed if any active member run has an unrun/invalid scope premise sensitivity check.
        if member_ids:
            from bathos.errors import PremiseSensitivityUnrunError
            from bathos.premises import check_campaign_premise_sensitivity

            prem_res = check_campaign_premise_sensitivity(
                db, full_id, catalog_dir=catalog_dir, workspace_root=workspace_root
            )
            if not prem_res.ok:
                details = "; ".join(
                    f"run {f.run_id[:8]} premise {f.premise_id}: {f.reason}"
                    for f in prem_res.failures[:5]
                )
                if len(prem_res.failures) > 5:
                    details += f" (+{len(prem_res.failures) - 5} more)"
                raise PremiseSensitivityUnrunError(
                    f"Cannot register claim for campaign {full_id[:8]}: unresolved scope premise "
                    f"sensitivity check(s): {details}. Run the missing sensitivity check(s) or obtain "
                    "an unconditional owner_ruling before registering a confirmatory claim."
                )

            from bathos.coverage_gate import check_campaign_measure_and_estimand_gates

            me_audit = check_campaign_measure_and_estimand_gates(
                db,
                full_id,
                claim=parsed_claim,
                catalog_dir=catalog_dir,
                workspace_root=workspace_root,
            )
            me_audit.raise_for_failure()

        # #3097 downstream non-building gate: fail closed on open escalation packets,
        # unresolved undecidable_with_this_data runs, or active stopped_no_decision_change lines.
        from bathos.epistemic import check_epistemic_blockers_for_claim

        check_epistemic_blockers_for_claim(
            claim_path=abs_path,
            claim_obj=parsed_claim,
            campaign_id=full_id,
            member_run_ids=member_ids,
            workspace_root=workspace_root,
            catalog_dir=catalog_dir,
            db=db,
        )

        # Compute SHA256
        claim_content = abs_path.read_bytes()
        claim_sha256 = hashlib.sha256(claim_content).hexdigest()

        # Check if already registered
        existing = db.execute(
            "SELECT claim_sha256 FROM campaigns WHERE id = ?", [full_id]
        ).fetchall()
        if not existing:
            if catalog_dir is None:
                raise RuntimeError(f"Campaign not found in warm catalog: {full_id}")
            from bathos.campaigns import read_cool_campaigns

            cool = next((c for c in read_cool_campaigns(catalog_dir) if c.id == full_id), None)
            if cool is None:
                raise RuntimeError(f"Campaign not found in warm catalog: {full_id}")

            def _recovery_insert_legacy_write(_cool=cool) -> None:
                db.execute(
                    """
                    INSERT INTO campaigns (
                        id, project_slug, name, mode, question, hypothesis, status,
                        started_at, concluded_at, conclusion, outcome_label,
                        parent_campaign_id, stopping_threshold, negative_check
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        _cool.id,
                        _cool.project_slug,
                        _cool.name,
                        _cool.mode,
                        _cool.question,
                        _cool.hypothesis,
                        _cool.status,
                        _cool.started_at,
                        _cool.concluded_at,
                        _cool.conclusion,
                        _cool.outcome_label,
                        _cool.parent_campaign_id,
                        _cool.stopping_threshold,
                        _cool.negative_check,
                    ],
                )

            # AC-25: campaign.created (recovery insert)
            emit_or_legacy(
                kind="campaign.created",
                entity=[full_id],
                data=_asdict(cool),
                legacy_write=_recovery_insert_legacy_write,
                cwd=workspace_root,
            )
            existing = [(None,)]
        if existing and existing[0][0] is not None:
            if not force:
                raise RuntimeError(
                    f"Campaign {campaign_id[:8]} already has a registered claim. "
                    "Use --force to re-register."
                )
            # Write audit event for re-registration
            event("claim.register_force", campaign_id=full_id, claim_path=str(rel_path))

        def _claim_bound_legacy_write() -> None:
            # Update campaigns table
            db.execute(
                "UPDATE campaigns SET claim_path = ?, claim_sha256 = ? WHERE id = ?",
                [str(rel_path), claim_sha256, full_id],
            )
            stored = db.execute(
                "SELECT claim_sha256 FROM campaigns WHERE id = ?", [full_id]
            ).fetchone()
            if stored is None or stored[0] != claim_sha256:
                raise RuntimeError(
                    f"Campaign not found in warm catalog; cannot register claim: {full_id}"
                )
            if catalog_dir is not None:
                from bathos.campaigns import get_campaign, write_campaign_cool

                refreshed = get_campaign(db, full_id, catalog_dir=catalog_dir)
                if refreshed is not None:
                    write_campaign_cool(refreshed, catalog_dir)

        # AC-25: campaign.claim_bound (Union Gate tamper anchor)
        claim_bound_data: dict[str, Any] = {
            "claim_path": str(rel_path),
            "claim_sha256": claim_sha256,
        }
        if ignored_waiver:
            claim_bound_data["claim_path_ignored_waiver"] = ignored_waiver
        emit_or_legacy(
            kind="campaign.claim_bound",
            entity=[full_id],
            data=claim_bound_data,
            legacy_write=_claim_bound_legacy_write,
            cwd=workspace_root,
        )

    register_event_kwargs: dict[str, Any] = {
        "campaign_id": full_id,
        "claim_path": str(rel_path),
        "claim_sha256": claim_sha256,
    }
    if ignored_waiver:
        register_event_kwargs["claim_path_ignored_waiver"] = ignored_waiver
    event("claim.register", **register_event_kwargs)

    # BP-2: advisory-only synthetic_recovery gate check at register time. This is NOT a hard
    # block -- register has no run-history context to judge downgrade severity from -- it just
    # surfaces a not-yet-GREEN gate as early as possible, well before conclude time.
    from bathos.gate import synthetic_recovery_confound_check

    claim = parse_claim(abs_path)
    synth_result = synthetic_recovery_confound_check(claim, workspace_root)
    for confound in synth_result.get("confounds", []):
        if confound["status"] == "uncontrolled":
            print(
                f"WARNING: synthetic_recovery gate '{confound['gate_name']}' is "
                f"{confound['gate_state']} for '{confound['label']}' — this will downgrade the "
                "verdict at `bth campaign conclude` unless re-stamped GREEN with `bth gate stamp` "
                "before then."
            )


def check_sha(path_relative: str, registered_sha: str, workspace_root: Path) -> None:
    """Check that claim file SHA256 matches registered value.

    Args:
        path_relative: Relative path to claim file (from campaigns.claim_path)
        registered_sha: SHA256 registered at claim_register time
        workspace_root: Project workspace root

    Raises:
        FileNotFoundError: If claim file not found
        ValueError: If SHA256 mismatch
    """
    abs_path = resolve_claim_path(path_relative, workspace_root)
    if not abs_path.exists():
        raise FileNotFoundError(f"Claim file not found at {abs_path}")

    current_sha = hashlib.sha256(abs_path.read_bytes()).hexdigest()
    if current_sha != registered_sha:
        raise ValueError(
            "Claim file SHA256 mismatch. File has been modified since registration. "
            "Re-register with `bth claim register --force` to acknowledge the amendment."
        )


def differential_confound_check(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,
    workspace_root: Path | None = None,
    *,
    exclude_run_ids: frozenset[str] = frozenset(),
) -> dict:
    """Check positive_control union_gate clauses for live instrument-sensitivity proof (debt #1071).

    Same output shape as `parity_confound_check`: one status per relevant clause, re-derived
    from live run state at call time (not cached at register time), so a clause that was
    "controlled" when a run first covered it can go "uncontrolled" later if the dependency
    environment has since drifted -- exactly the failure mode this debt was filed after (a
    package re-pin silently invalidating every prior differential/SC result).

    A clause tagged `positive_control = true` is "controlled" iff at least one run covering
    its `hypothesis_ids` (same covering-run search `run_union_gate` uses) has BOTH:
      - `differential_status == "passed"` (its own inline [differential] pre-flight fired
        the declared invariant -- proof the instrument could detect a real effect at run time)
      - a `dependency_lock_sha256` that still matches the current `uv.lock` (not stale)
    Otherwise "uncontrolled". Clauses not tagged `positive_control` are omitted entirely.

    Args:
        db: DuckDB connection
        campaign_id: Campaign ID (full or prefix)
        claim: Parsed claim file
        workspace_root: Project workspace root for dependency-lock drift comparison; defaults
            to `resolve_workspace(Path.cwd()).fs_root`

    Returns:
        {"clauses": [{"id": str, "label": str, "status": "controlled"|"uncontrolled"}, ...]}
    """
    from bathos.checker import check_dependency_lock_drift

    if workspace_root is None:
        from bathos.workspace import resolve_workspace

        workspace_root = resolve_workspace(Path.cwd()).fs_root

    results = []
    for clause in claim.union_gate_clauses:
        if clause.get("positive_control") is not True:
            continue

        clause_id = clause.get("id", "?")
        hypothesis_ids = clause.get("hypothesis_ids", [])
        label = format_clause_ref(clause)

        runs_tbl = (
            "runs_current"
            if "runs_current"
            in [
                r[0]
                for r in db.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE table_name='runs_current'"
                ).fetchall()
            ]
            else "runs"
        )
        covered_runs = db.execute(
            f"""
            SELECT cr.run_id FROM campaign_runs cr
            JOIN {runs_tbl} r ON cr.run_id = r.id
            WHERE cr.campaign_id = ?
              AND r.claim_discriminates IS NOT NULL
            """,
            [campaign_id],
        ).fetchall()

        status = "uncontrolled"
        for (run_id,) in covered_runs:
            if run_id in exclude_run_ids:
                continue
            run_outcome = ""
            try:
                rows = db.execute(
                    f"SELECT claim_discriminates, differential_status, dependency_lock_sha256, outcome "
                    f"FROM {runs_tbl} WHERE id = ?",
                    [run_id],
                ).fetchall()
                if not rows or not rows[0][0]:
                    continue
                disc_json, differential_status, dependency_lock_sha256, run_outcome = rows[0]
            except duckdb.Error:
                rows = db.execute(
                    f"SELECT claim_discriminates, differential_status, dependency_lock_sha256 "
                    f"FROM {runs_tbl} WHERE id = ?",
                    [run_id],
                ).fetchall()
                if not rows or not rows[0][0]:
                    continue
                disc_json, differential_status, dependency_lock_sha256 = rows[0]
            if run_outcome and str(run_outcome).strip() in (
                _NON_VERDICT_OUTCOMES - {"", "unknown"}
            ):
                continue
            if lookup_run_failed_reason(db, run_id, runs_tbl):
                continue
            try:
                disc_list = json.loads(disc_json)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(disc_list, list) or not all(h in disc_list for h in hypothesis_ids):
                continue
            if differential_status != "passed":
                continue
            if check_dependency_lock_drift(dependency_lock_sha256, workspace_root):
                continue
            status = "controlled"
            break

        results.append({"id": clause_id, "label": label, "status": status})

    return {"clauses": results}


@dataclass(frozen=True)
class UnionGateResult:
    """Structured result of outcome- and class-aware union gate evaluation (WP18)."""

    verdict: str
    legacy_verdict: str
    uncovered_clauses: list[str]
    legacy_uncovered_clauses: list[str]
    covered_clauses: list[str]
    contradicted_clauses: list[str]
    clause_verdicts: dict[str, str]
    exploratory_excluded_runs: list[str]
    laundering_tripwires: list[dict[str, Any]]
    shadow_emitted: bool = False
    #: ``{"run_id", "reason"}`` for each member run that claims to discriminate but failed.
    not_counted_runs: list[dict[str, str]] = field(default_factory=list)
    #: ``{"clause_id", "run_id", "outcome", "override", "pass_labels"}`` per contradicting run.
    contradicting_runs: list[dict[str, Any]] = field(default_factory=list)


def _stored_sidecar_path(rec: Mapping[str, Any], workspace_root: Path | None) -> Path | None:
    if not rec.get("sidecar_path"):
        return None
    path = Path(rec["sidecar_path"])
    return Path(workspace_root) / path if workspace_root and not path.is_absolute() else path


def _contradiction(clause_id: str, run_id: str, rec: Mapping[str, Any]) -> dict[str, Any]:
    from bathos.sidecar import pass_direction_labels

    sidecar = rec.get("sidecar")
    override = str(rec.get("override") or "none")
    if sidecar is None:
        declaration = "unavailable"
    else:
        declaration = "recorded" if rec.get("sidecar_sha256") else "unrecorded"
    return {
        "declaration": declaration,
        "clause_id": clause_id,
        "run_id": run_id,
        "outcome": rec["outcome"],
        "override": "" if override == "none" else override,
        "pass_labels": sorted(pass_direction_labels(sidecar)) if sidecar else [],
    }


def describe_contradiction(item: Mapping[str, Any], clause: str) -> str:
    """One line naming the run behind a contradicted clause, and what to do if its label is wrong."""
    text = (
        f"{clause} is contradicted by run {item['run_id'][:8]}: outcome {item['outcome']!r} "
        "is not a pass label"
    )
    if item["override"]:
        text += f" (set by a post-mortem verdict_override={item['override']!r})"
    if item["declaration"] == "unavailable":
        return text + ". Its sidecar declaration is not available, so the label rules decide."
    text += " of its sidecar"
    if not item["override"]:
        if item["declaration"] == "unrecorded":
            return text + ". The run recorded no sidecar sha256, so the file as it is now decides."
        return text + ". The sidecar it ran with decides; later edits to the file do not count."
    if not item["pass_labels"]:
        return text + ". Its sidecar declares no pass label, so this run cannot support the clause."
    return (
        f"{text}. If the run supports the clause, set verdict_override to one of "
        f"{item['pass_labels']} in its post-mortem, run `bth postmortem validate <file>` and "
        "`bth compact`, then conclude again."
    )


_EXPLICIT_FAILURE_OUTCOMES = frozenset(
    {"fail", "failed", "marginal", "rejected", "no-go", "unstable"}
)


def _parse_disc_list(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    return None


def _table_columns(db: duckdb.DuckDBPyConnection, table_name: str) -> set[str]:
    try:
        return {str(r[0]) for r in db.execute(f"DESCRIBE {table_name}").fetchall()}
    except Exception:
        return set()


def _fetch_member_run_records(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    runs_tbl: str,
    cat_dir: Path | None,
) -> dict[str, dict[str, Any]]:
    """Collect member run records (warm + cool/log-mode) for union gate evaluation."""
    from bathos.campaigns import union_campaign_member_ids

    cols = _table_columns(db, runs_tbl)
    want_cols = [
        c
        for c in (
            "id",
            "claim_discriminates",
            "status",
            "outcome",
            "epistemic_class",
            "script_sha256",
            "sidecar_path",
            "sidecar_sha256",
            "timestamp",
            "exit_code",
            "postmortem_verdict_override",
        )
        if not cols or c in cols
    ]
    if "id" not in want_cols:
        want_cols.insert(0, "id")
    if "claim_discriminates" not in want_cols:
        want_cols.append("claim_discriminates")

    select_sql = ", ".join(f"r.{c}" for c in want_cols)
    records: dict[str, dict[str, Any]] = {}
    seen_in_raw_runs: set[str] = set()
    try:
        for (rid,) in db.execute(
            "SELECT r.id FROM campaign_runs cr JOIN runs r ON cr.run_id = r.id WHERE cr.campaign_id = ?",
            [campaign_id],
        ).fetchall():
            seen_in_raw_runs.add(str(rid))
    except Exception as exc:
        logger.debug("Could not scan raw runs for campaign %s: %s", campaign_id, exc)

    def _pack_row(col_names: list[str], row: tuple[Any, ...]) -> dict[str, Any]:
        d = dict(zip(col_names, row, strict=True))
        return {
            "id": str(d.get("id") or ""),
            "claim_discriminates": _parse_disc_list(d.get("claim_discriminates")),
            "status": str(d.get("status") or "").strip(),
            "outcome": str(d.get("outcome") or "").strip(),
            "epistemic_class": str(d.get("epistemic_class") or "").strip(),
            "script_sha256": str(d.get("script_sha256") or "").strip(),
            "sidecar_path": str(d.get("sidecar_path") or "").strip(),
            "sidecar_sha256": str(d.get("sidecar_sha256") or "").strip(),
            "timestamp": d.get("timestamp"),
            "exit_code": d.get("exit_code"),
            "override": d.get("postmortem_verdict_override"),
        }

    try:
        warm_rows = db.execute(
            f"""
            SELECT {select_sql} FROM campaign_runs cr
            JOIN {runs_tbl} r ON cr.run_id = r.id
            WHERE cr.campaign_id = ?
              AND r.claim_discriminates IS NOT NULL
            """,
            [campaign_id],
        ).fetchall()
        for row in warm_rows:
            rec = _pack_row(want_cols, row)
            if rec["id"] and rec["claim_discriminates"] is not None:
                records[rec["id"]] = rec
    except Exception:
        try:
            for rid, disc_raw in db.execute(
                f"""
                SELECT r.id, r.claim_discriminates FROM campaign_runs cr
                JOIN {runs_tbl} r ON cr.run_id = r.id
                WHERE cr.campaign_id = ?
                  AND r.claim_discriminates IS NOT NULL
                """,
                [campaign_id],
            ).fetchall():
                disc = _parse_disc_list(disc_raw)
                if disc is not None:
                    records[str(rid)] = {
                        "id": str(rid),
                        "claim_discriminates": disc,
                        "status": "",
                        "outcome": "",
                        "epistemic_class": "",
                        "script_sha256": "",
                        "sidecar_path": "",
                        "sidecar_sha256": "",
                        "timestamp": None,
                    }
        except Exception as exc:
            logger.debug(
                "Fallback campaign_runs discriminates query failed for %s: %s", campaign_id, exc
            )

    member_ids = union_campaign_member_ids(db, campaign_id, cat_dir)
    missing = [mid for mid in member_ids if mid not in records]
    if missing:
        cool_by_id: dict[str, Any] = {}
        for mid in missing:
            if mid in seen_in_raw_runs:
                continue
            found_warm = False
            try:
                rows = db.execute(
                    f"SELECT {', '.join(want_cols)} FROM {runs_tbl} WHERE id = ?",
                    [mid],
                ).fetchall()
                if rows:
                    rec = _pack_row(want_cols, rows[0])
                    if rec["claim_discriminates"] is not None:
                        records[mid] = rec
                    found_warm = True
            except Exception as exc:
                logger.debug("Warm lookup failed for member run %s: %s", mid, exc)
            if not found_warm and cat_dir is not None:
                if not cool_by_id:
                    try:
                        from bathos.catalog import read_runs

                        cool_by_id = {r.id: r for r in read_runs(cat_dir)}
                    except Exception:
                        cool_by_id = {}
                r = cool_by_id.get(mid)
                if r is not None:
                    disc = _parse_disc_list(getattr(r, "claim_discriminates", None))
                    if disc is not None:
                        records[mid] = {
                            "id": str(r.id),
                            "claim_discriminates": disc,
                            "status": str(getattr(r, "status", "") or "").strip(),
                            "outcome": str(getattr(r, "outcome", "") or "").strip(),
                            "epistemic_class": str(getattr(r, "epistemic_class", "") or "").strip(),
                            "script_sha256": str(getattr(r, "script_sha256", "") or "").strip(),
                            "sidecar_path": str(getattr(r, "sidecar_path", "") or "").strip(),
                            "sidecar_sha256": str(getattr(r, "sidecar_sha256", "") or "").strip(),
                            "timestamp": getattr(r, "timestamp", None),
                            "exit_code": getattr(r, "exit_code", None),
                            "override": getattr(r, "postmortem_verdict_override", None),
                        }
    return records


def _rec_ran_cleanly(rec: Mapping[str, Any]) -> bool:
    """True for a member run that completed and did not record a non-zero exit code."""
    return (
        rec.get("status") == "completed"
        and run_failed_reason(rec.get("status"), rec.get("exit_code")) is None
    )


def _is_run_failure_verdict(
    outcome: str,
    sidecar: Any | None,
    *,
    declaration_recorded: bool = False,
    changed_path: str | Path | None = None,
) -> bool:
    """Return True if *outcome* represents a failure verdict (§7.1).

    The pass-direction rule decides, so a ``fail`` branch counts whether or not it declares
    ``is_residual``.
    """
    from bathos.sidecar import (
        NEUTRAL_OUTCOME_LABELS,
        changed_file_refuses,
        is_pass_direction_name,
        pass_direction_labels,
    )

    out = str(outcome or "").strip()
    if not out or out in NEUTRAL_OUTCOME_LABELS:
        return False
    if sidecar is not None and getattr(sidecar, "outcomes", None):
        return out not in pass_direction_labels(sidecar)
    if declaration_recorded and sidecar is None:
        return not is_pass_direction_name(out) or bool(
            changed_path and changed_file_refuses(changed_path, out)
        )
    return out.lower() in _EXPLICIT_FAILURE_OUTCOMES


def _detect_gate_laundering_tripwires(
    db: duckdb.DuckDBPyConnection,
    member_records: dict[str, dict[str, Any]],
    *,
    workspace_root: Path | None,
    cat_dir: Path | None,
) -> list[dict[str, Any]]:
    """Gate-time C3 laundering check: match confirmatory runs against prior exploratory runs by script_sha256 / outcomes."""
    from bathos.sidecar import canonical_outcomes_signature

    runs_tbl = _runs_table_name(db)
    cols = _table_columns(db, runs_tbl)

    exp_runs: list[dict[str, Any]] = []
    if not cols or "epistemic_class" in cols:
        exp_cols = [
            c
            for c in ("id", "script_sha256", "sidecar_path", "sidecar_sha256", "timestamp")
            if not cols or c in cols
        ]
        try:
            for row in db.execute(
                f"SELECT {', '.join(exp_cols)} FROM {runs_tbl} WHERE epistemic_class = 'exploratory'"
            ).fetchall():
                d = dict(zip(exp_cols, row, strict=True))
                exp_runs.append(
                    {
                        "id": str(d.get("id") or ""),
                        "script_sha256": str(d.get("script_sha256") or "").strip(),
                        "sidecar_path": str(d.get("sidecar_path") or "").strip(),
                        "sidecar_sha256": str(d.get("sidecar_sha256") or "").strip(),
                        "timestamp": d.get("timestamp"),
                    }
                )
        except Exception as exc:
            logger.debug("Warm exploratory runs query failed: %s", exc)

    if cat_dir is not None:
        seen_exp = {r["id"] for r in exp_runs}
        try:
            from bathos.catalog import read_runs

            for r in read_runs(cat_dir):
                if getattr(r, "epistemic_class", None) == "exploratory" and r.id not in seen_exp:
                    exp_runs.append(
                        {
                            "id": str(r.id),
                            "script_sha256": str(getattr(r, "script_sha256", "") or "").strip(),
                            "sidecar_path": str(getattr(r, "sidecar_path", "") or "").strip(),
                            "sidecar_sha256": str(getattr(r, "sidecar_sha256", "") or "").strip(),
                            "timestamp": getattr(r, "timestamp", None),
                        }
                    )
                    seen_exp.add(r.id)
        except Exception as exc:
            logger.debug("Cool exploratory runs read failed: %s", exc)

    if not exp_runs:
        return []

    exp_by_sha: dict[str, list[dict[str, Any]]] = {}
    exp_by_outcomes: dict[str, list[dict[str, Any]]] = {}
    for er in exp_runs:
        if er["script_sha256"]:
            exp_by_sha.setdefault(er["script_sha256"], []).append(er)
        if er["sidecar_path"] or er["sidecar_sha256"]:
            try:
                sc = _resolve_member_sidecar(
                    db,
                    run_id=er["id"],
                    sidecar_path=er["sidecar_path"],
                    sidecar_sha256=er["sidecar_sha256"],
                    workspace_root=workspace_root,
                    catalog_dir=cat_dir,
                )
                if sc is not None and sc.outcomes:
                    sig = canonical_outcomes_signature(sc.outcomes)
                    if sig:
                        exp_by_outcomes.setdefault(sig, []).append(er)
            except Exception as exc:
                logger.debug(
                    "Could not resolve exploratory member sidecar for %s: %s", er["id"], exc
                )

    if not exp_by_sha and not exp_by_outcomes:
        return []

    def _is_prior(exp_rec: dict[str, Any], conf_rec: dict[str, Any]) -> bool:
        if exp_rec["id"] == conf_rec["id"]:
            return False
        t_exp = exp_rec.get("timestamp")
        t_conf = conf_rec.get("timestamp")
        if t_exp is not None and t_conf is not None:
            try:
                return str(t_exp) <= str(t_conf)
            except Exception:
                return True
        return True

    tripwires: list[dict[str, Any]] = []
    for rid, rec in member_records.items():
        if rec["epistemic_class"] == "exploratory":
            continue
        sc = rec.get("sidecar")
        if sc is None and (rec["sidecar_path"] or rec["sidecar_sha256"]):
            try:
                sc = _resolve_member_sidecar(
                    db,
                    run_id=rid,
                    sidecar_path=rec["sidecar_path"],
                    sidecar_sha256=rec["sidecar_sha256"],
                    workspace_root=workspace_root,
                    catalog_dir=cat_dir,
                )
                rec["sidecar"] = sc
            except Exception:
                sc = None

        is_confirmatory = rec["epistemic_class"] == "confirmatory"
        if not is_confirmatory and sc is not None:
            from bathos.sidecar import resolve_epistemic_class

            if resolve_epistemic_class(sc, stem_has_prior_runs=False) == "confirmatory":
                is_confirmatory = True
        if not is_confirmatory:
            continue
        if sc is not None and (sc.holdout is not None or sc.derived_from_observation):
            continue

        reasons: list[str] = []
        matched_exp: dict[str, Any] | None = None
        sha = rec["script_sha256"]
        if sha and sha in exp_by_sha:
            for cand in exp_by_sha[sha]:
                if _is_prior(cand, rec):
                    matched_exp = cand
                    reasons.append("script_sha256")
                    break
        if sc is not None and sc.outcomes:
            sig = canonical_outcomes_signature(sc.outcomes)
            if sig and sig in exp_by_outcomes:
                for cand in exp_by_outcomes[sig]:
                    if _is_prior(cand, rec):
                        if matched_exp is None:
                            matched_exp = cand
                        reasons.append("canonicalized [outcomes]")
                        break

        if matched_exp is not None:
            tripwires.append(
                {
                    "run_id": rid,
                    "prior_exploratory_run_id": matched_exp["id"],
                    "script_sha256": sha,
                    "reasons": reasons,
                    "detail": (
                        f"confirmatory run {rid[:8]} matches prior exploratory run "
                        f"{matched_exp['id'][:8]} ({', '.join(reasons)}) without [holdout] "
                        "or derived_from_observation"
                    ),
                }
            )

    return tripwires


def run_union_gate_detailed(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,
    workspace_root: Path | None = None,
    *,
    catalog_dir: Path | None = None,
    shadow_log_dir: Path | str | None = None,
    raise_on_laundering: bool = False,
) -> UnionGateResult:
    """Run the outcome- and class-aware union gate (§7.1, §7.2, C3 tripwire, D7 shadow)."""
    from bathos.coverage_gate import check_campaign_measure_and_estimand_gates
    from bathos.parity.gate_ladder import emit_gate_shadow_verdict
    from bathos.premises import check_campaign_premise_sensitivity

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    prem_res = check_campaign_premise_sensitivity(
        db, campaign_id, catalog_dir=cat_dir, workspace_root=workspace_root
    )
    me_audit = check_campaign_measure_and_estimand_gates(
        db,
        campaign_id,
        claim=claim,
        catalog_dir=cat_dir,
        workspace_root=workspace_root,
    )
    disqualified_ids = frozenset(prem_res.disqualified_run_ids) | frozenset(
        me_audit.disqualified_run_ids
    )

    runs_tbl = _runs_table_name(db)
    member_records = _fetch_member_run_records(db, campaign_id, runs_tbl, cat_dir)
    non_verdict_explicit = _NON_VERDICT_OUTCOMES

    # Pre-resolve sidecars for failure-label & laundering evaluation when paths/SHAs exist.
    for rid, rec in member_records.items():
        if rec["sidecar_path"] or rec["sidecar_sha256"]:
            try:
                rec["sidecar"] = _resolve_member_sidecar(
                    db,
                    run_id=rid,
                    sidecar_path=rec["sidecar_path"],
                    sidecar_sha256=rec["sidecar_sha256"],
                    workspace_root=workspace_root,
                    catalog_dir=cat_dir,
                )
            except Exception:
                rec["sidecar"] = None
        else:
            rec["sidecar"] = None

    laundering_tripwires = _detect_gate_laundering_tripwires(
        db,
        member_records,
        workspace_root=workspace_root,
        cat_dir=cat_dir,
    )
    laundered_ids = frozenset(hit["run_id"] for hit in laundering_tripwires)

    # Legacy disc_by_run (pre-WP18 behavior: ignores outcome='fail', epistemic_class='exploratory', laundering)
    disc_by_run_legacy: dict[str, list[str]] = {
        rid: rec["claim_discriminates"]
        for rid, rec in member_records.items()
        if rec["claim_discriminates"] is not None
        and rec["outcome"] not in non_verdict_explicit
        and _rec_ran_cleanly(rec)
    }

    legacy_uncovered: list[str] = []
    legacy_pos_status: dict[str, str] | None = None
    for clause in claim.union_gate_clauses:
        clause_id = clause.get("id", "?")
        hypothesis_ids = clause.get("hypothesis_ids", [])
        if clause.get("positive_control") is True:
            if legacy_pos_status is None:
                legacy_pos_status = {
                    c["id"]: c["status"]
                    for c in differential_confound_check(
                        db,
                        campaign_id,
                        claim,
                        workspace_root,
                        exclude_run_ids=disqualified_ids,
                    )["clauses"]
                }
            if legacy_pos_status.get(clause_id) != "controlled":
                legacy_uncovered.append(clause_id)
            continue
        if not any(
            rid not in disqualified_ids and all(h_id in dlist for h_id in hypothesis_ids)
            for rid, dlist in disc_by_run_legacy.items()
        ):
            legacy_uncovered.append(clause_id)
    legacy_verdict = "covered" if not legacy_uncovered else "confounded"

    # WP18 outcome- and class-aware evaluation (§7.1 + §7.2 + gate-time laundering tripwire)
    uncovered_clauses: list[str] = []
    covered_clauses: list[str] = []
    contradicted_clauses: list[str] = []
    contradicting_runs: list[dict[str, Any]] = []
    clause_verdicts: dict[str, str] = {}
    exploratory_excluded_runs: list[str] = []
    exploratory_excluded_seen: set[str] = set()

    for clause in claim.union_gate_clauses:
        clause_id = clause.get("id", "?")
        hypothesis_ids = clause.get("hypothesis_ids", [])
        clause_is_exploratory = (
            clause.get("epistemic_class") == "exploratory" or clause.get("mode") == "exploration"
        )

        if clause.get("positive_control") is True:
            extra_excl = set(disqualified_ids) | set(laundered_ids)
            pos_contradicted = False
            for rid, rec in member_records.items():
                if rid in disqualified_ids or rid in laundered_ids:
                    continue
                dlist = rec["claim_discriminates"] or []
                if not all(h_id in dlist for h_id in hypothesis_ids):
                    continue
                if not _rec_ran_cleanly(rec):
                    extra_excl.add(rid)
                    continue
                if not clause_is_exploratory and rec["epistemic_class"] != "confirmatory":
                    extra_excl.add(rid)
                    if (
                        rec["epistemic_class"] == "exploratory"
                        and rid not in exploratory_excluded_seen
                    ):
                        exploratory_excluded_seen.add(rid)
                        exploratory_excluded_runs.append(rid)
                    continue
                if rec["outcome"] in non_verdict_explicit:
                    extra_excl.add(rid)
                    continue
                if _is_run_failure_verdict(
                    rec["outcome"],
                    rec.get("sidecar"),
                    declaration_recorded=bool(rec["sidecar_sha256"]),
                    changed_path=_stored_sidecar_path(rec, workspace_root),
                ):
                    extra_excl.add(rid)
                    pos_contradicted = True
                    contradicting_runs.append(_contradiction(clause_id, rid, rec))
            clause_pos_status = {
                c["id"]: c["status"]
                for c in differential_confound_check(
                    db,
                    campaign_id,
                    claim,
                    workspace_root,
                    exclude_run_ids=frozenset(extra_excl),
                )["clauses"]
            }
            if pos_contradicted:
                contradicted_clauses.append(clause_id)
                uncovered_clauses.append(clause_id)
                clause_verdicts[clause_id] = "contradicted"
            elif clause_pos_status.get(clause_id) != "controlled":
                uncovered_clauses.append(clause_id)
                clause_verdicts[clause_id] = "uncovered"
            else:
                covered_clauses.append(clause_id)
                clause_verdicts[clause_id] = "covered"
            continue

        has_valid_cover = False
        has_contradiction = False
        for rid, rec in member_records.items():
            if rid in disqualified_ids or rid in laundered_ids:
                continue
            dlist = rec["claim_discriminates"] or []
            if not all(h_id in dlist for h_id in hypothesis_ids):
                continue
            if not _rec_ran_cleanly(rec):
                continue
            if not clause_is_exploratory and rec["epistemic_class"] != "confirmatory":
                if rec["epistemic_class"] == "exploratory" and rid not in exploratory_excluded_seen:
                    exploratory_excluded_seen.add(rid)
                    exploratory_excluded_runs.append(rid)
                continue
            if rec["outcome"] in non_verdict_explicit:
                continue
            if _is_run_failure_verdict(
                    rec["outcome"],
                    rec.get("sidecar"),
                    declaration_recorded=bool(rec["sidecar_sha256"]),
                    changed_path=_stored_sidecar_path(rec, workspace_root),
                ):
                has_contradiction = True
                contradicting_runs.append(_contradiction(clause_id, rid, rec))
                continue
            has_valid_cover = True

        if has_contradiction:
            contradicted_clauses.append(clause_id)
            uncovered_clauses.append(clause_id)
            clause_verdicts[clause_id] = "contradicted"
        elif has_valid_cover:
            covered_clauses.append(clause_id)
            clause_verdicts[clause_id] = "covered"
        else:
            uncovered_clauses.append(clause_id)
            clause_verdicts[clause_id] = "uncovered"

    verdict = "covered" if not uncovered_clauses else "confounded"

    shadow_emitted = False
    try:
        shadow_emitted = emit_gate_shadow_verdict(
            feature="claim.union_gate",
            subject_key=f"campaign:{campaign_id}",
            verdict={
                "legacy_verdict": legacy_verdict,
                "new_verdict": verdict,
                "legacy_uncovered_clauses": legacy_uncovered,
                "uncovered_clauses": uncovered_clauses,
                "covered_clauses": covered_clauses,
                "contradicted_clauses": contradicted_clauses,
                "clause_verdicts": clause_verdicts,
                "exploratory_excluded_runs": exploratory_excluded_runs,
                "laundering_tripwires": laundering_tripwires,
            },
            stage="shadow",
            inputs_sha256=getattr(claim, "sha256", "") or "",
            log_dir=shadow_log_dir,
            legacy_verdict=legacy_verdict,
            new_verdict=verdict,
            contradicted_count=len(contradicted_clauses),
            exploratory_excluded_count=len(exploratory_excluded_runs),
            laundering_tripwire_count=len(laundering_tripwires),
        )
    except Exception:
        shadow_emitted = False

    if raise_on_laundering and laundering_tripwires:
        raise LaunderingTripwireError(
            "; ".join(hit["detail"] for hit in laundering_tripwires),
            tripwires=laundering_tripwires,
        )

    not_counted_runs = []
    for rid, rec in member_records.items():
        reason = run_failed_reason(rec.get("status"), rec.get("exit_code"), rec.get("override"))
        if reason and rec["claim_discriminates"]:
            not_counted_runs.append({"run_id": rid, "reason": reason})

    return UnionGateResult(
        not_counted_runs=sorted(not_counted_runs, key=lambda item: item["run_id"]),
        verdict=verdict,
        legacy_verdict=legacy_verdict,
        uncovered_clauses=uncovered_clauses,
        legacy_uncovered_clauses=legacy_uncovered,
        covered_clauses=covered_clauses,
        contradicted_clauses=contradicted_clauses,
        contradicting_runs=sorted(contradicting_runs, key=lambda i: (i["clause_id"], i["run_id"])),
        clause_verdicts=clause_verdicts,
        exploratory_excluded_runs=exploratory_excluded_runs,
        laundering_tripwires=laundering_tripwires,
        shadow_emitted=shadow_emitted,
    )


def run_union_gate(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,
    workspace_root: Path | None = None,
    *,
    catalog_dir: Path | None = None,
    shadow_log_dir: Path | str | None = None,
    raise_on_laundering: bool = False,
) -> tuple[str, list[str]]:
    """Run the union gate check for a campaign.

    Args:
        db: DuckDB connection
        campaign_id: Campaign ID
        claim: Parsed claim file
        workspace_root: Project workspace root, threaded to `differential_confound_check`
            for clauses tagged `positive_control` (debt #1071); defaults to cwd-resolved
            workspace when omitted.
        catalog_dir: Optional catalog directory for cool/log-mode membership and
            scope premise sensitivity checks (#3711).
        shadow_log_dir: Optional shadow telemetry log dir (WP17/D7).
        raise_on_laundering: If True, raise :class:`LaunderingTripwireError` when a
            confirmatory run matches a prior exploratory run without holdout.

    Returns:
        Tuple of (verdict, uncovered_clause_ids) where verdict is 'covered' or 'confounded'
        and uncovered_clause_ids is a list of clause IDs that have no covering runs
        (including contradicted clauses).
    """
    res = run_union_gate_detailed(
        db,
        campaign_id,
        claim,
        workspace_root=workspace_root,
        catalog_dir=catalog_dir,
        shadow_log_dir=shadow_log_dir,
        raise_on_laundering=raise_on_laundering,
    )
    return (res.verdict, res.uncovered_clauses)


def attest_parity(
    campaign_id: str,
    parity_run_id: str = "",
    db: duckdb.DuckDBPyConnection | None = None,
    workspace_root: Path | None = None,
    *,
    parity_record: str = "",
    parity_store: Path | str | None = None,
    catalog_dir: Path | None = None,
) -> list[str]:
    """Bind a parity run or parity record to a campaign's claim and re-anchor the claim SHA (atomic).

    AC-25: the claim_sha256 UPDATE is a `campaign.claim_bound` write site behind
    the runlog flag (`workspace_root` doubles as the runlog `cwd`). The
    file-rollback branch below (a DB-update or event-append failure after the
    file was already renamed) emits a NEW `campaign.claim_bound` event carrying
    the reverted (original) sha256 when the flag is on -- events are
    append-only, so the prior event is never deleted, only superseded by a
    later one for the same entity (latest wins, per the spec's "Fold rules").

    AC-11, AC-12, AC-13, AC-21: Validates that the cited run is a real passing
    parity run (outcome='pass' or 'partial', metadata.parity_run_type='literature_parity'),
    or (WP51) that the cited ``parity_record="<record_id>@<sha12>"`` exists, matches
    the declaration sha12, is graded, non-exploratory, not AMENDED/C11-failing, not stale,
    and has passing leading badge clauses; binds its ID into the claim's
    [confounds.reference_parity] block, and updates the DB SHA atomically via
    temp-write → fsync → os.replace → DB-update-last.

    ATOMICITY & RECOVERY CONTRACT (AC-21, R2):
    - Write new content to temp file, fsync, os.replace (atomic on POSIX).
    - Compute new SHA and UPDATE DB last.
    - On DB-update failure: ROLL BACK the file to original content (best-effort true rollback).
    - Reconcile-on-entry backstop: if file SHA != DB SHA at entry, log warning and proceed
      (a prior crash that even rollback didn't catch is recovered by re-running attest_parity).
    After recovery, file and DB are always consistent at either the OLD state or the NEW state,
    never diverged.

    Args:
        campaign_id: Campaign ID (short or full UUID)
        parity_run_id: Run ID of the parity run to bind (empty when using parity_record)
        db: DuckDB connection
        workspace_root: Project workspace root
        parity_record: Optional ``<record_id>@<sha12>`` parity record reference (WP51)
        parity_store: Optional explicit parity store path (WP51)
        catalog_dir: Optional catalog directory path

    Returns:
        What the cited parity record says it does not show, for the person who attests

    Raises:
        ValueError: If run/record not found, invalid, ungraded, exploratory, amended, stale, or failing
        RuntimeError: If claim file not found or campaign not found
    """
    from bathos.runlog.emit import unit_of_work

    if db is None or workspace_root is None:
        raise ValueError("db and workspace_root are required for attest_parity")
    with unit_of_work(catalog_dir):
        return _attest_parity_impl(
            campaign_id,
            parity_run_id,
            db,
            workspace_root,
            parity_record=parity_record,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
        )


def _attest_parity_impl(
    campaign_id: str,
    parity_run_id: str,
    db: duckdb.DuckDBPyConnection,
    workspace_root: Path,
    *,
    parity_record: str = "",
    parity_store: Path | str | None = None,
    catalog_dir: Path | None = None,
) -> list[str]:
    import logging
    import os
    import tempfile

    from bathos.campaigns import CampaignError, _resolve_campaign_id
    from bathos.runlog.emit import current_mode, emit_event, emit_or_legacy

    logger = logging.getLogger(__name__)

    clean_run_id = str(parity_run_id or "").strip()
    clean_record_ref = str(parity_record or "").strip()
    if clean_run_id and clean_record_ref:
        raise ValueError("Specify either parity_run_id or parity_record, not both")
    if not clean_run_id and not clean_record_ref:
        raise ValueError("Either parity_run_id or parity_record is required")

    try:
        full_id = _resolve_campaign_id(db, campaign_id)
    except CampaignError as e:
        raise RuntimeError(f"Campaign not found: {e}") from e

    # Get campaign's claim path and current DB SHA
    rows = db.execute(
        "SELECT claim_path, claim_sha256 FROM campaigns WHERE id = ?", [full_id]
    ).fetchall()
    if not rows or rows[0][0] is None:
        raise RuntimeError(f"Campaign {campaign_id} has no registered claim")

    claim_path_rel = rows[0][0]
    stored_db_sha = rows[0][1]
    abs_claim_path = resolve_claim_path(claim_path_rel, workspace_root)

    if not abs_claim_path.exists():
        raise FileNotFoundError(f"Claim file not found at {abs_claim_path}")

    # RECONCILE-ON-ENTRY BACKSTOP: if file SHA != DB SHA, log warning and proceed
    # (evidence of a prior crash; re-running attest_parity recovers it)
    original_content = abs_claim_path.read_bytes()
    original_content_str = original_content.decode("utf-8")
    file_sha_at_entry = hashlib.sha256(original_content).hexdigest()
    if file_sha_at_entry != stored_db_sha:
        logger.warning(
            f"Reconciling claim SHA after prior interrupted attestation for campaign {full_id}: "
            f"file SHA {file_sha_at_entry} != DB SHA {stored_db_sha}. "
            f"Proceeding with attest_parity, which will re-anchor the DB SHA."
        )

    claim = parse_claim(abs_claim_path)
    parity_confounds = [
        c for c in claim.confounds if isinstance(c, Mapping) and "reference_parity" in c
    ]
    if not parity_confounds:
        raise ValueError(
            f"Campaign {campaign_id}'s claim has no [confounds.reference_parity] block"
        )

    def _ref_parity_map(confound: Mapping[str, Any]) -> Mapping[str, Any]:
        ref_parity = confound.get("reference_parity")
        return ref_parity if isinstance(ref_parity, Mapping) else {}

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    disclosures: list[str] = []

    if clean_record_ref:
        unbound_confounds = [
            c
            for c in parity_confounds
            if isinstance(c.get("reference_parity"), Mapping)
            and not _ref_parity_map(c).get("parity_record")
            and not _ref_parity_map(c).get("parity_run_id")
        ]
        target_confound = (
            unbound_confounds[0] if len(unbound_confounds) == 1 else parity_confounds[0]
        )
        bundle = _resolve_parity_record_bundle(
            clean_record_ref,
            parity_store=parity_store,
            workspace_root=workspace_root,
            catalog_dir=cat_dir,
        )
        eval_res = _parity_record_support(
            bundle,
            replays={},
            claim=claim,
            confound=target_confound,
            db=db,
            catalog_dir=cat_dir,
            campaign_id=full_id,
        )
        if eval_res["refusal_reasons"]:
            raise ValueError("; ".join(eval_res["refusal_reasons"]))
        if eval_res["flag_reasons"]:
            raise ValueError("; ".join(eval_res["flag_reasons"]))
        disclosures = list(eval_res.get("disclosures") or ())
    else:
        # AC-12: Validate that parity_run_id is a real passing parity run
        lookup_status, run_row, match_count = _lookup_parity_run(db, clean_run_id)
        if lookup_status == "ambiguous":
            raise ValueError(
                f"Ambiguous parity run ID prefix '{clean_run_id}' matches {match_count} runs"
            )
        if run_row is None:
            raise ValueError(f"Parity run '{clean_run_id}' not found in catalog")

        resolved_run_id, outcome, metadata_json, parity_run_type_col, _ = run_row

        from bathos.errors import HIDDEN_STATE_TO_EXCEPTION, ResultHiddenError
        from bathos.validity import resolve_validity

        v_map = resolve_validity(
            [str(resolved_run_id)], cat_dir or workspace_root or Path.cwd(), db=db
        )
        v = v_map.get(str(resolved_run_id))
        if v and v.is_hidden:
            exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
            raise exc_cls(
                f"Parity run '{resolved_run_id}' is hidden ({v.state}): {v.reason or ''}",
                run_id=str(resolved_run_id),
                state=v.state,
                defect_id=v.defect_id,
                reason=v.reason,
                replacement_id=v.replacement_id,
            )

        failed_reason = lookup_run_failed_reason(db, str(resolved_run_id))
        if failed_reason:
            raise ValueError(f"Parity run '{clean_run_id}' is not evidence: {failed_reason}")

        # Validate outcome is pass or partial
        if outcome not in ("pass", "partial"):
            raise ValueError(
                f"Parity run '{clean_run_id}' has outcome='{outcome}', expected 'pass' or 'partial'"
            )

        # Step 6a: Use parity_run_type column instead of metadata JSON
        # The column is now authoritative; metadata JSON is kept for readability
        parity_type = parity_run_type_col
        if not parity_type:
            raise ValueError(
                f"Run '{clean_run_id}' metadata missing 'parity_run_type' key. "
                "Ensure run was executed with parity_run_type set."
            )

        if parity_type != "literature_parity":
            raise ValueError(
                f"Run '{clean_run_id}' has parity_run_type='{parity_type}', "
                "expected 'literature_parity'"
            )

        unbound_confounds = [
            c
            for c in parity_confounds
            if isinstance(c.get("reference_parity"), Mapping)
            and not _ref_parity_map(c).get("parity_run_id")
            and not _ref_parity_map(c).get("parity_record")
        ]
        target_confound = (
            unbound_confounds[0] if len(unbound_confounds) == 1 else parity_confounds[0]
        )

        meta_dict = _parse_metadata_dict(metadata_json)
        scope_err = _check_parity_scope_comparison_kind(meta_dict, str(resolved_run_id))
        if scope_err is not None:
            raise ValueError(scope_err)
        pp_errs, _pp_notes = _check_port_provenance_for_claim(
            meta_dict,
            target_confound,
            str(resolved_run_id),
            project_root=workspace_root,
            registered=_claim_is_registered(db, full_id, file_sha_at_entry),
        )
        if pp_errs:
            raise ValueError("; ".join(pp_errs))
        raw_pr = meta_dict.get("parity_regime")
        parity_regime: dict[str, Any] | None = None
        if "parity_regime" in meta_dict and raw_pr is not None:
            parity_regime = dict(raw_pr) if isinstance(raw_pr, Mapping) else {"__invalid__": raw_pr}

        try:
            prod_regime = resolve_production_regime(
                target_confound,
                db=db,
                catalog_dir=cat_dir,
                campaign_id=full_id,
            )
            regime_ok, mismatches = check_regime_compatibility(prod_regime, parity_regime)
        except ValueError as exc:
            regime_ok = False
            mismatches = [str(exc)]

        if not regime_ok:
            raise ValueError(
                f"Parity run '{resolved_run_id}' has regime mismatch (scope-differs) for "
                f"campaign {full_id[:8]}: {'; '.join(mismatches)}"
            )

    # R2: Atomic write-then-rename pattern with best-effort rollback on DB failure
    # Write to temp file in same directory (ensure same filesystem for atomic rename)
    temp_dir = abs_claim_path.parent
    with tempfile.NamedTemporaryFile(
        mode="w", dir=temp_dir, suffix=".tmp", delete=False, encoding="utf-8"
    ) as tmp_f:
        temp_path = Path(tmp_f.name)
        if clean_record_ref:
            unbound_rec = original_content_str.count(_EMPTY_PARITY_RECORD)
            unbound_run = original_content_str.count(_EMPTY_PARITY_RUN_ID)
            if unbound_rec + unbound_run > 1:
                raise ValueError(
                    f"Claim file has {unbound_rec + unbound_run} unbound "
                    "'parity_record = \"\"' / 'parity_run_id = \"\"' fields; "
                    "attest_parity cannot determine which [confounds.reference_parity] block "
                    f"to bind to '{clean_record_ref}'."
                )
            if unbound_rec == 1:
                if len(unbound_confounds) > 1:
                    raise ValueError(
                        f"Claim file has {len(unbound_confounds)} unbound [confounds.reference_parity] "
                        f"blocks; attest_parity cannot determine which block to bind to '{clean_record_ref}'."
                    )
                updated_content = original_content_str.replace(
                    _EMPTY_PARITY_RECORD, f'parity_record = "{clean_record_ref}"'
                )
            elif unbound_run == 1:
                if len(unbound_confounds) > 1:
                    raise ValueError(
                        f"Claim file has {len(unbound_confounds)} unbound [confounds.reference_parity] "
                        f"blocks; attest_parity cannot determine which block to bind to '{clean_record_ref}'."
                    )
                updated_content = original_content_str.replace(
                    _EMPTY_PARITY_RUN_ID, f'parity_record = "{clean_record_ref}"'
                )
            else:
                raise ValueError(
                    "parity_record / parity_run_id already set or TOML format mismatch — "
                    "the claim file does not contain an empty 'parity_record = \"\"' or "
                    "'parity_run_id = \"\"' line."
                )
        else:
            # Bind the single unbound parity_run_id. str.replace() is unbounded by
            # default, so a claim carrying two empty parity_run_id fields would bind
            # BOTH to this run -- silently attributing a parity attestation to a
            # confound it was never run against. Refuse rather than guess which one
            # was meant.
            unbound_rec = original_content_str.count(_EMPTY_PARITY_RECORD)
            unbound = original_content_str.count(_EMPTY_PARITY_RUN_ID)
            if unbound + unbound_rec > 1:
                raise ValueError(
                    f"Claim file has {unbound + unbound_rec} unbound "
                    "'parity_run_id = \"\"' / 'parity_record = \"\"' fields; "
                    "attest_parity cannot determine which [confounds.reference_parity] block "
                    "to bind to run "
                    f"'{clean_run_id}'. Fill in the fields you are not attesting "
                    "here, leaving exactly one empty, then re-run."
                )
            if unbound == 0:
                raise ValueError(
                    "parity_run_id already set or TOML format mismatch — use force to re-attest. "
                    "The claim file does not contain the expected 'parity_run_id = \"\"' line."
                )
            if len(unbound_confounds) > 1:
                raise ValueError(
                    f"Claim file has {len(unbound_confounds)} unbound [confounds.reference_parity] "
                    f"blocks; attest_parity cannot determine which block to bind to run '{clean_run_id}'."
                )
            updated_content = original_content_str.replace(
                _EMPTY_PARITY_RUN_ID, f'parity_run_id = "{clean_run_id}"'
            )

        tmp_f.write(updated_content)
        tmp_f.flush()
        os.fsync(tmp_f.fileno())

    try:
        # Atomic rename (this is atomic on POSIX systems)
        os.replace(temp_path, abs_claim_path)

        # Now compute the new SHA256
        new_content = abs_claim_path.read_bytes()
        new_sha256 = hashlib.sha256(new_content).hexdigest()

        # DB update LAST (after file is safely renamed). AC-25: behind the runlog
        # flag this is a `campaign.claim_bound` event instead of the UPDATE.
        #
        # AC-17 finding (real divergence, fixed here -- not a BC): unlike
        # register_claim's own `_claim_bound_legacy_write` (above), this closure
        # used to update ONLY the live `db` connection and never called
        # `write_campaign_cool`, so the new claim_sha256 was never durable to the
        # cool-tier campaign JSON. It survived an ordinary incremental `compact()`
        # (which never touches existing warm rows), but a `compact(catalog_dir,
        # force_rebuild=True)` -- the AC-17 spec's own "canonical legacy state"
        # recipe, and a real recovery path production already exposes -- deletes
        # `bathos.db` and rebuilds `campaigns` purely from cool JSON
        # (`ingest_cool_campaigns`/`read_cool_campaigns`), silently reverting
        # claim_sha256 to whatever register_claim (or nothing) last wrote there.
        # Mirrors register_claim's existing pattern exactly.
        def _claim_bound_legacy_write() -> None:
            db.execute("UPDATE campaigns SET claim_sha256 = ? WHERE id = ?", [new_sha256, full_id])
            if catalog_dir is not None:
                from bathos.campaigns import get_campaign, write_campaign_cool

                refreshed = get_campaign(db, full_id, catalog_dir=catalog_dir)
                if refreshed is not None:
                    write_campaign_cool(refreshed, catalog_dir)

        try:
            emit_or_legacy(
                kind="campaign.claim_bound",
                entity=[full_id],
                data={"claim_path": claim_path_rel, "claim_sha256": new_sha256},
                legacy_write=_claim_bound_legacy_write,
                cwd=workspace_root,
            )

            event(
                "claim.attest_parity",
                campaign_id=full_id,
                parity_run_id=clean_run_id or None,
                parity_record=clean_record_ref or None,
                claim_sha256=new_sha256,
            )
        except Exception as db_error:
            # DB update (or, flag-on, the event append) failed AFTER file was
            # already renamed.
            # BEST-EFFORT TRUE ROLLBACK: restore the file to original content,
            # so file and DB/log are consistent at the OLD state again.
            logger.error(
                f"DB update failed for campaign {full_id}; rolling back file to original state. "
                f"Error: {db_error}"
            )
            with tempfile.NamedTemporaryFile(
                mode="w", dir=temp_dir, suffix=".tmp", delete=False, encoding="utf-8"
            ) as rollback_f:
                rollback_path = Path(rollback_f.name)
                rollback_f.write(original_content_str)
                rollback_f.flush()
                os.fsync(rollback_f.fileno())

            try:
                os.replace(rollback_path, abs_claim_path)
                logger.info(
                    f"File successfully rolled back to original state. "
                    f"File and DB are now consistent at the original SHA {file_sha_at_entry}."
                )
                # AC-25: the rollback itself is a NEW campaign.claim_bound event
                # carrying the reverted (original) sha256, not a deletion of
                # whatever event was just emitted above -- events are
                # append-only; the fold's clock-skew-sensitive tie-break (latest
                # `campaign.claim_bound` wins) makes this one authoritative.
                if current_mode():
                    emit_event(
                        kind="campaign.claim_bound",
                        entity=[full_id],
                        data={"claim_path": claim_path_rel, "claim_sha256": file_sha_at_entry},
                        cwd=workspace_root,
                    )
            except Exception as rollback_error:
                logger.critical(
                    f"Rollback itself failed! File may be in inconsistent state. "
                    f"Manual recovery required. Original error: {db_error}, Rollback error: {rollback_error}"
                )
                with suppress(Exception):
                    rollback_path.unlink()
            # Re-raise the original DB error
            raise

    except Exception:
        # Clean up temp file if it still exists (e.g., if os.replace failed)
        if temp_path.exists():
            with suppress(Exception):
                temp_path.unlink()
        raise
    return disclosures


def parity_confound_check(
    claim_path: Path,
    db: duckdb.DuckDBPyConnection | None = None,
    *,
    campaign_id: str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | None = None,
    replays: dict[tuple[str, ...], str] | None = None,
) -> dict:
    """Check confounds with reference_parity blocks and infer their status from live runs.

    For each confound with a [confounds.reference_parity] block carrying a parity_run_id,
    queries the run's outcome, parity_run_type, output SHA drift (AC-20), validity state,
    and regime compatibility (#3831) to infer:
    - 'controlled' if outcome='pass' and parity_run_type='literature_parity' and regime compatible
    - 'controlled-by-protocol' if outcome='partial' and parity_run_type='literature_parity' and regime compatible
    - 'uncontrolled' if parity_run_id is empty, run not found/hidden/ambiguous, output SHA drifted, or regime differs

    Args:
        claim_path: Path to claim.bth.toml
        db: Optional DuckDB connection (if None, all parity confounds marked 'uncontrolled')
        campaign_id: Optional campaign ID for production-run regime aggregation
        catalog_dir: The command's catalog; read from *db* when not given
        replays: Pass one dict for several claims in one command, so each record replays once

    Returns:
        Dict with 'confounds' key containing list of confound dicts with 'status',
        'regime_status', and 'regime_mismatches'
    """
    from bathos.workspace import resolve_workspace

    claim = parse_claim(claim_path)
    result_confounds = []

    ws_root: Path | None = None
    with suppress(Exception):
        ws_root = resolve_workspace(claim_path.parent).fs_root
    cat_dir = _infer_catalog_dir(db, catalog_dir, ws_root)
    replays = {} if replays is None else replays

    eff_campaign_id: str | None = None
    if campaign_id:
        if db is not None:
            try:
                from bathos.campaigns import _resolve_campaign_id

                eff_campaign_id = _resolve_campaign_id(db, campaign_id, catalog_dir=cat_dir)
            except Exception:
                eff_campaign_id = campaign_id
        else:
            eff_campaign_id = campaign_id
    elif db is not None:
        eff_campaign_id = _infer_campaign_id_for_claim(db, claim_path, workspace_root=ws_root)

    from bathos.parity.cleanroom_claim import (
        check_claim_without_parity_run,
        claims_independence,
        refusal_error,
    )

    for confound in claim.confounds:
        ref_par = confound.get("reference_parity", {})
        if not isinstance(ref_par, Mapping):
            ref_par = {}  # validate_claim reports the malformed block; it never crashes here
        if not ref_par:
            # No parity block: nothing to report as a baseline, but an assertion of independence
            # has no assessment to stand on and is reported as refused.
            if claims_independence(confound):
                no_run = check_claim_without_parity_run(
                    registered=_claim_is_registered(db, eff_campaign_id, claim.sha256)
                )
                result_confounds.append(
                    {
                        "id": confound.get("id", "unknown"),
                        "label": display_label(confound),
                        "status": "uncontrolled",
                        "regime_status": "not_declared",
                        "regime_mismatches": [],
                        "port_provenance_errors": [refusal_error(no_run, None)],
                        "clean_room_lines": list(no_run.lines),
                    }
                )
            continue

        pp_checked = False
        confound_info: dict[str, Any] = {
            "id": confound.get("id", "unknown"),
            "label": display_label(confound),
            "status": "uncontrolled",  # default
            "regime_status": "not_declared",
            "regime_mismatches": [],
        }

        parity_run_id = str(ref_par.get("parity_run_id") or "").strip()
        parity_record_ref = str(ref_par.get("parity_record") or "").strip()

        if parity_run_id and parity_record_ref:
            confound_info["status"] = "uncontrolled"
            confound_info["flagged"] = True
            confound_info["flag_reasons"] = [
                "cannot set both parity_run_id and parity_record in [confounds.reference_parity]"
            ]
        elif parity_record_ref:
            confound_info["parity_record"] = parity_record_ref
            try:
                bundle = _resolve_parity_record_bundle(
                    parity_record_ref,
                    parity_store=parity_store,
                    workspace_root=ws_root or claim_path.parent,
                    catalog_dir=cat_dir,
                )
                eval_res = _parity_record_support(
                    bundle,
                    replays=replays,
                    claim=claim,
                    confound=confound,
                    db=db,
                    catalog_dir=cat_dir,
                    campaign_id=eff_campaign_id,
                )
                confound_info["status"] = eval_res["status"]
                confound_info["flagged"] = eval_res["flagged"]
                confound_info["flag_reasons"] = eval_res["flag_reasons"]
                confound_info["regime_status"] = eval_res["regime_status"]
                confound_info["regime_mismatches"] = eval_res["regime_mismatches"]
                confound_info["decision_scope_uncovered"] = eval_res["decision_scope_uncovered"]
                confound_info["untested_assumptions"] = eval_res["untested_assumptions"]
                confound_info["clause_results"] = eval_res["clause_results"]
                confound_info["is_stale"] = eval_res["is_stale"]
                if eval_res.get("disclosures"):
                    confound_info["disclosures"] = eval_res["disclosures"]
                if eval_res["stale_reasons"]:
                    confound_info["stale_reasons"] = eval_res["stale_reasons"]
            except Exception as exc:
                confound_info["status"] = "uncontrolled"
                confound_info["flagged"] = True
                confound_info["flag_reasons"] = [str(exc)]
        elif not parity_run_id:
            # Empty parity_run_id and parity_record
            confound_info["status"] = "uncontrolled"
        elif db is not None:
            lookup_status, run_row, match_count = _lookup_parity_run(
                db, parity_run_id, include_output_metadata=True
            )

            if lookup_status == "ambiguous":
                confound_info["status"] = "uncontrolled"
                confound_info["regime_mismatches"] = [
                    f"ambiguous parity_run_id prefix {parity_run_id!r} ({match_count} matches)"
                ]
            elif run_row is None:
                # Run not found
                confound_info["status"] = "uncontrolled"
            else:
                (
                    resolved_run_id,
                    outcome,
                    metadata_json,
                    parity_run_type_col,
                    output_metadata_json,
                ) = run_row

                is_hidden = False
                with suppress(Exception):
                    from bathos.validity import resolve_validity

                    v_map = resolve_validity(
                        [str(resolved_run_id)],
                        cat_dir or ws_root or Path.cwd(),
                        db=db,
                    )
                    v = v_map.get(str(resolved_run_id))
                    if v and v.is_hidden:
                        is_hidden = True

                # Use the parity_run_type COLUMN as authoritative — it survives cool→warm
                # compaction. The metadata JSON path is unreliable (NULL after compact).
                parity_type = parity_run_type_col or ""

                # Infer status from outcome and parity_type
                failed_reason = lookup_run_failed_reason(db, str(resolved_run_id))
                if failed_reason:
                    confound_info["status"] = "uncontrolled"
                    confound_info["flagged"] = True
                    confound_info["flag_reasons"] = [
                        f"parity run {resolved_run_id} is not counted: {failed_reason}"
                    ]
                elif not is_hidden and parity_type == "literature_parity":
                    if outcome == "pass":
                        confound_info["status"] = "controlled"
                    elif outcome == "partial":
                        confound_info["status"] = "controlled-by-protocol"
                    else:
                        confound_info["status"] = "uncontrolled"
                else:
                    confound_info["status"] = "uncontrolled"

                # AC-20: downgrade controlled parity when verdict artifacts drift on disk
                if confound_info["status"] in ("controlled", "controlled-by-protocol"):
                    from bathos.checker import output_metadata_has_sha_drift

                    if output_metadata_has_sha_drift(
                        output_metadata_json,
                        worktree_root=ws_root,
                        run_id=str(resolved_run_id),
                        catalog_dir=cat_dir,
                    ):
                        confound_info["status"] = "uncontrolled"

                # #3831 & #2322 & #2314: Parity scope + port_provenance + regime compatibility check
                meta_dict = _parse_metadata_dict(metadata_json)
                scope_err = _check_parity_scope_comparison_kind(meta_dict, str(resolved_run_id))
                pp_checked = True
                pp_errs, pp_notes = _check_port_provenance_for_claim(
                    meta_dict,
                    confound,
                    str(resolved_run_id),
                    project_root=ws_root,
                    registered=_claim_is_registered(db, eff_campaign_id, claim.sha256),
                )
                if isinstance(meta_dict.get("port_provenance"), Mapping):
                    confound_info["port_provenance"] = dict(meta_dict["port_provenance"])
                if pp_notes:
                    confound_info["independence_note"] = pp_notes[0]
                    if len(pp_notes) > 1:
                        confound_info["clean_room_lines"] = list(pp_notes[1:])
                if pp_errs:
                    confound_info["port_provenance_errors"] = pp_errs
                raw_pr = meta_dict.get("parity_regime")
                parity_regime: dict[str, Any] | None = None
                if "parity_regime" in meta_dict and raw_pr is not None:
                    parity_regime = (
                        dict(raw_pr) if isinstance(raw_pr, Mapping) else {"__invalid__": raw_pr}
                    )

                cov_info: dict[str, Any] = {}
                try:
                    prod_regime = resolve_production_regime(
                        confound,
                        db=db,
                        catalog_dir=cat_dir,
                        campaign_id=eff_campaign_id,
                        coverage_info=cov_info,
                    )
                    active_prod = _active_regime_axes(canonicalize_regime(prod_regime))
                    regime_ok, mismatches = check_regime_compatibility(prod_regime, parity_regime)
                except ValueError as exc:
                    active_prod = {"__error__": True}
                    regime_ok = False
                    mismatches = [str(exc)]

                partial_notes: list[str] = []
                if scope_err is not None:
                    confound_info["status"] = "uncontrolled"
                    partial_notes.append(scope_err)
                if pp_errs:
                    confound_info["status"] = "uncontrolled"
                    partial_notes.extend(pp_errs)
                if cov_info.get("partial_coverage"):
                    confound_info["partial_coverage"] = True
                    runs_with = cov_info.get("runs_with_regime") or []
                    runs_without = cov_info.get("runs_without_regime") or []
                    partial_notes.append(
                        f"partial_coverage: {len(runs_without)} sibling production run(s) omit "
                        f"[parity.regime] alongside {len(runs_with)} run(s) declaring it"
                    )

                if not regime_ok:
                    confound_info["regime_status"] = "scope-differs"
                    confound_info["regime_mismatches"] = [*mismatches, *partial_notes]
                    if confound_info["status"] in ("controlled", "controlled-by-protocol"):
                        confound_info["status"] = "uncontrolled"
                else:
                    confound_info["regime_status"] = (
                        "not_declared" if (not active_prod and not parity_regime) else "compatible"
                    )
                    confound_info["regime_mismatches"] = partial_notes
        else:
            # DB is None, mark as uncontrolled
            confound_info["status"] = "uncontrolled"

        if not pp_checked and claims_independence(confound):
            # No cited run was checked (no run id, no catalog, run not found): still refused.
            no_run = check_claim_without_parity_run(
                registered=_claim_is_registered(db, eff_campaign_id, claim.sha256)
            )
            confound_info["port_provenance_errors"] = [refusal_error(no_run, None)]
            confound_info["clean_room_lines"] = list(no_run.lines)

        result_confounds.append(confound_info)

    return {"confounds": result_confounds}


def _infer_catalog_dir(db, catalog_dir: Path | None, workspace_root) -> Path | None:
    """Resolve catalog_dir explicitly, from a file-backed DuckDB connection, or BTH_CATALOG_DIR."""
    if catalog_dir is not None:
        return Path(catalog_dir)
    if db is not None:
        try:
            for _seq, _name, db_file in db.execute("PRAGMA database_list").fetchall():
                if db_file and db_file != ":memory:":
                    return Path(db_file).parent
        except Exception as exc:
            logger.debug("Could not infer catalog_dir from PRAGMA database_list: %s", exc)
    env_cat = os.environ.get("BTH_CATALOG_DIR")
    if env_cat:
        return Path(env_cat)
    if workspace_root is not None:
        from bathos.config import find_project_config, load_project_config

        cfg = find_project_config(Path(workspace_root))
        if cfg is not None:
            with suppress(Exception):
                return load_project_config(cfg).catalog_dir
    return None


def _resolve_member_sidecar(
    db,
    *,
    run_id: str,
    sidecar_path: str,
    sidecar_sha256: str,
    workspace_root,
    catalog_dir: Path | None,
):
    """Resolve a run's Sidecar via workspace-relative path, frozen snapshot, or SHA-matched suffix."""
    from bathos.sidecar import (
        parse_sidecar,
        resolve_sidecar_for_run,
        warn_declaration_unavailable,
    )

    candidate: str | Path | None = sidecar_path or None
    if sidecar_path:
        p = Path(sidecar_path)
        if workspace_root and not p.is_absolute():
            candidate = Path(workspace_root) / p

    sc = resolve_sidecar_for_run(
        candidate,
        catalog_dir=catalog_dir,
        sidecar_sha256=sidecar_sha256,
        run_id=run_id,
        db=db,
        warn=False,  # other places are searched below
    )
    if sc is not None:
        if not sidecar_sha256 and sidecar_path:
            warn_declaration_unavailable(run_id, catalog_dir)
        return sc

    # Legacy cluster runs recorded an absolute remote path (debt #2225). When no frozen
    # snapshot is present and sha256 is known, locate the matching relative suffix under workspace_root.
    if sidecar_path and workspace_root and sidecar_sha256:
        p = Path(sidecar_path)
        if p.is_absolute():
            ws_root = Path(workspace_root)
            for idx in range(1, len(p.parts)):
                rel_cand = ws_root.joinpath(*p.parts[idx:])
                if (
                    rel_cand.is_file()
                    and hashlib.sha256(rel_cand.read_bytes()).hexdigest() == sidecar_sha256
                ):
                    return parse_sidecar(rel_cand)

    if sidecar_sha256:
        from bathos.query import resolve_local_sidecar_path
        from bathos.schema import Run

        inferred_cat = _infer_catalog_dir(db, catalog_dir, workspace_root)
        local_sc = resolve_local_sidecar_path(
            Run(
                id=run_id,
                project_slug="",
                command="",
                argv=[],
                git_hash="",
                git_branch="",
                git_dirty=False,
                sidecar_path=sidecar_path,
                sidecar_sha256=sidecar_sha256,
            ),
            catalog_dir=inferred_cat,
            worktree_root=workspace_root,
        )
        if local_sc is not None:
            return parse_sidecar(local_sc)
    if sidecar_path or sidecar_sha256:
        warn_declaration_unavailable(run_id, catalog_dir)
    return None


def review_coverage_check(
    db, campaign_id: str, claim, workspace_root=None, catalog_dir=None
) -> dict:
    """Review Coverage Gate (build-order step 3).

    Walks the claim's hypotheses and confounds and requires each to be covered by at least one
    *substantive* `[review]` entry — literature or implementation — whose `bears_on` names it,
    drawn from the sidecars of the campaign's member runs.

    "Substantive" is `sidecar.covering_id`, which is the C1 tier bar plus the `bears_on`
    binding. Reusing it is load-bearing: this gate previously counted any entry carrying a
    `bears_on` and inspected no other field, so a `[[review.literature]]` entry consisting of
    nothing but `bears_on = "H1"` marked H1 covered and let a confirmation campaign conclude.
    Authoring empty placeholders was therefore a way to satisfy the gate outright. The standard
    lives in `sidecar.py` beside `review_tier` so there is one definition, not two that drift.

    Returns ``{"verdict": "covered"|"uncovered"|"empty_slate", "uncovered": [...],
    "covered": [...], "entries_seen": int, "sidecars_read": int, "sidecars_unreadable": int}``.

    Binary by construction — there is no threshold to calibrate. §7 gated this step behind
    observing real `[review]` data specifically so a *numeric* gate would not be guessed; a
    covered/not-covered gate has no such parameter, so building it now introduces no
    uncalibrated constant.

    An EMPTY slate returns ``empty_slate``, never ``covered``. §4: "A campaign in a gated mode
    whose claim declares zero hypotheses and zero confounds satisfies 'each is covered'
    trivially. The gate must treat an empty required-set as uncovered/error, not covered."

    `sidecars_unreadable` is reported rather than swallowed: a sidecar that could not be parsed
    is not evidence of absent review, and a caller must be able to tell the two apart.
    """
    from bathos.sidecar import covering_id

    required: list[tuple[str, str]] = []
    for h in claim.hypotheses:
        if isinstance(h, dict) and h.get("id"):
            required.append(("hypothesis", h["id"]))
    for c in claim.confounds:
        if isinstance(c, dict) and c.get("id"):
            required.append(("confound", c["id"]))

    if not required:
        return {
            "verdict": "empty_slate",
            "uncovered": [],
            "covered": [],
            "entries_seen": 0,
            "sidecars_read": 0,
            "sidecars_unreadable": 0,
        }

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    try:
        rows = db.execute(
            "SELECT r.id, r.sidecar_path, r.sidecar_sha256 FROM runs r "
            "JOIN campaign_runs cr ON r.id = cr.run_id "
            "WHERE cr.campaign_id = ? AND ("
            "(r.sidecar_path IS NOT NULL AND r.sidecar_path != '') "
            "OR (r.sidecar_sha256 IS NOT NULL AND r.sidecar_sha256 != '')"
            ")",
            [campaign_id],
        ).fetchall()
    except Exception:
        rows = [
            (rid, sp, "")
            for rid, sp in db.execute(
                "SELECT r.id, r.sidecar_path FROM runs r "
                "JOIN campaign_runs cr ON r.id = cr.run_id "
                "WHERE cr.campaign_id = ? AND r.sidecar_path IS NOT NULL AND r.sidecar_path != ''",
                [campaign_id],
            ).fetchall()
        ]

    seen_ids: set[str] = set()
    resolved_keys: set[tuple[str, str]] = set()
    entries_seen = 0
    read = 0
    unreadable = 0

    for run_id, sidecar_path, sidecar_sha256 in rows:
        sp_str = sidecar_path or ""
        sha_str = sidecar_sha256 or ""
        dedup_key = (sp_str, sha_str)
        if sp_str and dedup_key in resolved_keys:
            continue
        try:
            sc = _resolve_member_sidecar(
                db,
                run_id=run_id or "",
                sidecar_path=sp_str,
                sidecar_sha256=sha_str,
                workspace_root=workspace_root,
                catalog_dir=cat_dir,
            )
        except Exception:
            unreadable += 1
            continue
        if sc is None:
            unreadable += 1
            continue
        if sp_str:
            resolved_keys.add(dedup_key)
        read += 1
        if sc.review is None:
            continue
        for entry in list(sc.review.literature) + list(sc.review.implementation):
            entries_seen += 1
            if covered_id := covering_id(entry):
                seen_ids.add(covered_id)

    covered = [f"{kind}:{rid}" for kind, rid in required if rid in seen_ids]
    uncovered = [f"{kind}:{rid}" for kind, rid in required if rid not in seen_ids]

    return {
        "verdict": "covered" if not uncovered else "uncovered",
        "uncovered": uncovered,
        "covered": covered,
        "entries_seen": entries_seen,
        "sidecars_read": read,
        "sidecars_unreadable": unreadable,
    }


_NON_VERDICT_OUTCOMES = (
    frozenset({"", "unknown", "observed", "error", "invalid_measurement", "invariant_fail"})
    | EPISTEMIC_OUTCOME_LABELS
)


def _is_null_or_misspec_hypothesis(hypothesis_id: str) -> bool:
    low = hypothesis_id.lower()
    return "null" in low or "misspec" in low


def _extract_run_labels(
    *,
    outcome: str = "",
    sidecar_path: str = "",
    command: str = "",
    argv: object = None,
    tags: object = None,
    metadata: object = None,
) -> set[str]:
    """Collect candidate run labels matching `planned_run_label` (#2220)."""
    labels: set[str] = set()
    if outcome:
        labels.add(outcome)

    if sidecar_path:
        name = Path(str(sidecar_path).replace("\\", "/")).name
        stem = name[: -len(".bth.toml")] if name.endswith(".bth.toml") else Path(name).stem
        if stem:
            labels.add(stem)

    if isinstance(metadata, str) and metadata.strip():
        try:
            metadata = json.loads(metadata)
        except (json.JSONDecodeError, TypeError):
            metadata = None
    if isinstance(metadata, dict):
        for key in ("planned_run_label", "run_label", "script_stem"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                labels.add(val.strip())

    if isinstance(tags, str) and tags.strip():
        try:
            tags = json.loads(tags)
        except (json.JSONDecodeError, TypeError):
            tags = [tags]
    if isinstance(tags, (list, tuple)):
        for tag in tags:
            if not isinstance(tag, str):
                continue
            t = tag.strip()
            if not t:
                continue
            labels.add(t)
            for prefix in ("planned_run_label:", "run_label:", "planned_run:"):
                if t.startswith(prefix):
                    stripped = t[len(prefix) :].strip()
                    if stripped:
                        labels.add(stripped)

    tokens: list[str] = []
    if isinstance(argv, str) and argv.strip():
        try:
            argv = json.loads(argv)
        except (json.JSONDecodeError, TypeError):
            argv = None
    if isinstance(argv, (list, tuple)):
        tokens = [str(x) for x in argv if x]
    elif command:
        tokens = str(command).split()
    for tok in tokens:
        if tok.startswith("-"):
            continue
        norm = tok.replace("\\", "/")
        if norm.endswith(".py"):
            stem = Path(norm).stem
            if stem:
                labels.add(stem)
            break

    return labels


def citation_contradicted(
    claim,
    bears_on: str,
    observed_label: str,
    *,
    run_labels: Iterable[str] | None = None,
    pass_labels: Iterable[str] | None = None,
) -> str:
    """§8b objection 2's truth table: does an observed outcome contradict a `supports` citation?

    Returns one of:

    - ``"contradicted"`` — a discriminability row for `observed_label` (or a matching run label
      via ``run_labels``) predicts the hypothesis named by `bears_on` is *disfavoured*. The
      citation said the prior work supports it; the run says otherwise. This is what opens a
      `citation_contradicted` obligation.
    - ``"consistent"`` — a row covers the label and does not disfavour the hypothesis.
    - ``"indeterminate"`` — **no discriminability row covers the observed label**, so nothing
      can be concluded either way.

    Supports both discriminability encodings (#2220):
    1. Legacy outcome-indexed rows where ``planned_run_label`` names an outcome (``"fail"``)
       and ``predicted_outcome`` names a hypothesis id (``"H2"``).
    2. Run-indexed rows where ``planned_run_label`` names a planned run (script stem, tag, or
       ``run_label``) and ``predicted_outcome`` names either a hypothesis id or an expected
       outcome label (e.g. ``"pass"`` / ``"fail"``).
    """
    if not bears_on or (not observed_label and not run_labels):
        return "indeterminate"

    candidate_labels = {lbl for lbl in (observed_label, *(run_labels or ())) if lbl}
    if not candidate_labels:
        return "indeterminate"

    rows = [
        d
        for d in (claim.discriminability or [])
        if isinstance(d, dict) and d.get("planned_run_label") in candidate_labels
    ]
    if not rows:
        return "indeterminate"

    pass_set = set(pass_labels) if pass_labels is not None else {"pass"}
    pass_set.add("pass")

    covers = False
    for row in rows:
        a, b = row.get("hypothesis_a"), row.get("hypothesis_b")
        if bears_on not in (a, b):
            continue
        predicted = str(row.get("predicted_outcome", "") or "").strip()
        if not predicted or predicted.startswith("??"):
            continue
        # Encoding 1: predicted_outcome directly names the favoured hypothesis id.
        if predicted in (a, b):
            covers = True
            if predicted != bears_on:
                return "contradicted"
            continue

        # Encoding 2: predicted_outcome names an outcome label (e.g. "pass" vs "fail").
        if observed_label in _NON_VERDICT_OUTCOMES:
            continue
        covers = True
        if observed_label == predicted:
            continue
        pred_is_pass = predicted in pass_set
        obs_is_pass = observed_label in pass_set
        if pred_is_pass != obs_is_pass:
            is_null = _is_null_or_misspec_hypothesis(bears_on)
            # A primary hypothesis expects pass-direction outcomes when predicted='pass';
            # a null/misspec hypothesis is contradicted when predicted='fail' yet observed='pass'.
            if (not is_null and pred_is_pass and not obs_is_pass) or (
                is_null and not pred_is_pass and obs_is_pass
            ):
                return "contradicted"

    return "consistent" if covers else "indeterminate"


def _finished_without_override(db, run_id: str) -> bool:
    """True when the run finished and no post-mortem ``verdict_override`` rewrote its outcome."""
    if lookup_run_failed_reason(db, run_id):
        return False
    try:
        row = db.execute(
            "SELECT postmortem_verdict_override FROM runs WHERE id = ?", [run_id]
        ).fetchone()
    except Exception:  # noqa: BLE001 - older tables lack the column
        return True
    return not row or str(row[0] or "none") == "none"


def contradicted_citations(
    db, campaign_id: str, claim, workspace_root=None, catalog_dir=None
) -> dict:
    """Apply :func:`citation_contradicted` across a campaign's member runs.

    A failed, crashed or overridden run is skipped: it contradicts nothing.

    Returns ``{"contradicted": [...], "indeterminate": [...], "evaluable": int,
    "supports_seen": int}``.

    `evaluable` is reported deliberately: §8b requires that a trigger which *cannot* fire is
    distinguishable from one that fired and found nothing. An empty `discriminability` map
    makes every citation indeterminate, and that must not look like a clean bill of health.
    """
    from bathos.sidecar import pass_direction_labels

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    try:
        rows = db.execute(
            "SELECT r.id, r.sidecar_path, r.outcome, r.sidecar_sha256, "
            "r.command, r.argv, r.tags, r.metadata FROM runs r "
            "JOIN campaign_runs cr ON r.id = cr.run_id "
            "WHERE cr.campaign_id = ? AND ("
            "(r.sidecar_path IS NOT NULL AND r.sidecar_path != '') "
            "OR (r.sidecar_sha256 IS NOT NULL AND r.sidecar_sha256 != '')"
            ")",
            [campaign_id],
        ).fetchall()
    except Exception:
        try:
            rows = [
                (rid, sp, out, sha, "", None, None, None)
                for rid, sp, out, sha in db.execute(
                    "SELECT r.id, r.sidecar_path, r.outcome, r.sidecar_sha256 FROM runs r "
                    "JOIN campaign_runs cr ON r.id = cr.run_id "
                    "WHERE cr.campaign_id = ? AND ("
                    "(r.sidecar_path IS NOT NULL AND r.sidecar_path != '') "
                    "OR (r.sidecar_sha256 IS NOT NULL AND r.sidecar_sha256 != '')"
                    ")",
                    [campaign_id],
                ).fetchall()
            ]
        except Exception:
            rows = [
                (rid, sp, out, "", "", None, None, None)
                for rid, sp, out in db.execute(
                    "SELECT r.id, r.sidecar_path, r.outcome FROM runs r "
                    "JOIN campaign_runs cr ON r.id = cr.run_id "
                    "WHERE cr.campaign_id = ? AND r.sidecar_path IS NOT NULL AND r.sidecar_path != ''",
                    [campaign_id],
                ).fetchall()
            ]

    contradicted: list[dict] = []
    indeterminate: list[dict] = []
    supports_seen = 0

    for run_id, sidecar_path, outcome, sidecar_sha256, command, argv, tags, metadata in rows:
        try:
            sc = _resolve_member_sidecar(
                db,
                run_id=run_id or "",
                sidecar_path=sidecar_path or "",
                sidecar_sha256=sidecar_sha256 or "",
                workspace_root=workspace_root,
                catalog_dir=cat_dir,
            )
        except Exception:
            continue
        if sc is None or sc.review is None or not _finished_without_override(db, run_id):
            continue
        run_labels = _extract_run_labels(
            outcome=outcome or "",
            sidecar_path=sidecar_path or "",
            command=command or "",
            argv=argv,
            tags=tags,
            metadata=metadata,
        )
        pass_labels = pass_direction_labels(sc)
        for entry in sc.review.literature:
            if entry.disposition != "supports" or not entry.bears_on:
                continue
            supports_seen += 1
            verdict = citation_contradicted(
                claim,
                entry.bears_on,
                outcome or "",
                run_labels=run_labels,
                pass_labels=pass_labels,
            )
            record = {
                "run_id": run_id,
                "ref": entry.ref,
                "bears_on": entry.bears_on,
                "observed_outcome": outcome or "",
            }
            if verdict == "contradicted":
                contradicted.append(record)
            elif verdict == "indeterminate":
                indeterminate.append(record)

    return {
        "contradicted": contradicted,
        "indeterminate": indeterminate,
        "evaluable": supports_seen - len(indeterminate),
        "supports_seen": supports_seen,
    }


def _assumption_is_waived(assumption: dict) -> bool:
    """Return True iff an assumption entry carries an explicit non-empty waiver/override reason."""
    waiver = assumption.get("waiver")
    if isinstance(waiver, str) and waiver.strip():
        return True
    if isinstance(waiver, dict) and str(waiver.get("reason") or "").strip():
        return True
    for key in ("waive_reason", "override_reason"):
        val = assumption.get(key)
        if isinstance(val, str) and val.strip():
            return True
    if assumption.get("waived") is True:
        reason = str(assumption.get("reason") or "").strip()
        if reason:
            return True
    return False


def untested_assumptions(
    claim: ClaimFile,
    *,
    parity_store: Path | str | None = None,
    workspace_root: Path | None = None,
) -> list[dict]:
    """Return claim assumptions whose declared `status` is not `'tested'` and not explicitly waived (#2202).

    Assumptions that omit the `status` key entirely are treated as legacy/unannotated for
    backward compatibility with existing claims. Also inherits unprobed load-bearing
    assumptions from any cited ``parity_record`` in ``[confounds.reference_parity]`` (WP51).
    """
    untested: list[dict] = []
    for assumption in claim.assumptions:
        if not isinstance(assumption, dict) or "status" not in assumption:
            continue
        status_val = str(assumption.get("status") or "").strip()
        if status_val != "tested" and not _assumption_is_waived(assumption):
            untested.append(assumption)
    untested.extend(
        _inherited_parity_untested_assumptions(
            claim,
            parity_store=parity_store,
            workspace_root=workspace_root,
        )
    )
    return untested


def _runs_table_name(db: duckdb.DuckDBPyConnection) -> str:
    try:
        tables = {
            r[0]
            for r in db.execute(
                "SELECT table_name FROM duckdb_tables() WHERE table_name='runs_current'"
            ).fetchall()
        }
        return "runs_current" if "runs_current" in tables else "runs"
    except Exception:
        return "runs"


def check_decision_scope(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,
) -> dict:
    """Verify claim `decision_scope` is a subset of the campaign's tested run scope (#2199).

    Inspects completed valid member runs (`outcome NOT IN ('error', 'invalid_measurement',
    'invariant_fail')`) and extracts axis levels from `runs.metadata` (`tested_scope`,
    `tested_regime`, `scope`, `params`, `config`, or top-level keys). Also flags when one
    named position/aperture label maps to multiple distinct content hashes across runs.
    """
    if not claim.decision_scope or not isinstance(claim.decision_scope, dict):
        return {"verdict": "covered", "uncovered": [], "tested_scope": {}, "hash_conflicts": []}

    runs_tbl = _runs_table_name(db)
    rows = db.execute(
        f"""
        SELECT r.id, r.outcome, r.metadata
        FROM campaign_runs cr
        JOIN {runs_tbl} r ON cr.run_id = r.id
        WHERE cr.campaign_id = ?
        """,
        [campaign_id],
    ).fetchall()

    tested_by_axis: dict[str, set[str]] = {}
    label_hashes: dict[str, set[str]] = {}

    for run_id, outcome, metadata_json in rows:
        if (outcome or "") in _NON_VERDICT_OUTCOMES:
            continue
        if lookup_run_failed_reason(db, run_id, runs_tbl):
            continue
        try:
            meta = json.loads(metadata_json or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(meta, dict):
            continue

        for axis in claim.decision_scope:
            candidates = []
            for container_key in ("tested_scope", "tested_regime", "scope", "params", "config"):
                container = meta.get(container_key)
                if isinstance(container, dict) and axis in container:
                    candidates.append(container[axis])
            if axis in meta:
                candidates.append(meta[axis])

            bucket = tested_by_axis.setdefault(axis, set())
            for val in candidates:
                if val is None:
                    continue
                if isinstance(val, (list, tuple, set)):
                    bucket.update(str(x) for x in val)
                else:
                    bucket.add(str(val))

        for hash_key in ("position_set_hashes", "aperture_hashes"):
            h_map = meta.get(hash_key)
            if isinstance(h_map, dict):
                for lbl, digest in h_map.items():
                    if lbl and digest is not None:
                        label_hashes.setdefault(str(lbl), set()).add(str(digest))

    uncovered: list[dict] = []
    for axis, levels in claim.decision_scope.items():
        if not isinstance(levels, (list, tuple)):
            continue
        required = {str(lv) for lv in levels}
        tested = tested_by_axis.get(axis, set())
        missing = sorted(required - tested)
        if missing:
            uncovered.append(
                {
                    "axis": axis,
                    "missing_levels": missing,
                    "tested_levels": sorted(tested),
                }
            )

    hash_conflicts = [
        {"label": lbl, "hashes": sorted(hashes)}
        for lbl, hashes in sorted(label_hashes.items())
        if len(hashes) > 1
    ]

    verdict = "covered" if (not uncovered and not hash_conflicts) else "uncovered"
    return {
        "verdict": verdict,
        "uncovered": uncovered,
        "tested_scope": {k: sorted(v) for k, v in tested_by_axis.items()},
        "hash_conflicts": hash_conflicts,
    }


def factor_coverage_check(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,  # noqa: ARG001 - symmetry with campaign-level claim checks
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
) -> dict:
    """Check declared-vs-analyzed factor coverage and `n_units_informative` across member runs (#2200)."""
    from bathos.validate import check_factor_coverage

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    runs_tbl = _runs_table_name(db)
    try:
        rows = db.execute(
            f"""
            SELECT r.id, r.outcome, r.metadata, r.sidecar_path, r.sidecar_sha256
            FROM campaign_runs cr
            JOIN {runs_tbl} r ON cr.run_id = r.id
            WHERE cr.campaign_id = ?
            """,
            [campaign_id],
        ).fetchall()
    except Exception:
        rows = [
            (rid, out, meta, sp, "")
            for rid, out, meta, sp in db.execute(
                f"""
                SELECT r.id, r.outcome, r.metadata, r.sidecar_path
                FROM campaign_runs cr
                JOIN {runs_tbl} r ON cr.run_id = r.id
                WHERE cr.campaign_id = ?
                """,
                [campaign_id],
            ).fetchall()
        ]

    errors: list[str] = []
    warnings: list[str] = []

    for run_id, outcome, metadata_json, sidecar_path, sidecar_sha256 in rows:
        if (outcome or "") in _NON_VERDICT_OUTCOMES:
            continue
        try:
            meta = json.loads(metadata_json or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}

        declared: dict[str, list[str]] = {}
        excluded: dict[str, str] = {}
        if sidecar_path or sidecar_sha256:
            try:
                sc = _resolve_member_sidecar(
                    db,
                    run_id=run_id or "",
                    sidecar_path=sidecar_path or "",
                    sidecar_sha256=sidecar_sha256 or "",
                    workspace_root=workspace_root,
                    catalog_dir=cat_dir,
                )
                if sc is not None:
                    declared = sc.declared_levels
                    excluded = sc.excluded_levels
            except Exception as exc:
                logger.debug("Could not resolve member sidecar for run %s: %s", run_id, exc)

        cov_errors, cov_warnings = check_factor_coverage(declared, meta, excluded)
        for err in cov_errors:
            errors.append(f"run {str(run_id)[:8]}: {err.message}")
        for warn in cov_warnings:
            warnings.append(f"run {str(run_id)[:8]}: {warn}")

    return {
        "verdict": "covered" if not errors else "uncovered",
        "errors": errors,
        "warnings": warnings,
    }
