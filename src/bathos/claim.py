"""Claim-tier rigor: discriminability maps and union gates for confirmatory campaigns."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS
from bathos.telemetry import event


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
    formulation: Any = dict(raw_formulation) if isinstance(raw_formulation, dict) else raw_formulation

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


def validate_claim(
    claim: ClaimFile,
    db: duckdb.DuckDBPyConnection | None = None,
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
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
    for confound in claim.confounds:
        ref_par = confound.get("reference_parity", {})
        if not ref_par:
            # No parity block for this confound
            continue

        parity_run_id = ref_par.get("parity_run_id", "")
        reference_metric = ref_par.get("reference_metric", "")
        reference_value = ref_par.get("reference_value")
        equivalence_bound = ref_par.get("equivalence_bound")
        confound_label = display_label(confound)

        # State 1: parity_run_id empty or missing
        if not parity_run_id:
            # A present [confounds.reference_parity] block asserts a literature baseline, so
            # parity_run_id is required. Name both ways out: bind a run, or drop the block.
            errors.append(
                ValidationError(
                    f"baseline admissibility not established for '{confound_label}': "
                    "[confounds.reference_parity] has no parity_run_id; bind a parity run "
                    "with `bth campaign attest-parity`, or delete the reference_parity block "
                    "if this confound has no literature baseline"
                )
            )
            continue

        # State 2: parity_run_id set AND db is not None
        if db is not None:
            # F-1 graded-parity-run check: query BOTH metadata (for numeric metric, legacy path)
            # AND parity_run_type column (for graded path). The column is authoritative for
            # literature_parity runs; the legacy equivalence-bound path is retained for confounds
            # that use reference_metric/equivalence_bound without a parity run type.
            row = db.execute(
                "SELECT outcome, parity_run_type FROM runs WHERE id=? OR id LIKE ?",
                [parity_run_id, parity_run_id + "%"],
            ).fetchone()

            if row is None:
                # Run not compacted (not in warm DB)
                errors.append(
                    ValidationError(
                        f"parity run '{parity_run_id}' not compacted — run `bth compact` to enable baseline parity check"
                    )
                )
            else:
                from bathos.errors import HIDDEN_STATE_TO_ERROR_CODE
                from bathos.validity import resolve_validity

                v_map = resolve_validity([parity_run_id], catalog_dir or workspace_root or Path.cwd(), db=db)
                v = v_map.get(parity_run_id)
                if v and v.is_hidden:
                    err_code = HIDDEN_STATE_TO_ERROR_CODE.get(v.state, "result_hidden")
                    errors.append(
                        ValidationError(
                            f"parity run '{parity_run_id}' is hidden ({v.state}): {v.reason or ''} (code: {err_code})"
                        )
                    )
                run_outcome, run_parity_type = row

                # GRADED PATH (F-1): if the run is a literature_parity run, use graded verdict
                # (controlled/controlled-by-protocol/uncontrolled). This fires beside the legacy path.
                if run_parity_type == "literature_parity":
                    if run_outcome in ("pass", "partial"):
                        status = "controlled" if run_outcome == "pass" else "controlled-by-protocol"
                        infos.append(
                            f"reference_parity {status} for '{confound_label}' "
                            f"(parity_run_type='literature_parity', outcome='{run_outcome}')"
                        )
                    else:
                        errors.append(
                            ValidationError(
                                f"parity run '{parity_run_id}' is a literature_parity run but outcome='{run_outcome}' "
                                f"— not controlled for '{confound_label}'"
                            )
                        )
                    continue  # graded path handled; skip legacy equivalence-bound path

                # LEGACY PATH: numeric reference_metric / equivalence_bound check.
                # Only fires when parity_run_type != 'literature_parity' (non-parity or NULL).
                # Requires metadata JSON for numeric comparison.
                meta_row = db.execute(
                    "SELECT metadata FROM runs WHERE id=? OR id LIKE ?",
                    [parity_run_id, parity_run_id + "%"],
                ).fetchone()

                if meta_row is None:
                    errors.append(
                        ValidationError(
                            f"parity run '{parity_run_id}' not compacted — run `bth compact` to enable baseline parity check"
                        )
                    )
                else:
                    try:
                        meta = json.loads(meta_row[0] or "{}")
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
                                infos.append(
                                    f"baseline parity PASS for '{confound_label}' (|{result_val:.4f} - {reference_value}| < {equivalence_bound})"
                                )
                            else:
                                errors.append(
                                    ValidationError(
                                        f"parity run '{parity_run_id}' does not satisfy equivalence bound for '{confound_label}'"
                                    )
                                )
                        except (ValueError, TypeError) as e:
                            errors.append(ValidationError(f"failed to compare parity metric: {e}"))
        else:
            # State 3: parity_run_id set, db is None
            infos.append(
                f"skipping baseline parity check for '{confound_label}' — no catalog connection"
            )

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
                    f"synthetic_recovery block for '{confound_label}' missing required 'gate_name'"
                )
            )
            continue
        if not guards:
            errors.append(
                ValidationError(
                    f"synthetic_recovery block for '{confound_label}' (gate '{gate_name}') "
                    "missing required 'guards' (list of guarded source paths)"
                )
            )
            continue

        if workspace_root is not None:
            from bathos.gate import gate_state

            state = gate_state(workspace_root, gate_name, guards)
            if state == "GREEN":
                infos.append(f"synthetic_recovery gate '{gate_name}' GREEN for '{confound_label}'")
            elif state == "STALE":
                warnings.append(
                    f"synthetic_recovery gate '{gate_name}' STALE for '{confound_label}' — "
                    "a guarded source path changed since the last recorded pass; re-stamp with "
                    "`bth gate stamp` after re-verifying"
                )
            elif state == "RED":
                warnings.append(
                    f"synthetic_recovery gate '{gate_name}' RED for '{confound_label}' — "
                    "last recorded result was a failure"
                )
            else:
                warnings.append(
                    f"synthetic_recovery gate '{gate_name}' UNKNOWN for '{confound_label}' — "
                    "never stamped; run `bth gate stamp` after verifying the pipeline component"
                )
        else:
            infos.append(
                f"skipping synthetic_recovery gate-state check for '{confound_label}' — no workspace root"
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
                ValidationError(
                    f"assumption '{assumption.get('id', '?')}' status must be a string"
                )
            )
        elif status_val.strip() != "tested" and not _assumption_is_waived(assumption):
            warnings.append(
                f"assumption '{assumption.get('id', '?')}' has status={status_val!r} != 'tested' — "
                "campaign conclude will block unless tested or explicitly waived"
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
        if db is not None and getattr(claim, "path", None):
            with suppress(Exception):
                cp_name = Path(str(claim.path)).name
                for (cid,) in db.execute(
                    "SELECT id FROM campaigns WHERE claim_path = ? OR claim_path LIKE ?",
                    [str(claim.path), f"%{cp_name}"],
                ).fetchall():
                    if cid:
                        linked_cids.append(str(cid))
                if linked_cids:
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

    parsed_claim = parse_claim(abs_path)

    with unit_of_work(catalog_dir):
        try:
            full_id = _resolve_campaign_id(db, campaign_id, catalog_dir=catalog_dir)
        except CampaignError as e:
            raise RuntimeError(f"Campaign not found: {e}") from e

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
        emit_or_legacy(
            kind="campaign.claim_bound",
            entity=[full_id],
            data={"claim_path": str(rel_path), "claim_sha256": claim_sha256},
            legacy_write=_claim_bound_legacy_write,
            cwd=workspace_root,
        )

    event(
        "claim.register", campaign_id=full_id, claim_path=str(rel_path), claim_sha256=claim_sha256
    )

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
            if run_outcome and str(run_outcome).strip() in (_NON_VERDICT_OUTCOMES - {"", "unknown"}):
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


def run_union_gate(
    db: duckdb.DuckDBPyConnection,
    campaign_id: str,
    claim: ClaimFile,
    workspace_root: Path | None = None,
    *,
    catalog_dir: Path | None = None,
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

    Returns:
        Tuple of (verdict, uncovered_clause_ids) where verdict is 'covered' or 'confounded'
        and uncovered_clause_ids is a list of clause IDs that have no covering runs
    """
    from bathos.campaigns import union_campaign_member_ids
    from bathos.coverage_gate import check_campaign_measure_and_estimand_gates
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

    uncovered_clauses = []
    positive_control_status: dict[str, str] | None = None

    # Pre-collect claim_discriminates lists across warm/index + cool/log-mode member runs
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
    disc_by_run: dict[str, list[str]] = {}
    seen_in_raw_runs: set[str] = set()
    try:
        for (rid,) in db.execute(
            "SELECT r.id FROM campaign_runs cr JOIN runs r ON cr.run_id = r.id WHERE cr.campaign_id = ?",
            [campaign_id],
        ).fetchall():
            seen_in_raw_runs.add(rid)
    except Exception:
        pass
    non_verdict_explicit = _NON_VERDICT_OUTCOMES - {"", "unknown"}
    try:
        try:
            warm_rows = db.execute(
                f"""
                SELECT r.id, r.claim_discriminates, r.outcome FROM campaign_runs cr
                JOIN {runs_tbl} r ON cr.run_id = r.id
                WHERE cr.campaign_id = ?
                  AND r.claim_discriminates IS NOT NULL
                """,
                [campaign_id],
            ).fetchall()
        except Exception:
            warm_rows = [
                (rid, disc_raw, "")
                for rid, disc_raw in db.execute(
                    f"""
                    SELECT r.id, r.claim_discriminates FROM campaign_runs cr
                    JOIN {runs_tbl} r ON cr.run_id = r.id
                    WHERE cr.campaign_id = ?
                      AND r.claim_discriminates IS NOT NULL
                    """,
                    [campaign_id],
                ).fetchall()
            ]
        for rid, disc_raw, run_outcome in warm_rows:
            if run_outcome and str(run_outcome).strip() in non_verdict_explicit:
                continue
            try:
                disc_list = json.loads(disc_raw) if isinstance(disc_raw, str) else disc_raw
                if isinstance(disc_list, list):
                    disc_by_run[rid] = [str(x) for x in disc_list]
            except (json.JSONDecodeError, TypeError):
                pass
    except Exception:
        pass

    # Also include log-mode / cool-tier member runs not yet joined via campaign_runs
    member_ids = union_campaign_member_ids(db, campaign_id, cat_dir)
    missing_from_warm = [mid for mid in member_ids if mid not in disc_by_run]
    if missing_from_warm:
        for mid in missing_from_warm:
            if mid in seen_in_raw_runs:
                continue  # hidden from runs_current or had NULL/non-verdict outcome
            try:
                try:
                    rows = db.execute(
                        f"SELECT claim_discriminates, outcome FROM {runs_tbl} WHERE id = ?", [mid]
                    ).fetchall()
                    row_disc, row_outcome = (rows[0][0], rows[0][1]) if rows else (None, "")
                except Exception:
                    rows = db.execute(
                        f"SELECT claim_discriminates FROM {runs_tbl} WHERE id = ?", [mid]
                    ).fetchall()
                    row_disc, row_outcome = (rows[0][0], "") if rows else (None, "")
                if row_disc:
                    if row_outcome and str(row_outcome).strip() in non_verdict_explicit:
                        continue
                    disc_list = json.loads(row_disc) if isinstance(row_disc, str) else row_disc
                    if isinstance(disc_list, list):
                        disc_by_run[mid] = [str(x) for x in disc_list]
                        continue
            except Exception:
                pass
            if cat_dir is not None:
                try:
                    from bathos.catalog import read_runs

                    for r in read_runs(cat_dir):
                        if r.id == mid:
                            r_out = str(getattr(r, "outcome", "") or "").strip()
                            if r_out in non_verdict_explicit:
                                break
                            cd = getattr(r, "claim_discriminates", None)
                            if isinstance(cd, list):
                                disc_by_run[mid] = [str(x) for x in cd]
                            elif isinstance(cd, str) and cd:
                                parsed_cd = json.loads(cd)
                                if isinstance(parsed_cd, list):
                                    disc_by_run[mid] = [str(x) for x in parsed_cd]
                            break
                except Exception:
                    pass

    for clause in claim.union_gate_clauses:
        clause_id = clause.get("id", "?")
        hypothesis_ids = clause.get("hypothesis_ids", [])

        if clause.get("positive_control") is True:
            # Lazily computed once, memoized across however many positive_control clauses
            # this claim declares (usually one) -- avoids re-running the covering-run query
            # per clause.
            if positive_control_status is None:
                positive_control_status = {
                    c["id"]: c["status"]
                    for c in differential_confound_check(
                        db,
                        campaign_id,
                        claim,
                        workspace_root,
                        exclude_run_ids=disqualified_ids,
                    )["clauses"]
                }
            if positive_control_status.get(clause_id) != "controlled":
                uncovered_clauses.append(clause_id)
            continue

        covered = False
        for run_id, disc_list in disc_by_run.items():
            if run_id in disqualified_ids:
                continue
            if all(h_id in disc_list for h_id in hypothesis_ids):
                covered = True
                break

        if not covered:
            uncovered_clauses.append(clause_id)

    verdict = "covered" if not uncovered_clauses else "confounded"
    return (verdict, uncovered_clauses)


def attest_parity(
    campaign_id: str,
    parity_run_id: str,
    db: duckdb.DuckDBPyConnection,
    workspace_root: Path,
    *,
    catalog_dir: Path | None = None,
) -> None:
    """Bind a parity run to a campaign's claim and re-anchor the claim SHA (atomic).

    AC-25: the claim_sha256 UPDATE is a `campaign.claim_bound` write site behind
    the runlog flag (`workspace_root` doubles as the runlog `cwd`). The
    file-rollback branch below (a DB-update or event-append failure after the
    file was already renamed) emits a NEW `campaign.claim_bound` event carrying
    the reverted (original) sha256 when the flag is on -- events are
    append-only, so the prior event is never deleted, only superseded by a
    later one for the same entity (latest wins, per the spec's "Fold rules").

    AC-11, AC-12, AC-13, AC-21: Validates that the cited run is a real passing
    parity run (outcome='pass' or 'partial', metadata.parity_run_type='literature_parity'),
    binds its ID into the claim's [confounds.reference_parity] block, and updates the
    DB SHA atomically via temp-write → fsync → os.replace → DB-update-last.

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
        parity_run_id: Run ID of the parity run to bind
        db: DuckDB connection
        workspace_root: Project workspace root

    Raises:
        ValueError: If run not found, missing parity_run_type, wrong type, or outcome not pass/partial
        RuntimeError: If claim file not found or campaign not found
    """
    from bathos.runlog.emit import unit_of_work

    with unit_of_work(catalog_dir):
        _attest_parity_impl(campaign_id, parity_run_id, db, workspace_root, catalog_dir=catalog_dir)


def _attest_parity_impl(
    campaign_id: str,
    parity_run_id: str,
    db: duckdb.DuckDBPyConnection,
    workspace_root: Path,
    *,
    catalog_dir: Path | None = None,
) -> None:
    import logging
    import os
    import tempfile

    from bathos.campaigns import CampaignError, _resolve_campaign_id
    from bathos.runlog.emit import current_mode, emit_event, emit_or_legacy

    logger = logging.getLogger(__name__)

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

    # AC-12: Validate that parity_run_id is a real passing parity run
    run_rows = db.execute(
        "SELECT outcome, metadata, parity_run_type FROM runs WHERE id = ? OR id LIKE ?",
        [parity_run_id, parity_run_id + "%"],
    ).fetchall()

    if not run_rows:
        raise ValueError(f"Parity run '{parity_run_id}' not found in catalog")

    outcome, metadata_json, parity_run_type_col = run_rows[0]

    from bathos.errors import HIDDEN_STATE_TO_EXCEPTION, ResultHiddenError
    from bathos.validity import resolve_validity

    v_map = resolve_validity([parity_run_id], catalog_dir or workspace_root or Path.cwd(), db=db)
    v = v_map.get(parity_run_id)
    if v and v.is_hidden:
        exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
        raise exc_cls(
            f"Parity run '{parity_run_id}' is hidden ({v.state}): {v.reason or ''}",
            run_id=parity_run_id,
            state=v.state,
            defect_id=v.defect_id,
            reason=v.reason,
            replacement_id=v.replacement_id,
        )

    # Validate outcome is pass or partial
    if outcome not in ("pass", "partial"):
        raise ValueError(
            f"Parity run '{parity_run_id}' has outcome='{outcome}', expected 'pass' or 'partial'"
        )

    # Step 6a: Use parity_run_type column instead of metadata JSON
    # The column is now authoritative; metadata JSON is kept for readability
    parity_type = parity_run_type_col
    if not parity_type:
        raise ValueError(
            f"Run '{parity_run_id}' metadata missing 'parity_run_type' key. "
            "Ensure run was executed with parity_run_type set."
        )

    if parity_type != "literature_parity":
        raise ValueError(
            f"Run '{parity_run_id}' has parity_run_type='{parity_type}', "
            "expected 'literature_parity'"
        )

    # Parse the current claim
    claim = parse_claim(abs_claim_path)

    # Presence check only. The write below is a targeted text edit against the
    # original bytes (to preserve comments and formatting), so the parsed claim is
    # never serialized -- mutating it here would be dead code.
    if not any("reference_parity" in confound for confound in claim.confounds):
        raise ValueError(
            f"Campaign {campaign_id}'s claim has no [confounds.reference_parity] block"
        )

    # R2: Atomic write-then-rename pattern with best-effort rollback on DB failure
    # Write to temp file in same directory (ensure same filesystem for atomic rename)
    temp_dir = abs_claim_path.parent
    with tempfile.NamedTemporaryFile(
        mode="w", dir=temp_dir, suffix=".tmp", delete=False, encoding="utf-8"
    ) as tmp_f:
        temp_path = Path(tmp_f.name)
        # Bind the single unbound parity_run_id. str.replace() is unbounded by
        # default, so a claim carrying two empty parity_run_id fields would bind
        # BOTH to this run -- silently attributing a parity attestation to a
        # confound it was never run against. Refuse rather than guess which one
        # was meant.
        unbound = original_content_str.count(_EMPTY_PARITY_RUN_ID)
        if unbound == 0:
            raise ValueError(
                "parity_run_id already set or TOML format mismatch — use force to re-attest. "
                "The claim file does not contain the expected 'parity_run_id = \"\"' line."
            )
        if unbound > 1:
            raise ValueError(
                f"Claim file has {unbound} unbound 'parity_run_id = \"\"' fields; "
                "attest_parity cannot determine which [confounds.reference_parity] block "
                "to bind to run "
                f"'{parity_run_id}'. Fill in the parity_run_id fields you are not attesting "
                "here, leaving exactly one empty, then re-run."
            )
        updated_content = original_content_str.replace(
            _EMPTY_PARITY_RUN_ID, f'parity_run_id = "{parity_run_id}"'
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
                parity_run_id=parity_run_id,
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


def parity_confound_check(
    claim_path: Path,
    db: duckdb.DuckDBPyConnection | None = None,
) -> dict:
    """Check confounds with reference_parity blocks and infer their status from live runs.

    For each confound with a [confounds.reference_parity] block carrying a parity_run_id,
    queries the run's outcome and metadata.parity_run_type to infer:
    - 'controlled' if outcome='pass' and parity_run_type='literature_parity'
    - 'controlled-by-protocol' if outcome='partial' and parity_run_type='literature_parity'
    - 'uncontrolled' if parity_run_id is empty, run not found, or output SHA drifted (AC-20)

    Args:
        claim_path: Path to claim.bth.toml
        db: Optional DuckDB connection (if None, all parity confounds marked 'uncontrolled')

    Returns:
        Dict with 'confounds' key containing list of confound dicts with 'status' inferred
    """
    claim = parse_claim(claim_path)
    result_confounds = []

    for confound in claim.confounds:
        ref_par = confound.get("reference_parity", {})
        if not ref_par:
            # No parity block, skip
            continue

        confound_info = {
            "id": confound.get("id", "unknown"),
            "label": display_label(confound),
            "status": "uncontrolled",  # default
        }

        parity_run_id = ref_par.get("parity_run_id", "")

        if not parity_run_id:
            # Empty parity_run_id
            confound_info["status"] = "uncontrolled"
        elif db is not None:
            # Query the run (output_metadata column may be absent in minimal test schemas)
            output_metadata_json: str | None = None
            resolved_run_id = parity_run_id
            try:
                run_rows = db.execute(
                    "SELECT id, outcome, metadata, parity_run_type, output_metadata FROM runs WHERE id = ? OR id LIKE ?",
                    [parity_run_id, parity_run_id + "%"],
                ).fetchall()
                if run_rows:
                    resolved_run_id, outcome, metadata_json, parity_run_type_col, output_metadata_json = run_rows[0]
            except Exception:
                run_rows = db.execute(
                    "SELECT outcome, metadata, parity_run_type FROM runs WHERE id = ? OR id LIKE ?",
                    [parity_run_id, parity_run_id + "%"],
                ).fetchall()
                if run_rows:
                    outcome, metadata_json, parity_run_type_col = run_rows[0]
                else:
                    run_rows = []

            if not run_rows:
                # Run not found
                confound_info["status"] = "uncontrolled"
            else:
                # Use the parity_run_type COLUMN as authoritative — it survives cool→warm
                # compaction. The metadata JSON path is unreliable (NULL after compact).
                parity_type = parity_run_type_col or ""

                # Infer status from outcome and parity_type
                if parity_type == "literature_parity":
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
                    from bathos.workspace import resolve_workspace

                    ws_root = None
                    with suppress(Exception):
                        ws_root = resolve_workspace(claim_path.parent).fs_root
                    cat_dir = _infer_catalog_dir(db, None, ws_root)
                    if output_metadata_has_sha_drift(
                        output_metadata_json,
                        worktree_root=ws_root,
                        run_id=str(resolved_run_id),
                        catalog_dir=cat_dir,
                    ):
                        confound_info["status"] = "uncontrolled"
        else:
            # DB is None, mark as uncontrolled
            confound_info["status"] = "uncontrolled"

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
        except Exception:
            pass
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
    from bathos.sidecar import parse_sidecar, resolve_sidecar_for_run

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
    )
    if sc is not None:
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


def contradicted_citations(
    db, campaign_id: str, claim, workspace_root=None, catalog_dir=None
) -> dict:
    """Apply :func:`citation_contradicted` across a campaign's member runs.

    Returns ``{"contradicted": [...], "indeterminate": [...], "evaluable": int,
    "supports_seen": int}``.

    `evaluable` is reported deliberately: §8b requires that a trigger which *cannot* fire is
    distinguishable from one that fired and found nothing. An empty `discriminability` map
    makes every citation indeterminate, and that must not look like a clean bill of health.
    """
    from bathos.sidecar import derive_pass_labels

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
        if sc is None or sc.review is None:
            continue
        run_labels = _extract_run_labels(
            outcome=outcome or "",
            sidecar_path=sidecar_path or "",
            command=command or "",
            argv=argv,
            tags=tags,
            metadata=metadata,
        )
        pass_labels = derive_pass_labels(sc)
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


def untested_assumptions(claim: ClaimFile) -> list[dict]:
    """Return claim assumptions whose declared `status` is not `'tested'` and not explicitly waived (#2202).

    Assumptions that omit the `status` key entirely are treated as legacy/unannotated for
    backward compatibility with existing claims.
    """
    untested: list[dict] = []
    for assumption in claim.assumptions:
        if not isinstance(assumption, dict) or "status" not in assumption:
            continue
        status_val = str(assumption.get("status") or "").strip()
        if status_val != "tested" and not _assumption_is_waived(assumption):
            untested.append(assumption)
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

    for _run_id, outcome, metadata_json in rows:
        if (outcome or "") in _NON_VERDICT_OUTCOMES:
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
            except Exception:
                pass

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
