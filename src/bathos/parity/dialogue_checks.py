"""Mechanical anti-rubber-stamping checks for declare-time HiTL dialogue (#4147).

Tier comparisons use :data:`bathos.parity.schema.DATA_TIER_RANK` exclusively.
Lexicographic string comparison of data-tier names is forbidden
(``"production_shape" < "toy"``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from bathos.errors import BathosErrorCode, ParityDialogueError
from bathos.parity.judgement import WRONG_IF_STEPS
from bathos.parity.provenance import _is_clean_room_decl
from bathos.parity.schema import DATA_TIER_RANK

ElicitationTier = Literal["F0", "F1", "F2"]

# Published stopword set used by the low-entropy check. Tokens are case-folded.
PUBLISHED_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "by",
        "from",
        "as",
        "at",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "we",
        "our",
        "they",
        "their",
        "not",
        "no",
        "yes",
        "do",
        "does",
        "did",
        "so",
        "than",
        "too",
        "very",
        "just",
        "also",
        "into",
        "over",
        "after",
        "before",
        "about",
        "because",
        "while",
        "during",
        "via",
        "per",
        "any",
        "all",
        "each",
        "some",
        "such",
        "only",
        "own",
        "same",
        "other",
        "more",
        "most",
        "can",
        "could",
        "should",
        "would",
        "may",
        "might",
        "must",
        "will",
        "shall",
        "have",
        "has",
        "had",
        "having",
    }
)

# Spec-stated machine epsilons (not numpy finfo) for the unified headroom threshold.
EPS_DTYPE: dict[str, float] = {
    "float16": 9.77e-4,
    "bfloat16": 7.81e-3,
    "float32": 1.19e-7,
    "float64": 2.22e-16,
    "<f2": 9.77e-4,
    "<f4": 1.19e-7,
    "<f8": 2.22e-16,
}

_TOKEN_RE = re.compile(r"[A-Za-z0-9_.<>=+-]+")
_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_COMPARATOR_RE = re.compile(
    r"(>=|<=|!=|==|>|<|\bexceeds?\b|\babove\b|\bbelow\b)",
    re.IGNORECASE,
)
_OBSERVABLE_RE = re.compile(
    r"(\brank order flips\b|\brank[- ]order\b|\bulp\b|\batol\b|\brtol\b|"
    r"\bmismatch\b|\bdiverg|\bflips?\b|\bthreshold\b|\binvariant\b)",
    re.IGNORECASE,
)
_TIER_RANK: dict[str, int] = {"F0": 0, "F1": 1, "F2": 2}
_ALIAS_SAFE_WAIVER_CODES = frozenset({"exclusion", "refused_by_design"})
_TAUTOLOGY_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bif it fails\b", re.IGNORECASE),
    re.compile(r"\bif parity is bad\b", re.IGNORECASE),
    re.compile(r"\bif numbers do not match\b", re.IGNORECASE),
    re.compile(r"\bif the test fails\b", re.IGNORECASE),
    re.compile(r"\bif the check fails\b", re.IGNORECASE),
    re.compile(r"\bif something goes wrong\b", re.IGNORECASE),
    re.compile(r"\bif results? (are|is) wrong\b", re.IGNORECASE),
)
_GENERIC_WHY = frozenset(
    {
        "",
        "n/a",
        "na",
        "none",
        "todo",
        "tbd",
        "placeholder",
        "because",
        "other",
        "skip",
    }
)
_OWNER_STATED_KINDS = frozenset(
    {"within_tolerance", "distributional", "behavioural", "approximate"}
)
_BATCH_ACCEPT = frozenset({"a", "accept all", "accept-all", "all", "approve all"})


@dataclass
class ExceptionItem:
    """One dialogue exception or advisory warning."""

    code: str
    message: str
    facet: str = ""
    blocking: bool = True
    bucket: str = "EXCEPTION_REQUIRED"


@dataclass
class CheckReport:
    """Aggregate result of the anti-rubber-stamp gate."""

    ok: bool
    items: list[ExceptionItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> list[ExceptionItem]:
        return [i for i in self.items if i.blocking]


@dataclass
class TierClassification:
    """Elicitation tier plus advisory warnings (for example ``suspicious_control_flag``)."""

    tier: ElicitationTier
    warnings: list[str] = field(default_factory=list)


def headroom_threshold(dtype: str) -> float:
    """Unified loose-tolerance threshold: ``max(1e-2, 1e4 * eps_dtype)``."""
    eps = EPS_DTYPE.get(str(dtype).strip().lower(), EPS_DTYPE["float32"])
    return max(1e-2, 1e4 * eps)


def _as_list(value: object) -> list[Any]:
    if isinstance(value, list):
        return value
    return []


def _as_mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    return {}


def _tokens(text: str) -> list[str]:
    return [t.casefold() for t in _TOKEN_RE.findall(text or "")]


def _content_tokens(text: str) -> list[str]:
    return [t for t in _tokens(text) if t not in PUBLISHED_STOPWORDS]


def _has_technical_or_numeric(text: str) -> bool:
    """True when *text* names a comparator or an observable/domain condition.

    Bare digits are not enough: ``if the test fails 1`` stays tautological.
    """
    blob = text or ""
    return bool(_COMPARATOR_RE.search(blob) or _OBSERVABLE_RE.search(blob))


def has_falsifiable_wrong_if_token(text: str) -> bool:
    """True when *text* names a comparator, quantity, or failure token."""
    return _has_technical_or_numeric(text)


def normalize_clone_text(text: str) -> str:
    """Case-, whitespace-, and punctuation-normalized form used for clone detection."""
    folded = (text or "").casefold()
    stripped = _PUNCT_RE.sub(" ", folded)
    return re.sub(r"\s+", " ", stripped).strip()


def elicitation_tier_rank(tier: str) -> int:
    return _TIER_RANK.get(str(tier), -1)


def resolve_requested_tier(classified: str, requested: str) -> str:
    """Apply ``--tier``. Downgrades that skip F1/F2 enforcement are refused."""
    if requested in ("", "auto"):
        return classified
    if requested not in _TIER_RANK:
        raise ParityDialogueError(
            f"unknown elicitation tier {requested!r}; expected F0, F1, F2, or auto",
            code=BathosErrorCode.INVALID_PARAM,
        )
    if elicitation_tier_rank(requested) < elicitation_tier_rank(classified):
        raise ParityDialogueError(
            f"--tier {requested} downgrades classified {classified} and would skip "
            "F1/F2 enforcement",
            code=BathosErrorCode.INVALID_PARAM,
            facet="tier",
        )
    return requested


def _trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", " ", (text or "").casefold()).strip()
    if len(compact) < 3:
        return {compact} if compact else set()
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def trigram_jaccard(left: str, right: str) -> float:
    """Character-trigram Jaccard similarity of two strings."""
    return _jaccard(_trigrams(left), _trigrams(right))


def token_jaccard(left: str, right: str) -> float:
    """Token Jaccard similarity of two strings."""
    return _jaccard(set(_tokens(left)), set(_tokens(right)))


def _max_data_tier_rank(decl: Mapping[str, Any]) -> int:
    ranks: list[int] = []
    for cell in _as_list(decl.get("cell_plan")):
        if not isinstance(cell, Mapping):
            continue
        tier = str(cell.get("data_tier") or "")
        if tier in DATA_TIER_RANK:
            ranks.append(DATA_TIER_RANK[tier])
    return max(ranks) if ranks else -1


def _is_clean_room(decl: Mapping[str, Any]) -> bool:
    """True for schema/provenance clean-room markers, including L1/L2-hook/L2-os."""
    return _is_clean_room_decl(decl)


def _has_owner_stated_tolerance(decl: Mapping[str, Any]) -> bool:
    for tol in _as_list(decl.get("tolerance")):
        if isinstance(tol, Mapping) and tol.get("basis") == "owner_stated":
            return True
    return False


def _has_incompatibility(decl: Mapping[str, Any]) -> bool:
    for cell in _as_list(decl.get("cell_plan")):
        if isinstance(cell, Mapping) and cell.get("incompatibility"):
            return True
    return False


def _has_policy_difference(decl: Mapping[str, Any]) -> bool:
    for key in ("discrepancy", "discrepancies"):
        for row in _as_list(decl.get(key)):
            if isinstance(row, Mapping) and row.get("kind") == "policy_difference":
                return True
    return False


def _loose_owner_stated(decl: Mapping[str, Any]) -> bool:
    for tol in _as_list(decl.get("tolerance")):
        if not isinstance(tol, Mapping) or tol.get("basis") != "owner_stated":
            continue
        thresh = headroom_threshold(str(tol.get("dtype") or "float32"))
        for key in ("atol", "rtol"):
            raw = tol.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > thresh:
                return True
    return False


def _reference_self_check(decl: Mapping[str, Any]) -> bool:
    impl_repo = str(_as_mapping(decl.get("implementation")).get("repo") or "").strip()
    refs = [r for r in _as_list(decl.get("reference")) if isinstance(r, Mapping)]
    if not refs:
        return False
    for ref in refs:
        kind = str(ref.get("kind") or "")
        ident = _as_mapping(ref.get("identity"))
        ref_repo = str(ident.get("repo") or "").strip()
        if kind == "in_house" or ref.get("in_house") is True:
            return True
        if impl_repo and ref_repo and impl_repo == ref_repo:
            return True
    return False


def _alias_map_proves_waiver(decl: Mapping[str, Any], waiver: Mapping[str, Any]) -> bool:
    """True when exclusion/refused waiver cites proved alias-map provenance."""
    code = str(waiver.get("reason_code") or "")
    if code not in _ALIAS_SAFE_WAIVER_CODES:
        return False
    waiver_sha = str(waiver.get("alias_map_sha256") or "").strip()
    waiver_ref = str(waiver.get("alias_ref") or "").strip()
    registry = _as_mapping(decl.get("registry"))
    registry_sha = str(registry.get("alias_map_sha256") or "").strip()
    raw_alias = decl.get("alias_map")
    alias_rows: list[Any] = []
    if isinstance(raw_alias, list):
        alias_rows = raw_alias
    elif isinstance(raw_alias, Mapping):
        nested = raw_alias.get("rows") or raw_alias.get("entries")
        alias_rows = nested if isinstance(nested, list) else [raw_alias]
    proved = False
    for row in alias_rows:
        if not isinstance(row, Mapping):
            continue
        reason = str(row.get("reason") or row.get("reason_code") or row.get("equivalence") or "")
        mapped = "refused_by_design" if reason == "refused" else reason
        if mapped == code:
            proved = True
            break
        ref = str(row.get("ref") or row.get("id") or row.get("alias_ref") or "")
        if waiver_ref and ref and waiver_ref == ref and mapped in _ALIAS_SAFE_WAIVER_CODES:
            proved = True
            break
    if waiver_sha and registry_sha and waiver_sha == registry_sha and (proved or bool(alias_rows)):
        return True
    return proved


def classify_elicitation(decl: Mapping[str, Any]) -> TierClassification:
    """Classify *decl* as F0, F1, or F2 using :data:`DATA_TIER_RANK`."""
    warnings: list[str] = []
    parity = _as_mapping(decl.get("parity"))
    mode = str(parity.get("mode") or "")
    control = bool(parity.get("control", False))
    badge = str(parity.get("badge_min_tier") or "")
    components = [c for c in _as_list(decl.get("component")) if isinstance(c, Mapping)]
    references = [r for r in _as_list(decl.get("reference")) if isinstance(r, Mapping)]
    waivers = [w for w in _as_list(decl.get("waiver")) if isinstance(w, Mapping)]
    uses = [u for u in _as_list(decl.get("use")) if isinstance(u, Mapping)]

    f2 = False
    if _is_clean_room(decl):
        f2 = True
    if any(str(r.get("kind") or "") == "chained_record" for r in references):
        f2 = True
    for waiver in waivers:
        code = str(waiver.get("reason_code") or "")
        if code in _ALIAS_SAFE_WAIVER_CODES:
            if not _alias_map_proves_waiver(decl, waiver):
                f2 = True
        else:
            f2 = True
    if _has_incompatibility(decl):
        f2 = True
    if _has_policy_difference(decl):
        f2 = True
    if _loose_owner_stated(decl):
        f2 = True
    if f2:
        return TierClassification(tier="F2", warnings=warnings)

    toy_rank = DATA_TIER_RANK["toy"]
    prod_rank = DATA_TIER_RANK["production_shape"]
    max_rank = _max_data_tier_rank(decl)
    owner_stated_kind = any(
        str(u.get("parity_kind") or "") in _OWNER_STATED_KINDS for u in uses
    ) and _has_owner_stated_tolerance(decl)

    f1 = False
    if mode == "confirmatory" and (
        (max_rank >= prod_rank)
        or len(components) > 1
        or len(references) > 1
        or owner_stated_kind
    ):
        f1 = True

    self_check = _reference_self_check(decl)
    if control and not self_check:
        warnings.append("suspicious_control_flag")
        f1 = True

    f0 = (
        mode == "exploratory"
        or (control and self_check)
        or (
            max_rank <= toy_rank
            and len(components) <= 1
            and not _is_clean_room(decl)
            and not waivers
            and not _has_incompatibility(decl)
            and not _has_owner_stated_tolerance(decl)
        )
    )

    # Anti-downgrade: confirmatory + production_shape badge never enters F0.
    if mode == "confirmatory" and badge == "production_shape":
        f0 = False
        if not f1:
            f1 = True

    if f1:
        return TierClassification(tier="F1", warnings=warnings)
    if f0:
        return TierClassification(tier="F0", warnings=warnings)
    # Default confirmatory records that missed F0 predicates land in F1.
    if mode == "confirmatory":
        return TierClassification(tier="F1", warnings=warnings)
    return TierClassification(tier="F0", warnings=warnings)


def classify_elicitation_tier(decl: Mapping[str, Any]) -> ElicitationTier:
    """Return ``F0``, ``F1``, or ``F2`` for *decl*."""
    return classify_elicitation(decl).tier


def _judgement_mapping(record: Mapping[str, Any]) -> Mapping[str, Any]:
    if set(record) == {"judgement"} and isinstance(record.get("judgement"), Mapping):
        inner = record["judgement"]
        if isinstance(inner, Mapping):
            return inner
    return record


def check_owner_attestation(
    judgements: Sequence[Mapping[str, Any]],
    *,
    tier: str,
    newly_synthesized: bool,
    stdin_isatty: bool,
    answers_supplied: bool,
    agent_session: bool = False,
    owner_confirmed: bool = False,
    decl: Mapping[str, Any] | None = None,
) -> list[ExceptionItem]:
    """Refuse agent-forged person actors and unattested new F1/F2 commitments.

    Non-TTY replay of already-stored judgements is preserved: when
    *newly_synthesized* is false the check is a no-op.
    """
    items: list[ExceptionItem] = []
    if not newly_synthesized:
        return items

    sensitive_f1_steps = {
        "set_tolerance",
        "waive_cell",
        "resolve_discrepancy",
        "select_authoritative_source",
    }
    needs_owner = tier == "F2"
    if tier == "F1" and decl is not None:
        if _has_owner_stated_tolerance(decl) or _as_list(decl.get("waiver")):
            needs_owner = True
        if len(_as_list(decl.get("reference"))) > 1:
            needs_owner = True
    if tier not in {"F1", "F2"}:
        needs_owner = False

    for raw in judgements:
        rec = _judgement_mapping(raw)
        actor = _as_mapping(rec.get("actor"))
        kind = str(actor.get("kind") or "")
        step = str(rec.get("step") or "")
        person_from_answers = kind == "person" and answers_supplied and not owner_confirmed
        if kind == "person" and (person_from_answers or agent_session or not stdin_isatty):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.AGENT_IMPERSONATION_REFUSED.value,
                    message=(
                        f"judgement {rec.get('id', '')} supplies actor.kind='person' "
                        "outside an interactive TTY owner session"
                    ),
                    facet=step or "judgement",
                )
            )
            continue
        step_needs = tier in {"F1", "F2"} and (
            needs_owner or (tier == "F1" and step in sensitive_f1_steps)
        )
        if step_needs and (
            kind != "person" or not stdin_isatty or not owner_confirmed
        ):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.OWNER_ATTESTATION_REQUIRED.value,
                    message=(
                        f"newly synthesized {tier} judgement {rec.get('id', '')} "
                        f"({step}) requires interactive owner attestation"
                    ),
                    facet=step or "judgement",
                )
            )
    return items


def _low_entropy(text: str, *, wrong_if: bool) -> bool:
    if wrong_if and has_falsifiable_wrong_if_token(text):
        return False
    content = _content_tokens(text)
    if len(content) >= 3:
        return False
    return not _has_technical_or_numeric(text)


def check_judgement_entropy_and_clones(
    judgements: Sequence[Mapping[str, Any]],
) -> list[ExceptionItem]:
    """Refuse low-entropy prose, cloned rationale/wrong_if, and duplicate why_set_aside."""
    items: list[ExceptionItem] = []
    by_rationale: dict[str, set[str]] = {}
    by_wrong_if: dict[str, set[str]] = {}

    for raw in judgements:
        rec = _judgement_mapping(raw)
        subject = str(rec.get("subject") or rec.get("id") or "")
        rationale = str(rec.get("rationale") or "")
        wrong_if = str(rec.get("wrong_if") or "")
        step = str(rec.get("step") or "")

        if rationale and _low_entropy(rationale, wrong_if=False):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.JUDGEMENT_LOW_ENTROPY.value,
                    message=f"rationale for {subject or step} is low-entropy",
                    facet=step or "judgement",
                )
            )
        if wrong_if and _low_entropy(wrong_if, wrong_if=True):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.JUDGEMENT_LOW_ENTROPY.value,
                    message=f"wrong_if for {subject or step} is low-entropy",
                    facet=step or "judgement",
                )
            )
        if rationale and wrong_if:
            sim = max(trigram_jaccard(rationale, wrong_if), token_jaccard(rationale, wrong_if))
            if sim > 0.75:
                items.append(
                    ExceptionItem(
                        code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                        message=(
                            f"rationale and wrong_if for {subject or step} are clones "
                            f"(similarity {sim:.2f} > 0.75)"
                        ),
                        facet=step or "judgement",
                    )
                )
        if rationale:
            by_rationale.setdefault(normalize_clone_text(rationale), set()).add(subject)
        if wrong_if:
            by_wrong_if.setdefault(normalize_clone_text(wrong_if), set()).add(subject)

        alts = rec.get("alternatives") or []
        seen_why: dict[str, int] = {}
        if isinstance(alts, list):
            for alt in alts:
                if not isinstance(alt, Mapping):
                    continue
                why = str(alt.get("why_set_aside") or "").strip()
                folded = why.casefold()
                if folded in _GENERIC_WHY:
                    items.append(
                        ExceptionItem(
                            code=BathosErrorCode.JUDGEMENT_LOW_ENTROPY.value,
                            message=f"alternatives.why_set_aside is empty or generic: {why!r}",
                            facet=step or "judgement",
                        )
                    )
                seen_why[folded] = seen_why.get(folded, 0) + 1
            for why, count in seen_why.items():
                if why and count > 1:
                    items.append(
                        ExceptionItem(
                            code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                            message="duplicate alternatives.why_set_aside across options",
                            facet=step or "judgement",
                        )
                    )

    rationale_rows = [
        (
            str(_judgement_mapping(raw).get("subject") or _judgement_mapping(raw).get("id") or ""),
            str(_judgement_mapping(raw).get("rationale") or ""),
        )
        for raw in judgements
    ]
    wrong_rows = [
        (
            str(_judgement_mapping(raw).get("subject") or _judgement_mapping(raw).get("id") or ""),
            str(_judgement_mapping(raw).get("wrong_if") or ""),
        )
        for raw in judgements
    ]
    for text, subjects in by_rationale.items():
        if text and len(subjects) >= 2:
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                    message="identical rationale appears across distinct subjects",
                    facet="judgement",
                )
            )
    for text, subjects in by_wrong_if.items():
        if text and len(subjects) >= 2:
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                    message="identical wrong_if appears across distinct subjects",
                    facet="judgement",
                )
            )
    for i, (subj_a, text_a) in enumerate(rationale_rows):
        if not text_a:
            continue
        for subj_b, text_b in rationale_rows[i + 1 :]:
            if not text_b or subj_a == subj_b:
                continue
            sim = max(
                trigram_jaccard(normalize_clone_text(text_a), normalize_clone_text(text_b)),
                token_jaccard(normalize_clone_text(text_a), normalize_clone_text(text_b)),
            )
            if sim > 0.75 and normalize_clone_text(text_a) != normalize_clone_text(text_b):
                items.append(
                    ExceptionItem(
                        code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                        message=(
                            "near-identical rationale appears across distinct subjects "
                            f"(similarity {sim:.2f} > 0.75)"
                        ),
                        facet="judgement",
                    )
                )
    for i, (subj_a, text_a) in enumerate(wrong_rows):
        if not text_a:
            continue
        for subj_b, text_b in wrong_rows[i + 1 :]:
            if not text_b or subj_a == subj_b:
                continue
            sim = max(
                trigram_jaccard(normalize_clone_text(text_a), normalize_clone_text(text_b)),
                token_jaccard(normalize_clone_text(text_a), normalize_clone_text(text_b)),
            )
            if sim > 0.75 and normalize_clone_text(text_a) != normalize_clone_text(text_b):
                items.append(
                    ExceptionItem(
                        code=BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value,
                        message=(
                            "near-identical wrong_if appears across distinct subjects "
                            f"(similarity {sim:.2f} > 0.75)"
                        ),
                        facet="judgement",
                    )
                )
    return items


def check_wrong_if_tautological(
    judgements: Sequence[Mapping[str, Any]],
) -> list[ExceptionItem]:
    """Refuse tautological ``wrong_if`` clauses on :data:`WRONG_IF_STEPS`."""
    items: list[ExceptionItem] = []
    for raw in judgements:
        rec = _judgement_mapping(raw)
        step = str(rec.get("step") or "")
        if step not in WRONG_IF_STEPS:
            continue
        wrong_if = str(rec.get("wrong_if") or "")
        tautological = any(p.search(wrong_if) for p in _TAUTOLOGY_RES)
        if tautological and not has_falsifiable_wrong_if_token(wrong_if):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.WRONG_IF_TAUTOLOGICAL.value,
                    message=f"wrong_if for {step} is tautological: {wrong_if!r}",
                    facet=step,
                )
            )
        elif wrong_if and not has_falsifiable_wrong_if_token(wrong_if) and tautological:
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.WRONG_IF_TAUTOLOGICAL.value,
                    message=f"wrong_if for {step} lacks an observable comparator",
                    facet=step,
                )
            )
        elif (
            wrong_if
            and not has_falsifiable_wrong_if_token(wrong_if)
            and len(_content_tokens(wrong_if)) < 3
        ):
            items.append(
                ExceptionItem(
                    code=BathosErrorCode.WRONG_IF_TAUTOLOGICAL.value,
                    message=(
                        f"wrong_if for {step} names no observable quantity, "
                        "comparator, or failure mode"
                    ),
                    facet=step,
                )
            )
    return items


def check_tolerance_headroom(decl: Mapping[str, Any]) -> list[ExceptionItem]:
    """Return blocking EXCEPTION_REQUIRED items for loose ``owner_stated`` tolerances."""
    items: list[ExceptionItem] = []
    for tol in _as_list(decl.get("tolerance")):
        if not isinstance(tol, Mapping) or tol.get("basis") != "owner_stated":
            continue
        dtype = str(tol.get("dtype") or "float32")
        thresh = headroom_threshold(dtype)
        tid = str(tol.get("id") or "")
        for key in ("atol", "rtol"):
            raw = tol.get(key)
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                continue
            if raw > thresh and math.isfinite(float(raw)):
                items.append(
                    ExceptionItem(
                        code=BathosErrorCode.TOLERANCE_HEADROOM_UNJUSTIFIED.value,
                        message=(
                            f"tolerance {tid} {key}={raw} exceeds headroom "
                            f"{thresh} for dtype {dtype}"
                        ),
                        facet="tolerance",
                    )
                )
    return items


def check_batch_rubber_stamp(
    answers: Mapping[str, Any] | Sequence[Any] | None,
    *,
    tier: str,
    exception_ids: Sequence[str],
) -> list[ExceptionItem]:
    """F2 refuses ``a`` / ``accept all`` on EXCEPTION_REQUIRED items."""
    items: list[ExceptionItem] = []
    if tier != "F2" or not exception_ids or answers is None:
        return items
    tokens: list[str] = []
    if isinstance(answers, Mapping):
        for key in ("batch", "answer", "response", "accept"):
            val = answers.get(key)
            if isinstance(val, str):
                tokens.append(val.strip().casefold())
        for val in answers.values():
            if isinstance(val, str):
                tokens.append(val.strip().casefold())
    elif isinstance(answers, Sequence) and not isinstance(answers, (str, bytes)):
        for val in answers:
            if isinstance(val, str):
                tokens.append(val.strip().casefold())
    if any(tok in _BATCH_ACCEPT for tok in tokens):
        items.append(
            ExceptionItem(
                code=BathosErrorCode.BATCH_RUBBER_STAMP_FORBIDDEN.value,
                message="F2 refuses batch-accept answers on EXCEPTION_REQUIRED items",
                facet="dialogue",
            )
        )
    return items


def check_velocity_anomaly(
    intervals_s: Sequence[float],
    *,
    edits: int = 0,
    tier: str = "F1",
) -> list[ExceptionItem]:
    """Advisory telemetry only: never hard-refuse a fast decisive human."""
    if len(intervals_s) < 3 or edits:
        return []
    ordered = sorted(float(x) for x in intervals_s)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    if median < 1.5:
        return [
            ExceptionItem(
                code="rubber_stamp_velocity_warning",
                message=(
                    "median inter-ruling interval is under 1.5s with zero edits; "
                    "advisory telemetry only"
                    + ("; F2 TTY asks for one confirmation" if tier == "F2" else "")
                ),
                facet="dialogue",
                blocking=False,
                bucket="SUGGESTED_CHECK",
            )
        ]
    return []


def run_anti_rubber_stamp_gate(
    decl: Mapping[str, Any],
    judgements: Sequence[Mapping[str, Any]],
    *,
    tier: str,
    newly_synthesized: bool,
    stdin_isatty: bool,
    answers_supplied: bool,
    agent_session: bool = False,
    owner_confirmed: bool = False,
    answers: Mapping[str, Any] | None = None,
    intervals_s: Sequence[float] | None = None,
    edits: int = 0,
) -> CheckReport:
    """Run every mechanical check. Blocking items fail closed."""
    items: list[ExceptionItem] = []
    items.extend(
        check_owner_attestation(
            judgements,
            tier=tier,
            newly_synthesized=newly_synthesized,
            stdin_isatty=stdin_isatty,
            answers_supplied=answers_supplied,
            agent_session=agent_session,
            owner_confirmed=owner_confirmed,
            decl=decl,
        )
    )
    items.extend(check_judgement_entropy_and_clones(judgements))
    items.extend(check_wrong_if_tautological(judgements))
    headroom = check_tolerance_headroom(decl)
    # Headroom is a dialogue exception. On F1/F2 an owner TTY attestation is
    # required; a plain answers["tolerance_headroom_ack"] cannot discharge it.
    ack_flag = bool(answers and answers.get("tolerance_headroom_ack"))
    owner_ack = ack_flag and (
        tier not in {"F1", "F2"} or (stdin_isatty and owner_confirmed and not agent_session)
    )
    if newly_synthesized and not owner_ack:
        items.extend(headroom)
    exception_ids = [i.code for i in items if i.blocking]
    items.extend(
        check_batch_rubber_stamp(answers, tier=tier, exception_ids=exception_ids or ["x"])
        if tier == "F2"
        else []
    )
    warnings: list[str] = []
    velocity = check_velocity_anomaly(intervals_s or [], edits=edits, tier=tier)
    for item in velocity:
        warnings.append(item.code)
        items.append(item)
    blocking = [i for i in items if i.blocking]
    return CheckReport(ok=not blocking, items=items, warnings=warnings)


def raise_if_blocked(report: CheckReport) -> None:
    """Raise :class:`ParityDialogueError` for the first blocking item."""
    if report.ok:
        return
    first = report.blocking[0]
    try:
        code = BathosErrorCode(first.code)
    except ValueError:
        code = BathosErrorCode.DOCUMENT_INVALID
    raise ParityDialogueError(first.message, code=code, facet=first.facet)
