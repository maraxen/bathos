"""Alias-map peer-review protocol and PF5 ``alias_review`` CI check (spec §4.3, §10.1–10.2, WP11 #6957)."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.gate_ladder import (
    _default_repo_mode_state_dir,
    emit_gate_shadow_verdict,
    load_gate_mode_state,
)
from bathos.parity.judgement import (
    JudgementActor,
    JudgementAppendError,
    JudgementConflictError,
    JudgementError,
    JudgementInvalidError,
    JudgementRecord,
    MirrorFn,
    append_judgement,
    independence_problem,
    parse_actor,
    parse_judgement,
    read_judgements,
    same_actor,
    telemetry_mirror,
    validate_judgement_for_step,
    validate_recorded_judgement,
    verify_judgement_chain,
    with_transcript,
)
from bathos.parity.ledger import ParityLedgerError
from bathos.parity.schema import canonical_json, is_sha256_hex
from bathos.parity.store import require_parity_store
from bathos.registry.alias_map import (
    AliasLintIssue,
    AliasLintResult,
    alias_map_sha256,
    lint_alias_map,
    load_alias_map,
)
from bathos.registry.aminx_adapter import AMINO_FAMILY_SPECS, normalize_family_name
from bathos.registry.models import AliasEntry
from bathos.registry.store import load_registry

REVIEW_CHOICES = frozenset({"accept", "reject", "comment"})
ALIAS_BUILD_STEP = "build_alias_map"
ALIAS_REVIEW_STEP = "review_alias_map"
ALIAS_REVIEW_FEATURE = "parity.alias_review"
DEFAULT_ALIAS_REVIEW_STAGE = "shadow"
DEFAULT_ALIAS_REVIEW_VERSION = "0.1.0"

_ROW_SUBJECT_RE = re.compile(r"^registry:([0-9a-f]{64})/row:(.+)@([0-9a-f]{16})\Z")


class AliasMapReviewError(ValueError):
    """Raised when an alias-map review fails pre-validation, lint, or proposer checks."""


@dataclass(frozen=True)
class AliasDiffResult:
    """Row-level diff between two alias maps keyed by ``ref`` and :func:`alias_row_sha256`."""

    added: tuple[str, ...]
    modified: tuple[str, ...]
    unchanged: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def changed_refs(self) -> tuple[str, ...]:
        """Sorted union of ``added`` and ``modified`` refs."""
        return tuple(sorted((*self.added, *self.modified)))

    def to_dict(self) -> dict[str, list[str]]:
        """Serialize to JSON-compatible dict."""
        return {
            "added": list(self.added),
            "modified": list(self.modified),
            "unchanged": list(self.unchanged),
            "removed": list(self.removed),
            "changed": list(self.changed_refs),
        }


@dataclass(frozen=True)
class AliasRowReview:
    """One requested row review item for :func:`review_alias_map`."""

    ref: str
    choice: str
    rationale: str
    alternatives: tuple[dict[str, str], ...] = ()
    wrong_if: str = ""
    precedent: dict[str, Any] | None = None
    supersedes: str = ""
    transcript_path: str = ""
    judgement_id: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.ref, str) or not self.ref.strip():
            raise AliasMapReviewError("AliasRowReview.ref must be a non-empty string")
        if self.choice not in REVIEW_CHOICES:
            raise AliasMapReviewError(
                f"Invalid review choice {self.choice!r} for {self.ref!r}; expected one of {sorted(REVIEW_CHOICES)}"
            )
        if not isinstance(self.rationale, str):
            raise AliasMapReviewError(f"rationale for {self.ref!r} must be a string")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ref": self.ref,
            "choice": self.choice,
            "rationale": self.rationale,
            "alternatives": [dict(a) for a in self.alternatives],
            "wrong_if": self.wrong_if,
            "precedent": dict(self.precedent) if self.precedent is not None else None,
            "supersedes": self.supersedes,
            "transcript_path": self.transcript_path,
            "judgement_id": self.judgement_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AliasRowReview:
        """Deserialize a row-review mapping."""
        if not isinstance(data, Mapping):
            raise AliasMapReviewError("Each review entry must be a mapping/table")
        raw_alts = data.get("alternatives", ())
        if not isinstance(raw_alts, (list, tuple)) or not all(
            isinstance(a, Mapping) for a in raw_alts
        ):
            raise AliasMapReviewError("review.alternatives must be a list of mappings")
        alts = tuple(
            {
                "option": str(a.get("option", "")),
                "why_set_aside": str(a.get("why_set_aside", "")),
            }
            for a in raw_alts
        )
        raw_prec = data.get("precedent")
        if raw_prec is not None and not isinstance(raw_prec, Mapping):
            raise AliasMapReviewError("review.precedent must be a mapping when provided")
        return cls(
            ref=str(data.get("ref", "")),
            choice=str(data.get("choice", "")),
            rationale=str(data.get("rationale", "")),
            alternatives=alts,
            wrong_if=str(data.get("wrong_if", "")),
            precedent=dict(raw_prec) if raw_prec is not None else None,
            supersedes=str(data.get("supersedes", "")),
            transcript_path=str(data.get("transcript_path", data.get("transcript", ""))),
            judgement_id=str(data.get("judgement_id", data.get("id", ""))),
            created_at=str(data.get("created_at", "")),
        )


@dataclass(frozen=True)
class AliasReviewResult:
    """Result returned by :func:`review_alias_map`."""

    registry_id: str
    proposer: JudgementActor
    reviewer: JudgementActor
    recorded: tuple[JudgementRecord, ...]
    lint_result: AliasLintResult
    baseline_registry_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ok": True,
            "registry_id": self.registry_id,
            "baseline_registry_id": self.baseline_registry_id,
            "proposer": self.proposer.to_dict(),
            "reviewer": self.reviewer.to_dict(),
            "recorded_count": len(self.recorded),
            "recorded_ids": [r.id for r in self.recorded],
            "recorded": [r.to_dict() for r in self.recorded],
            "lint": self.lint_result.to_dict(),
        }


@dataclass(frozen=True)
class AliasRowReviewStatus:
    """Review status of one target alias-map row from :func:`check_alias_review`."""

    ref: str
    row_sha256: str
    subject: str
    status: str
    latest_choice: str = ""
    judgement_ids: tuple[str, ...] = ()
    stale_judgement_ids: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ref": self.ref,
            "row_sha256": self.row_sha256,
            "subject": self.subject,
            "status": self.status,
            "latest_choice": self.latest_choice,
            "judgement_ids": list(self.judgement_ids),
            "stale_judgement_ids": list(self.stale_judgement_ids),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AliasReviewCheckResult:
    """Read-only CI check result for PF5 ``alias_review``."""

    ok: bool
    status: str
    exit_code: int
    stage: str
    strict: bool
    registry_id: str
    baseline_registry_id: str | None
    lint_ok: bool
    lint_issues: tuple[AliasLintIssue, ...]
    chain_ok: bool
    chain_reason: str
    proposer_checked: bool
    proposer: JudgementActor | None
    diff: AliasDiffResult
    rows: tuple[AliasRowReviewStatus, ...]
    flagged_rows: tuple[AliasRowReviewStatus, ...]
    unchanged_refs: tuple[str, ...]
    shadow_verdict_emitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "ok": self.ok,
            "status": self.status,
            "exit_code": self.exit_code,
            "stage": self.stage,
            "strict": self.strict,
            "registry_id": self.registry_id,
            "baseline_registry_id": self.baseline_registry_id,
            "lint_ok": self.lint_ok,
            "lint_issues": [i.to_dict() for i in self.lint_issues],
            "chain_ok": self.chain_ok,
            "chain_reason": self.chain_reason,
            "proposer_checked": self.proposer_checked,
            "proposer": self.proposer.to_dict() if self.proposer is not None else None,
            "diff": self.diff.to_dict(),
            "checked_count": len(self.rows),
            "flagged_count": len(self.flagged_rows),
            "rows": [r.to_dict() for r in self.rows],
            "flagged_rows": [r.to_dict() for r in self.flagged_rows],
            "unchanged_refs": list(self.unchanged_refs),
            "shadow_verdict_emitted": self.shadow_verdict_emitted,
        }


def _coerce_entry(item: AliasEntry | Mapping[str, Any]) -> AliasEntry:
    return item if isinstance(item, AliasEntry) else AliasEntry.from_dict(item)


def _normalize_registry_id(registry_id: str) -> str:
    reg_id = registry_id.strip().lower()
    if not is_sha256_hex(reg_id):
        raise AliasMapReviewError(f"Expected 64-hex registry_id, got {registry_id!r}")
    return reg_id


def _normalize_actor(actor: JudgementActor | Mapping[str, Any]) -> JudgementActor:
    if isinstance(actor, JudgementActor):
        return parse_actor(actor.to_dict())
    return parse_actor(actor)


def alias_row_sha256(entry: AliasEntry | Mapping[str, Any]) -> str:
    """Return canonical SHA-256 hex digest covering every field of an :class:`AliasEntry`."""
    ent = _coerce_entry(entry)
    return hashlib.sha256(canonical_json(ent.to_dict()).encode("utf-8")).hexdigest()


def alias_row_subject(registry_id: str, entry: AliasEntry | Mapping[str, Any]) -> str:
    """Return the D5 subject string ``registry:<registry_id>/row:<ref>@<row_sha256[:16]>``."""
    reg_id = _normalize_registry_id(registry_id)
    ent = _coerce_entry(entry)
    return f"registry:{reg_id}/row:{ent.ref}@{alias_row_sha256(ent)[:16]}"


def alias_map_subject(registry_id: str) -> str:
    """Return the subject string ``registry:<registry_id>/alias_map`` for ``build_alias_map`` judgements."""
    reg_id = _normalize_registry_id(registry_id)
    return f"registry:{reg_id}/alias_map"


def parse_alias_row_subject(subject: str) -> tuple[str, str, str] | None:
    """Parse ``registry:<64hex>/row:<ref>@<16hex>`` into ``(registry_id, ref, sha256_prefix16)``."""
    match = _ROW_SUBJECT_RE.match(subject)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def _entries_by_ref(entries: Sequence[AliasEntry | Mapping[str, Any]]) -> dict[str, AliasEntry]:
    by_ref: dict[str, AliasEntry] = {}
    for item in entries:
        ent = _coerce_entry(item)
        if ent.ref in by_ref:
            raise AliasMapReviewError(f"Duplicate alias ref {ent.ref!r}")
        by_ref[ent.ref] = ent
    return by_ref


def diff_alias_maps(
    current: Sequence[AliasEntry | Mapping[str, Any]],
    baseline: Sequence[AliasEntry | Mapping[str, Any]] | None,
) -> AliasDiffResult:
    """Diff *current* against *baseline* (or treat all rows as added when *baseline* is None)."""
    cur_map = _entries_by_ref(current)
    if baseline is None:
        return AliasDiffResult(
            added=tuple(sorted(cur_map)),
            modified=(),
            unchanged=(),
            removed=(),
        )
    base_map = _entries_by_ref(baseline)
    cur_refs = set(cur_map)
    base_refs = set(base_map)
    added = tuple(sorted(cur_refs - base_refs))
    removed = tuple(sorted(base_refs - cur_refs))
    modified: list[str] = []
    unchanged: list[str] = []
    for ref in sorted(cur_refs & base_refs):
        if alias_row_sha256(cur_map[ref]) == alias_row_sha256(base_map[ref]):
            unchanged.append(ref)
        else:
            modified.append(ref)
    return AliasDiffResult(
        added=added,
        modified=tuple(modified),
        unchanged=tuple(unchanged),
        removed=removed,
    )


def record_alias_map_build(
    registry_id: str,
    *,
    proposer: JudgementActor | Mapping[str, Any],
    rationale: str,
    choice: str = "build_alias_map",
    alternatives: Sequence[Mapping[str, str]] = (),
    wrong_if: str = "",
    transcript_path: Path | str | None = None,
    precedent: Mapping[str, Any] | None = None,
    supersedes: str = "",
    judgement_id: str = "",
    created_at: str = "",
    parity_store: Path | str | None = None,
    mirror: MirrorFn | None = telemetry_mirror,
) -> JudgementRecord:
    """Record a ``build_alias_map`` judgement on ``registry:<registry_id>/alias_map``."""
    store, _res = require_parity_store(explicit=parity_store or None)
    snapshot = load_registry(store, registry_id)
    proposer_actor = _normalize_actor(proposer)
    payload: dict[str, Any] = {
        "id": judgement_id or f"jdg_{uuid.uuid4().hex[:16]}",
        "step": ALIAS_BUILD_STEP,
        "subject": alias_map_subject(snapshot.registry_id),
        "choice": choice,
        "rationale": rationale,
        "alternatives": [dict(a) for a in alternatives],
        "wrong_if": wrong_if,
        "actor": proposer_actor.to_dict(),
        "precedent": (
            dict(precedent)
            if precedent is not None
            else {"followed": [], "departure_reason": ""}
        ),
        "supersedes": supersedes,
        "created_at": created_at or datetime.now(UTC).isoformat(),
    }
    if transcript_path is not None:
        payload = with_transcript(payload, transcript_path)
    return append_judgement(store.root, payload, mirror=mirror)


def _find_recorded_proposer(
    all_judgements: Sequence[JudgementRecord],
    registry_id: str,
) -> JudgementActor | None:
    superseded_ids = {r.supersedes for r in all_judgements if r.supersedes}
    subjects = {alias_map_subject(registry_id), f"registry:{registry_id}"}
    matches = [
        r
        for r in all_judgements
        if r.id not in superseded_ids and r.step == ALIAS_BUILD_STEP and r.subject in subjects
    ]
    if not matches:
        return None
    latest = matches[-1]
    return _normalize_actor(latest.actor)


def resolve_alias_proposer(
    store_root: Path | str,
    registry_id: str,
    *,
    proposer: JudgementActor | Mapping[str, Any] | None = None,
) -> JudgementActor | None:
    """Resolve the alias-map proposer from explicit *proposer* and/or ``build_alias_map`` judgements."""
    reg_id = _normalize_registry_id(registry_id)
    explicit_actor = _normalize_actor(proposer) if proposer is not None else None
    recorded_actor = _find_recorded_proposer(read_judgements(store_root), reg_id)
    if (
        explicit_actor is not None
        and recorded_actor is not None
        and not same_actor(explicit_actor, recorded_actor)
    ):
        raise AliasMapReviewError(
            f"Explicit proposer does not match recorded {ALIAS_BUILD_STEP} proposer for registry {reg_id}"
        )
    return explicit_actor if explicit_actor is not None else recorded_actor


def _build_review_payload(
    *,
    registry_id: str,
    entry: AliasEntry,
    review_item: AliasRowReview,
    reviewer_actor: JudgementActor,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": review_item.judgement_id or f"jdg_{uuid.uuid4().hex[:16]}",
        "step": ALIAS_REVIEW_STEP,
        "subject": alias_row_subject(registry_id, entry),
        "choice": review_item.choice,
        "rationale": review_item.rationale,
        "alternatives": [dict(a) for a in review_item.alternatives],
        "wrong_if": review_item.wrong_if,
        "actor": reviewer_actor.to_dict(),
        "precedent": (
            dict(review_item.precedent)
            if review_item.precedent is not None
            else {"followed": [], "departure_reason": ""}
        ),
        "supersedes": review_item.supersedes,
        "created_at": review_item.created_at or datetime.now(UTC).isoformat(),
    }
    if review_item.transcript_path:
        payload = with_transcript(payload, review_item.transcript_path)
    return payload


def review_alias_map(
    registry_id: str,
    reviews: Sequence[AliasRowReview | Mapping[str, Any]],
    *,
    reviewer: JudgementActor | Mapping[str, Any],
    proposer: JudgementActor | Mapping[str, Any] | None = None,
    baseline_registry_id: str | None = None,
    only_changed: bool = False,
    expected_targets: AbstractSet[str] | None = None,
    not_plumbed: AbstractSet[str] | None = None,
    allowlist_scoped_targets: AbstractSet[str] | None = None,
    deferred_ids: AbstractSet[str] | None = None,
    extension_prefix: str | None = None,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None = None,
    require_notes: bool = True,
    require_tests: bool = True,
    enforce_inert_prefix: bool = True,
    parity_store: Path | str | None = None,
    mirror: MirrorFn | None = telemetry_mirror,
) -> AliasReviewResult:
    """Lint *registry_id*, pre-validate the batch, and record independent row-review judgements."""
    store, _res = require_parity_store(explicit=parity_store or None)
    snapshot = load_registry(store, registry_id)
    baseline_snap = load_registry(store, baseline_registry_id) if baseline_registry_id else None

    # §4.3: lint_alias_map() must pass FIRST before any judgement chain write.
    lint_res = lint_alias_map(
        snapshot.alias_map,
        surface=snapshot.surface,
        expected_targets=expected_targets,
        not_plumbed=not_plumbed,
        allowlist_scoped_targets=allowlist_scoped_targets,
        deferred_ids=deferred_ids,
        extension_prefix=extension_prefix,
        proving_outcomes=proving_outcomes,
        require_notes=require_notes,
        require_tests=require_tests,
        enforce_inert_prefix=enforce_inert_prefix,
    )
    if not lint_res.ok:
        summary = "; ".join(f"[{i.code}] {i.ref}: {i.message}" for i in lint_res.issues[:5])
        raise AliasMapReviewError(
            f"Alias map lint failed for registry {snapshot.registry_id} before review: {summary}"
        )

    if not reviews:
        raise AliasMapReviewError("At least one row review is required")

    chain_verdict = verify_judgement_chain(store.root)
    if not chain_verdict.ok:
        raise JudgementAppendError(
            f"refusing to review against broken judgement chain at {chain_verdict.first_broken}: {chain_verdict.reason}"
        )

    proposer_actor = resolve_alias_proposer(store.root, snapshot.registry_id, proposer=proposer)
    if proposer_actor is None:
        raise JudgementInvalidError(
            f"Proposer actor is required for D5 independence check on registry {snapshot.registry_id}: "
            f"pass proposer or record a {ALIAS_BUILD_STEP} judgement first"
        )
    reviewer_actor = _normalize_actor(reviewer)

    entries_by_ref = _entries_by_ref(snapshot.alias_map)
    baseline_reg_id = baseline_snap.registry_id if baseline_snap is not None else None
    changed_refs: set[str] | None = None
    if baseline_snap is not None and only_changed:
        diff = diff_alias_maps(snapshot.alias_map, baseline_snap.alias_map)
        changed_refs = set(diff.changed_refs)

    existing = read_judgements(store.root)
    existing_by_id = {r.id: r for r in existing}
    already_superseded = {r.supersedes: r.id for r in existing if r.supersedes}

    # Atomic batch pre-validation before any ledger append.
    seen_refs: set[str] = set()
    batch_ids: set[str] = set()
    batch_supersedes: set[str] = set()
    staged_payloads: list[dict[str, Any]] = []

    for item in reviews:
        row_rev = item if isinstance(item, AliasRowReview) else AliasRowReview.from_dict(item)
        if row_rev.ref in seen_refs:
            raise AliasMapReviewError(f"Duplicate review ref {row_rev.ref!r} in batch")
        seen_refs.add(row_rev.ref)
        if row_rev.ref not in entries_by_ref:
            raise AliasMapReviewError(
                f"Review ref {row_rev.ref!r} is not present in registry {snapshot.registry_id}"
            )
        if changed_refs is not None and row_rev.ref not in changed_refs:
            raise AliasMapReviewError(
                f"Review ref {row_rev.ref!r} is unchanged relative to baseline {baseline_reg_id}"
            )

        payload = _build_review_payload(
            registry_id=snapshot.registry_id,
            entry=entries_by_ref[row_rev.ref],
            review_item=row_rev,
            reviewer_actor=reviewer_actor,
        )
        rec = parse_judgement(payload)
        validate_judgement_for_step(rec, ALIAS_REVIEW_STEP, not_actor=proposer_actor)

        if rec.id in existing_by_id or rec.id in batch_ids:
            raise JudgementConflictError(
                f"judgement {rec.id} is already recorded or duplicated in batch"
            )
        batch_ids.add(rec.id)

        if rec.supersedes:
            target = existing_by_id.get(rec.supersedes)
            if target is None:
                raise JudgementInvalidError(
                    f"supersedes names {rec.supersedes}, which is not recorded"
                )
            if (target.step, target.subject) != (rec.step, rec.subject):
                raise JudgementInvalidError(
                    f"supersedes must name a record with the same step and subject; {rec.supersedes} has "
                    f"step {target.step} and subject {target.subject!r}"
                )
            if rec.supersedes in already_superseded or rec.supersedes in batch_supersedes:
                raise JudgementConflictError(
                    f"{rec.supersedes} is already superseded; one record cannot be superseded twice"
                )
            batch_supersedes.add(rec.supersedes)

        staged_payloads.append(payload)

    recorded: list[JudgementRecord] = []
    for payload in staged_payloads:
        rec = append_judgement(store.root, payload, mirror=mirror)
        verified = validate_recorded_judgement(
            store.root,
            rec.id,
            ALIAS_REVIEW_STEP,
            not_actor=proposer_actor,
        )
        recorded.append(verified)

    return AliasReviewResult(
        registry_id=snapshot.registry_id,
        proposer=proposer_actor,
        reviewer=reviewer_actor,
        recorded=tuple(recorded),
        lint_result=lint_res,
        baseline_registry_id=baseline_snap.registry_id if baseline_snap is not None else None,
    )


def _resolve_alias_review_mode_state(mode_state_path: Path | str | None = None) -> tuple[str, str]:
    if mode_state_path is not None:
        data = load_gate_mode_state(mode_state_path)
        return str(data["ladder"]["current_stage"]), str(data["feature"]["version"])
    mdir = _default_repo_mode_state_dir(Path.cwd())
    if mdir is not None:
        candidate = mdir / "parity.alias_review.toml"
        if candidate.is_file():
            data = load_gate_mode_state(candidate)
            return str(data["ladder"]["current_stage"]), str(data["feature"]["version"])
    return DEFAULT_ALIAS_REVIEW_STAGE, DEFAULT_ALIAS_REVIEW_VERSION


def _stored_review_valid_on_read(rec: JudgementRecord) -> str | None:
    if rec.step != ALIAS_REVIEW_STEP:
        return f"judgement {rec.id} has step {rec.step!r}, expected {ALIAS_REVIEW_STEP!r}"
    if not rec.subject.strip():
        return f"judgement {rec.id} missing subject"
    if rec.choice not in REVIEW_CHOICES:
        return f"judgement {rec.id} has invalid review choice {rec.choice!r}"
    if not rec.rationale.strip():
        return f"judgement {rec.id} missing rationale"
    if not rec.created_at.strip():
        return f"judgement {rec.id} missing created_at"
    if rec.actor.kind not in ("agent", "person") or not rec.actor.name.strip():
        return f"judgement {rec.id} has invalid actor"
    if rec.actor.kind == "agent" and not (
        rec.actor.session_id.strip() or rec.actor.dispatch_id.strip()
    ):
        return f"judgement {rec.id} agent actor lacks session_id and dispatch_id"
    return None


def _classify_row(
    *,
    store_root: Path,
    registry_id: str,
    entry: AliasEntry,
    active_reviews: Sequence[JudgementRecord],
    all_reviews: Sequence[JudgementRecord],
    proposer_actor: JudgementActor | None,
    require_proposer: bool,
    chain_ok: bool,
) -> AliasRowReviewStatus:
    row_sha = alias_row_sha256(entry)
    sha16 = row_sha[:16]
    subject = alias_row_subject(registry_id, entry)
    matching_active = [r for r in active_reviews if r.subject == subject]

    if matching_active:
        ids = tuple(r.id for r in matching_active)
        latest = matching_active[-1]

        for rec in matching_active:
            read_err = _stored_review_valid_on_read(rec)
            if read_err is not None:
                return AliasRowReviewStatus(
                    ref=entry.ref,
                    row_sha256=row_sha,
                    subject=subject,
                    status="invalid_judgement",
                    latest_choice=latest.choice,
                    judgement_ids=ids,
                    reason=read_err,
                )

        if proposer_actor is not None:
            for rec in matching_active:
                try:
                    actor = _normalize_actor(rec.actor)
                except JudgementInvalidError as exc:
                    return AliasRowReviewStatus(
                        ref=entry.ref,
                        row_sha256=row_sha,
                        subject=subject,
                        status="invalid_judgement",
                        latest_choice=latest.choice,
                        judgement_ids=ids,
                        reason=str(exc),
                    )
                why_same = independence_problem(actor, proposer_actor)
                if why_same:
                    return AliasRowReviewStatus(
                        ref=entry.ref,
                        row_sha256=row_sha,
                        subject=subject,
                        status="same_actor",
                        latest_choice=latest.choice,
                        judgement_ids=ids,
                        reason=(
                            f"judgement {rec.id} violates D5: reviewer and proposer are the same actor "
                            f"({why_same})"
                        ),
                    )
                if chain_ok:
                    try:
                        validate_recorded_judgement(
                            store_root,
                            rec.id,
                            ALIAS_REVIEW_STEP,
                            not_actor=proposer_actor,
                        )
                    except JudgementError as exc:
                        return AliasRowReviewStatus(
                            ref=entry.ref,
                            row_sha256=row_sha,
                            subject=subject,
                            status="invalid_judgement",
                            latest_choice=latest.choice,
                            judgement_ids=ids,
                            reason=str(exc),
                        )
        elif require_proposer:
            return AliasRowReviewStatus(
                ref=entry.ref,
                row_sha256=row_sha,
                subject=subject,
                status="proposer_missing",
                latest_choice=latest.choice,
                judgement_ids=ids,
                reason="proposer actor could not be resolved for D5 independence check",
            )

        if any(r.choice == "reject" for r in matching_active):
            rejected = next(r for r in reversed(matching_active) if r.choice == "reject")
            return AliasRowReviewStatus(
                ref=entry.ref,
                row_sha256=row_sha,
                subject=subject,
                status="rejected",
                latest_choice=latest.choice,
                judgement_ids=ids,
                reason=f"active reject judgement {rejected.id}",
            )
        if latest.choice == "comment":
            return AliasRowReviewStatus(
                ref=entry.ref,
                row_sha256=row_sha,
                subject=subject,
                status="commented",
                latest_choice=latest.choice,
                judgement_ids=ids,
                reason=f"un-superseded comment judgement {latest.id}",
            )
        if latest.choice == "accept":
            return AliasRowReviewStatus(
                ref=entry.ref,
                row_sha256=row_sha,
                subject=subject,
                status="accepted",
                latest_choice=latest.choice,
                judgement_ids=ids,
            )

    stale_ids: list[str] = []
    for rec in all_reviews:
        parsed = parse_alias_row_subject(rec.subject)
        if parsed is None:
            continue
        _rec_reg, rec_ref, rec_sha16 = parsed
        if rec_ref == entry.ref and rec_sha16 != sha16:
            stale_ids.append(rec.id)

    if stale_ids:
        return AliasRowReviewStatus(
            ref=entry.ref,
            row_sha256=row_sha,
            subject=subject,
            status="stale",
            stale_judgement_ids=tuple(stale_ids),
            reason=f"row content changed since prior review(s): {', '.join(stale_ids)}",
        )

    return AliasRowReviewStatus(
        ref=entry.ref,
        row_sha256=row_sha,
        subject=subject,
        status="unreviewed",
        reason="no active review judgement for this row",
    )


def _resolve_target_entries(
    snapshot_entries: tuple[AliasEntry, ...],
    *,
    family: str,
    entries: Sequence[AliasEntry | Mapping[str, Any]] | None,
    alias_map_path: Path | str | None,
) -> tuple[AliasEntry, ...]:
    if entries is not None and alias_map_path is not None:
        raise AliasMapReviewError("Pass either 'entries' or 'alias_map_path', not both")
    if alias_map_path is not None:
        norm_family = normalize_family_name(family) if family else None
        load_family = norm_family if (norm_family and norm_family in AMINO_FAMILY_SPECS) else None
        return load_alias_map(alias_map_path, family=load_family)
    if entries is not None:
        return tuple(sorted((_coerce_entry(e) for e in entries), key=lambda e: e.ref))
    return snapshot_entries


def check_alias_review(
    registry_id: str,
    *,
    baseline_registry_id: str | None = None,
    entries: Sequence[AliasEntry | Mapping[str, Any]] | None = None,
    alias_map_path: Path | str | None = None,
    proposer: JudgementActor | Mapping[str, Any] | None = None,
    require_proposer: bool = False,
    expected_targets: AbstractSet[str] | None = None,
    not_plumbed: AbstractSet[str] | None = None,
    allowlist_scoped_targets: AbstractSet[str] | None = None,
    deferred_ids: AbstractSet[str] | None = None,
    extension_prefix: str | None = None,
    proving_outcomes: Mapping[str, bool] | AbstractSet[str] | None = None,
    require_notes: bool = True,
    require_tests: bool = True,
    enforce_inert_prefix: bool = True,
    strict: bool | None = None,
    mode_state_path: Path | str | None = None,
    shadow_log_dir: Path | str | None = None,
    emit_shadow: bool = False,
    parity_store: Path | str | None = None,
) -> AliasReviewCheckResult:
    """Purely read-only PF5 ``alias_review`` check (supports shadow verdict isolation)."""
    store, _res = require_parity_store(explicit=parity_store or None)
    snapshot = load_registry(store, registry_id)
    baseline_snap = load_registry(store, baseline_registry_id) if baseline_registry_id else None

    target_entries = _resolve_target_entries(
        snapshot.alias_map,
        family=snapshot.family,
        entries=entries,
        alias_map_path=alias_map_path,
    )
    entries_by_ref = _entries_by_ref(target_entries)
    diff = diff_alias_maps(
        target_entries,
        baseline_snap.alias_map if baseline_snap is not None else None,
    )
    target_refs = diff.changed_refs if baseline_snap is not None else tuple(sorted(entries_by_ref))

    lint_res = lint_alias_map(
        target_entries,
        surface=snapshot.surface,
        expected_targets=expected_targets,
        not_plumbed=not_plumbed,
        allowlist_scoped_targets=allowlist_scoped_targets,
        deferred_ids=deferred_ids,
        extension_prefix=extension_prefix,
        proving_outcomes=proving_outcomes,
        require_notes=require_notes,
        require_tests=require_tests,
        enforce_inert_prefix=enforce_inert_prefix,
    )

    chain_ok = True
    chain_reason = ""
    all_judgements: list[JudgementRecord] = []
    try:
        verdict = verify_judgement_chain(store.root)
        chain_ok = verdict.ok
        if not verdict.ok:
            chain_reason = f"broken at {verdict.first_broken}: {verdict.reason}"
    except (JudgementError, ParityLedgerError, OSError, ValueError) as exc:
        chain_ok = False
        chain_reason = str(exc)

    if chain_ok:
        try:
            all_judgements = read_judgements(store.root)
        except (JudgementError, ParityLedgerError, OSError, ValueError) as exc:
            chain_ok = False
            chain_reason = str(exc)

    proposer_actor: JudgementActor | None = None
    if chain_ok:
        proposer_actor = resolve_alias_proposer(
            store.root,
            snapshot.registry_id,
            proposer=proposer,
        )
    elif proposer is not None:
        proposer_actor = _normalize_actor(proposer)

    superseded_ids = {r.supersedes for r in all_judgements if r.supersedes}
    all_reviews = [r for r in all_judgements if r.step == ALIAS_REVIEW_STEP]
    active_reviews = [r for r in all_reviews if r.id not in superseded_ids]

    row_statuses = tuple(
        _classify_row(
            store_root=store.root,
            registry_id=snapshot.registry_id,
            entry=entries_by_ref[ref],
            active_reviews=active_reviews,
            all_reviews=all_reviews,
            proposer_actor=proposer_actor,
            require_proposer=require_proposer,
            chain_ok=chain_ok,
        )
        for ref in target_refs
    )
    flagged_rows = tuple(r for r in row_statuses if r.status != "accepted")

    proposer_ok = not (require_proposer and proposer_actor is None)
    ok = lint_res.ok and chain_ok and proposer_ok and (len(flagged_rows) == 0)
    status = "pass" if ok else "flagged"

    stage, feature_version = _resolve_alias_review_mode_state(mode_state_path)
    is_strict = strict if strict is not None else (stage == "enforce")
    exit_code = 0 if (ok or not is_strict) else 1

    shadow_emitted = False
    if emit_shadow or shadow_log_dir is not None:
        shadow_emitted = emit_gate_shadow_verdict(
            feature=ALIAS_REVIEW_FEATURE,
            subject_key=f"registry:{snapshot.registry_id}",
            verdict=ok,
            stage=stage,
            feature_version=feature_version,
            inputs_sha256=alias_map_sha256(target_entries),
            log_dir=shadow_log_dir,
            status=status,
            flagged_count=len(flagged_rows),
            lint_ok=lint_res.ok,
            chain_ok=chain_ok,
        )

    return AliasReviewCheckResult(
        ok=ok,
        status=status,
        exit_code=exit_code,
        stage=stage,
        strict=is_strict,
        registry_id=snapshot.registry_id,
        baseline_registry_id=baseline_snap.registry_id if baseline_snap is not None else None,
        lint_ok=lint_res.ok,
        lint_issues=lint_res.issues,
        chain_ok=chain_ok,
        chain_reason=chain_reason,
        proposer_checked=proposer_actor is not None,
        proposer=proposer_actor,
        diff=diff,
        rows=row_statuses,
        flagged_rows=flagged_rows,
        unchanged_refs=diff.unchanged,
        shadow_verdict_emitted=shadow_emitted,
    )
