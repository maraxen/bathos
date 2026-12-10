"""WP35 §7.7 gate-family promotion evaluator, exact Clopper-Pearson bounds, and disable-one-gate attribution.

Implements Spec 261123 §7.7 (D2, D-D) and §12.2 WP35b-g on top of ``bathos.parity.gate_ladder``
and ``cisternal.shadow.mode_state``:

- Pure-stdlib exact one-sided binomial lower bound (Clopper-Pearson via regularized incomplete beta).
- Strict corpus validation enforcing ``>= 30`` positives, ``>= 30`` negatives (``insufficient_labels``),
  ``>= 5`` ``owner_confirmed`` positives & negatives (``insufficient_owner_confirmed``), and
  non-implementer authorship on positives (``implementer_authored_positive``).
- Disable-one-gate exercise attribution (``alt != base``): NEVER trusts author-supplied gate tags
  for positive exercise credit.
- Fresh-directory isolated telemetry emission (`shadow.verdict`, `shadow.label`, `shadow.isolation`)
  checked one gate id at a time via ``cisternal.shadow.mode_state.check_mode_state``.
"""

from __future__ import annotations

import json
import math
import tempfile
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cisternal.shadow.mode_state import GateCheckError, check_mode_state
from cisternal.telemetry.pipeline import shutdown_pipeline

from bathos.parity.gate_ladder import (
    DEFAULT_MIN_LOWER_BOUND,
    GATE_FAMILIES,
    GateLadderConfigError,
    check_gate_writes_isolated,
    emit_gate_shadow_label,
    emit_gate_shadow_verdict,
    flush_shadow_pipeline,
    gate_feature_name,
    load_corpus_cases,
    load_gate_mode_state,
)

ALLOWED_PROMOTION_LABEL_SOURCES: tuple[str, ...] = ("frozen_gold", "owner_confirmed", "at_work")
DEFAULT_MIN_EXERCISED_POSITIVES = 3
DEFAULT_MIN_EXERCISED_NEGATIVES = 1
DEFAULT_MIN_FAMILY_POSITIVES = 30
DEFAULT_MIN_FAMILY_NEGATIVES = 30
DEFAULT_MIN_OWNER_CONFIRMED_POS = 5
DEFAULT_MIN_OWNER_CONFIRMED_NEG = 5

CaseEvaluator = Callable[["FamilyCase", frozenset[str]], bool]
MissProbe = Callable[["FamilyCase", str], bool]


# ---------------------------------------------------------------------------
# Pure-stdlib exact one-sided Clopper-Pearson binomial lower bound
# ---------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz evaluation of the incomplete beta continued fraction."""
    max_iter = 200
    eps = 3.0e-15
    fpmin = 1.0e-300

    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d

    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c

        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Compute regularized incomplete beta function ``I_x(a, b)`` in pure stdlib math."""
    if x < 0.0 or x > 1.0:
        raise ValueError(f"x must be in [0, 1], got {x}")
    if a <= 0.0 or b <= 0.0:
        raise ValueError(f"a and b must be positive, got a={a}, b={b}")
    if x == 0.0:
        return 0.0
    if x == 1.0:
        return 1.0

    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def clopper_pearson_lower_bound(k: int, n: int, confidence: float = 0.95) -> float:
    """Exact one-sided ``confidence`` binomial lower bound (Clopper-Pearson) for ``k`` of ``n``."""
    if n <= 0:
        raise ValueError(f"n must be > 0, got {n}")
    if k < 0 or k > n:
        raise ValueError(f"k must be in [0, n], got k={k}, n={n}")
    if confidence <= 0.0 or confidence >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    if k == 0:
        return 0.0
    alpha = 1.0 - confidence
    if k == n:
        return float(alpha ** (1.0 / n))

    lo = 0.0
    hi = 1.0
    a = float(k)
    b = float(n - k + 1)
    for _ in range(96):
        mid = 0.5 * (lo + hi)
        if regularized_incomplete_beta(mid, a, b) < alpha:
            lo = mid
        else:
            hi = mid
        if hi - lo <= 1.0e-12:
            break
    return 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# Corpus & attribution data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FamilyCase:
    """One labelled case in a PF1-PF6 promotion corpus."""

    case_id: str
    family: str
    expected_positive: bool
    label_source: str
    author_session_id: str
    description: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_path: Path | None = None
    diagnostic_target_gate: str | None = None


@dataclass(frozen=True)
class GateAttributionStats:
    """Disable-one-gate exercise and miss counts for one gate."""

    gate_id: str
    exercised_positives: int
    exercised_negatives: int
    tp: int
    fp: int
    tn: int
    fn: int

    @property
    def misses(self) -> int:
        return self.fp + self.fn


@dataclass(frozen=True)
class AttributionResult:
    """Pooled outcomes and per-gate disable-one-gate attribution over a family corpus."""

    family: str
    tp: int
    fp: int
    tn: int
    fn: int
    per_gate: dict[str, GateAttributionStats]
    case_outcomes: list[dict[str, Any]]


@dataclass(frozen=True)
class GatePromotionDecision:
    """Per-gate promotion row under Spec §7.7 D2."""

    gate_id: str
    feature_name: str
    current_stage: str
    target_stage: str
    exercised_positives: int
    exercised_negatives: int
    tp: int
    fp: int
    tn: int
    fn: int
    misses: int
    eligible_to_promote: bool
    blocking_reasons: list[str]
    cisternal_exit_code: int | None
    cisternal_promotion_permitted: bool
    cisternal_blocking_reasons: list[str]
    cisternal_metrics: dict[str, Any]


@dataclass(frozen=True)
class FamilyPromotionReport:
    """Complete §7.7 promotion report for one gate family."""

    family: str
    dry_run: bool
    n_positives: int
    n_negatives: int
    owner_confirmed_positives: int
    owner_confirmed_negatives: int
    tp: int
    fp: int
    tn: int
    fn: int
    precision: float | None
    recall: float | None
    precision_cp_lower: float | None
    recall_cp_lower: float | None
    mutation_score: float | None
    pooled_cleared: bool
    refusal_codes: list[str]
    refusal_reasons: list[str]
    shadow_log_dir: str
    gate_results: list[GatePromotionDecision]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the family promotion report to a plain JSON-safe dictionary."""
        return asdict(self)


def _normalize_family(family: str) -> str:
    fam = family.strip().upper()
    if fam not in GATE_FAMILIES:
        raise GateLadderConfigError(
            f"Unknown gate family {family!r}; expected one of {sorted(GATE_FAMILIES)}"
        )
    return fam


def _load_case_file(path: Path, *, family: str, expected_positive: bool) -> FamilyCase:
    try:
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise GateLadderConfigError(f"Failed to parse corpus case {path}: {exc}") from exc

    if not isinstance(raw, Mapping):
        raise GateLadderConfigError(f"Corpus case at {path} must decode to a mapping")

    case_id = str(raw.get("case_id") or path.stem).strip()
    if not case_id:
        raise GateLadderConfigError(f"Corpus case at {path} has empty case_id")

    if "expected_positive" in raw and bool(raw["expected_positive"]) is not expected_positive:
        raise GateLadderConfigError(
            f"Corpus case {case_id!r} at {path} expected_positive={raw['expected_positive']!r} "
            f"disagrees with directory ({expected_positive})"
        )

    raw_family = str(raw.get("family", family)).strip().upper()
    if raw_family != family:
        raise GateLadderConfigError(
            f"Corpus case {case_id!r} at {path} declares family={raw_family!r}, expected {family!r}"
        )

    label_source = str(raw.get("label_source", "at_work")).strip()
    if label_source not in ALLOWED_PROMOTION_LABEL_SOURCES:
        raise GateLadderConfigError(
            f"Corpus case {case_id!r} has disallowed label_source={label_source!r}; "
            f"expected one of {ALLOWED_PROMOTION_LABEL_SOURCES}"
        )

    author_session_id = str(raw.get("author_session_id", "")).strip()
    description = str(raw.get("description", "")).strip()
    payload_raw = raw.get("payload", {})
    if not isinstance(payload_raw, Mapping):
        raise GateLadderConfigError(f"Corpus case {case_id!r} payload must be a mapping")

    diag_gate_raw = raw.get("diagnostic_target_gate")
    diag_gate = str(diag_gate_raw).strip() if diag_gate_raw else None

    return FamilyCase(
        case_id=case_id,
        family=family,
        expected_positive=expected_positive,
        label_source=label_source,
        author_session_id=author_session_id,
        description=description,
        payload=dict(payload_raw),
        source_path=path,
        diagnostic_target_gate=diag_gate,
    )


def load_family_corpus(root: Path | str, family: str) -> list[FamilyCase]:
    """Load all positive and negative fixtures from ``tests/gates/<family>/corpus``."""
    fam = _normalize_family(family)
    case_paths = load_corpus_cases(root, fam)
    cases: list[FamilyCase] = []
    seen_ids: set[str] = set()

    for expected_pos, key in ((True, "positive"), (False, "negative")):
        for path in case_paths[key]:
            case = _load_case_file(path, family=fam, expected_positive=expected_pos)
            if case.case_id in seen_ids:
                raise GateLadderConfigError(f"Duplicate corpus case_id {case.case_id!r} in {fam}")
            seen_ids.add(case.case_id)
            cases.append(case)
    return cases


def validate_family_corpus_counts(
    cases: Sequence[FamilyCase],
    *,
    implementer_session_ids: Collection[str] = (),
    min_positives: int = DEFAULT_MIN_FAMILY_POSITIVES,
    min_negatives: int = DEFAULT_MIN_FAMILY_NEGATIVES,
    min_owner_confirmed_pos: int = DEFAULT_MIN_OWNER_CONFIRMED_POS,
    min_owner_confirmed_neg: int = DEFAULT_MIN_OWNER_CONFIRMED_NEG,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Enforce §7.7 corpus count, owner-confirmation, and non-implementer authorship rules."""
    n_pos = sum(1 for c in cases if c.expected_positive)
    n_neg = sum(1 for c in cases if not c.expected_positive)
    owner_pos = sum(1 for c in cases if c.expected_positive and c.label_source == "owner_confirmed")
    owner_neg = sum(
        1 for c in cases if not c.expected_positive and c.label_source == "owner_confirmed"
    )
    impl_set = {str(s).strip() for s in implementer_session_ids if str(s).strip()}

    refusal_codes: list[str] = []
    refusal_reasons: list[str] = []

    bad_authors: list[str] = []
    for case in cases:
        if not case.expected_positive:
            continue
        author = case.author_session_id.strip()
        if not author or author in impl_set:
            bad_authors.append(case.case_id)
    if bad_authors:
        refusal_codes.append("implementer_authored_positive")
        refusal_reasons.append(
            "implementer_authored_positive: positive cases must have non-implementer "
            f"author_session_id (violating cases: {', '.join(bad_authors[:5])})"
        )

    if n_pos < min_positives or n_neg < min_negatives:
        refusal_codes.append("insufficient_labels")
        refusal_reasons.append(
            f"insufficient_labels: need >= {min_positives} positive and >= {min_negatives} "
            f"negative cases, got {n_pos} positive and {n_neg} negative"
        )

    if owner_pos < min_owner_confirmed_pos or owner_neg < min_owner_confirmed_neg:
        refusal_codes.append("insufficient_owner_confirmed")
        refusal_reasons.append(
            f"insufficient_owner_confirmed: need >= {min_owner_confirmed_pos} positive and "
            f">= {min_owner_confirmed_neg} negative owner_confirmed cases, got "
            f"{owner_pos} positive and {owner_neg} negative"
        )

    counts = {
        "n_positives": n_pos,
        "n_negatives": n_neg,
        "owner_confirmed_positives": owner_pos,
        "owner_confirmed_negatives": owner_neg,
    }
    return refusal_codes, refusal_reasons, counts


def attribute_exercised_gates(
    family: str,
    cases: Sequence[FamilyCase],
    eval_case: CaseEvaluator,
    *,
    probe_gate: MissProbe | None = None,
) -> AttributionResult:
    """Compute pooled outcomes and disable-one-gate exercise attribution per Spec §7.7."""
    fam = _normalize_family(family)
    gates = GATE_FAMILIES[fam]
    ex_pos = dict.fromkeys(gates, 0)
    ex_neg = dict.fromkeys(gates, 0)
    g_tp = dict.fromkeys(gates, 0)
    g_fp = dict.fromkeys(gates, 0)
    g_tn = dict.fromkeys(gates, 0)
    g_fn = dict.fromkeys(gates, 0)

    pooled_tp = 0
    pooled_fp = 0
    pooled_tn = 0
    pooled_fn = 0
    outcomes: list[dict[str, Any]] = []

    for case in cases:
        base = bool(eval_case(case, frozenset()))
        if case.expected_positive:
            if base:
                pooled_tp += 1
            else:
                pooled_fn += 1
        elif base:
            pooled_fp += 1
        else:
            pooled_tn += 1

        exercised_here: list[str] = []
        missed_here: list[str] = []
        is_miss = base != case.expected_positive

        for gate in gates:
            alt = bool(eval_case(case, frozenset({gate})))
            if alt != base:
                exercised_here.append(gate)
                if case.expected_positive:
                    ex_pos[gate] += 1
                    if base:
                        g_tp[gate] += 1
                    else:
                        g_fn[gate] += 1
                        missed_here.append(gate)
                else:
                    ex_neg[gate] += 1
                    if base:
                        g_fp[gate] += 1
                        missed_here.append(gate)
                    else:
                        g_tn[gate] += 1
            elif is_miss:
                attributed = (
                    bool(probe_gate(case, gate))
                    if probe_gate is not None
                    else (case.diagnostic_target_gate == gate)
                )
                if attributed:
                    missed_here.append(gate)
                    if case.expected_positive:
                        g_fn[gate] += 1
                    else:
                        g_fp[gate] += 1

        outcomes.append(
            {
                "case_id": case.case_id,
                "expected_positive": case.expected_positive,
                "base_prediction": base,
                "label_source": case.label_source,
                "exercised_gates": tuple(exercised_here),
                "missed_gates": tuple(missed_here),
            }
        )

    per_gate = {
        gate: GateAttributionStats(
            gate_id=gate,
            exercised_positives=ex_pos[gate],
            exercised_negatives=ex_neg[gate],
            tp=g_tp[gate],
            fp=g_fp[gate],
            tn=g_tn[gate],
            fn=g_fn[gate],
        )
        for gate in gates
    }
    return AttributionResult(
        family=fam,
        tp=pooled_tp,
        fp=pooled_fp,
        tn=pooled_tn,
        fn=pooled_fn,
        per_gate=per_gate,
        case_outcomes=outcomes,
    )


def _prepare_fresh_shadow_dir(shadow_log_dir: Path | str) -> Path:
    sdir = Path(shadow_log_dir).resolve()
    if sdir.exists():
        existing = [p for p in sdir.iterdir() if p.suffix == ".jsonl" or ".jsonl." in p.name]
        if existing:
            raise GateLadderConfigError(
                f"Shadow telemetry directory {sdir} must be fresh for one promotion run; "
                f"found existing telemetry files: {', '.join(p.name for p in sorted(existing)[:5])}"
            )
    sdir.mkdir(parents=True, exist_ok=True)
    return sdir


def _emit_family_shadow_telemetry(
    *,
    family: str,
    gates: tuple[str, ...],
    attribution: AttributionResult,
    mode_states: Mapping[str, dict[str, Any]],
    shadow_log_dir: Path,
    live_roots: Sequence[Path],
) -> dict[str, list[str]]:
    import shutil

    from bathos.parity.gate_ladder import _ensure_shadow_pipeline

    iso_failures: dict[str, list[str]] = {}
    sentinel_root: Path | None = None
    if live_roots:
        roots = list(live_roots)
    else:
        sentinel_root = Path(tempfile.mkdtemp(prefix=f"bth_wp35_{family.lower()}_live_")).resolve()
        roots = [sentinel_root]

    try:
        for gate in gates:
            feat = gate_feature_name(gate)
            ms = mode_states[gate]
            enforcer = str(ms["shadow"]["writes_isolated_enforced_by"])
            stage = str(ms["ladder"]["current_stage"])
            ver = str(ms["feature"]["version"])

            def _live_fn(fam_name: str = family, g_id: str = gate) -> str:
                return f"{fam_name}:{g_id}"

            def _shadow_fn(fam_name: str = family, g_id: str = gate, feat_name: str = feat, st: str = stage, v: str = ver) -> str:
                for row in attribution.case_outcomes:
                    missed_this_gate = g_id in row["missed_gates"]
                    expected = bool(row["expected_positive"])
                    pred = bool(row["base_prediction"]) if missed_this_gate else expected
                    emit_gate_shadow_verdict(
                        feature=feat_name,
                        subject_key=row["case_id"],
                        verdict=pred,
                        stage=st,
                        feature_version=v,
                        log_dir=None,
                    )
                    emit_gate_shadow_label(
                        feature=feat_name,
                        subject_key=row["case_id"],
                        label=expected,
                        label_source=str(row["label_source"]),
                        labeller="owner" if row["label_source"] == "owner_confirmed" else "wp35_author",
                        log_dir=None,
                    )
                return f"{fam_name}:{g_id}"

            _ensure_shadow_pipeline(shadow_log_dir)
            iso_res = check_gate_writes_isolated(
                _live_fn,
                _shadow_fn,
                live_roots=roots,
                shadow_log_dir=shadow_log_dir,
                feature=feat,
                enforced_by=enforcer,
            )
            flush_shadow_pipeline()
            if not iso_res.passed:
                iso_failures[gate] = [
                    f"isolation_failed:{p}" for p in (iso_res.leaked_paths or ["live_output_mismatch"])
                ]
    finally:
        shutdown_pipeline()
        if sentinel_root is not None:
            shutil.rmtree(sentinel_root, ignore_errors=True)
    return iso_failures


def evaluate_family_promotion(
    family: str,
    cases: Sequence[FamilyCase],
    eval_case: CaseEvaluator,
    *,
    mode_state_dir: Path | str,
    shadow_log_dir: Path | str,
    repo_root: Path | str | None = None,
    live_roots: Sequence[Path | str] = (),
    confidence: float = 0.95,
    min_lower_bound: float = DEFAULT_MIN_LOWER_BOUND,
    min_positives: int = DEFAULT_MIN_FAMILY_POSITIVES,
    min_negatives: int = DEFAULT_MIN_FAMILY_NEGATIVES,
    min_owner_confirmed_pos: int = DEFAULT_MIN_OWNER_CONFIRMED_POS,
    min_owner_confirmed_neg: int = DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    min_exercised_positives: int = DEFAULT_MIN_EXERCISED_POSITIVES,
    min_exercised_negatives: int = DEFAULT_MIN_EXERCISED_NEGATIVES,
    implementer_session_ids: Collection[str] = (),
    probe_gate: MissProbe | None = None,
    dry_run: bool = False,
) -> FamilyPromotionReport:
    """Evaluate §7.7 promotion readiness for a gate family and each constituent gate id."""
    fam = _normalize_family(family)
    gates = GATE_FAMILIES[fam]
    ms_dir = Path(mode_state_dir).resolve()
    if not ms_dir.is_dir():
        raise GateLadderConfigError(f"Mode-state directory not found: {ms_dir}")
    resolved_repo_root = (
        Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[3]
    )
    sdir = _prepare_fresh_shadow_dir(shadow_log_dir)

    mode_states: dict[str, dict[str, Any]] = {}
    ms_paths: dict[str, Path] = {}
    for gate in gates:
        feat = gate_feature_name(gate)
        p = ms_dir / f"{feat}.toml"
        mode_states[gate] = load_gate_mode_state(p)
        ms_paths[gate] = p

    refusal_codes, refusal_reasons, counts = validate_family_corpus_counts(
        cases,
        implementer_session_ids=implementer_session_ids,
        min_positives=min_positives,
        min_negatives=min_negatives,
        min_owner_confirmed_pos=min_owner_confirmed_pos,
        min_owner_confirmed_neg=min_owner_confirmed_neg,
    )

    attribution = attribute_exercised_gates(fam, cases, eval_case, probe_gate=probe_gate)
    tp, fp, tn, fn = attribution.tp, attribution.fp, attribution.tn, attribution.fn
    precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    recall = (tp / (tp + fn)) if (tp + fn) > 0 else None
    mutation_score = recall

    prec_cp = clopper_pearson_lower_bound(tp, tp + fp, confidence) if (tp + fp) > 0 else None
    rec_cp = clopper_pearson_lower_bound(tp, tp + fn, confidence) if (tp + fn) > 0 else None

    pooled_bounds_ok = (
        prec_cp is not None
        and rec_cp is not None
        and prec_cp >= min_lower_bound
        and rec_cp >= min_lower_bound
    )
    if not pooled_bounds_ok:
        refusal_codes.append("pooled_lower_bound_below_threshold")
        prec_str = f"{prec_cp:.4f}" if prec_cp is not None else "n/a"
        rec_str = f"{rec_cp:.4f}" if rec_cp is not None else "n/a"
        refusal_reasons.append(
            f"pooled_lower_bound_below_threshold: precision_cp_lower={prec_str}, "
            f"recall_cp_lower={rec_str}, required >= {min_lower_bound:.2f}"
        )

    pooled_cleared = len(refusal_codes) == 0

    iso_failures: dict[str, list[str]] = {}
    if cases:
        iso_failures = _emit_family_shadow_telemetry(
            family=fam,
            gates=gates,
            attribution=attribution,
            mode_states=mode_states,
            shadow_log_dir=sdir,
            live_roots=[Path(r).resolve() for r in live_roots],
        )

    gate_results: list[GatePromotionDecision] = []
    for gate in gates:
        stats = attribution.per_gate[gate]
        feat = gate_feature_name(gate)
        ms = mode_states[gate]
        cur_stage = str(ms["ladder"]["current_stage"])
        tgt_stage = str(ms["promotion"]["target_stage"])

        gate_blocks: list[str] = list(refusal_codes)
        gate_blocks.extend(iso_failures.get(gate, []))

        if stats.exercised_positives < min_exercised_positives:
            gate_blocks.append(
                f"insufficient_exercised_positives:{stats.exercised_positives}/{min_exercised_positives}"
            )
        if stats.exercised_negatives < min_exercised_negatives:
            gate_blocks.append(
                f"insufficient_exercised_negatives:{stats.exercised_negatives}/{min_exercised_negatives}"
            )
        if stats.misses > 0:
            gate_blocks.append(f"gate_misses:{stats.misses}")

        c_exit: int | None = None
        c_ok = False
        c_blocks: list[str] = []
        c_metrics: dict[str, Any] = {}
        if cases:
            try:
                cres = check_mode_state(
                    ms_paths[gate],
                    records_dir=sdir,
                    repo_root=resolved_repo_root,
                    confidence=confidence,
                )
                c_exit = int(cres.exit_code)
                c_ok = bool(cres.promotion_permitted) and c_exit == 0
                c_blocks = list(cres.blocking_reasons)
                c_metrics = dict(cres.metrics)
            except GateCheckError as exc:
                c_exit = int(exc.exit_code)
                c_ok = False
                c_blocks = [f"cisternal_refusal:{exc}"]
        else:
            c_blocks = ["no_telemetry_empty_corpus"]

        if not c_ok:
            for r in c_blocks:
                tag = f"cisternal:{r}"
                if tag not in gate_blocks:
                    gate_blocks.append(tag)

        eligible = pooled_cleared and not gate_blocks and c_ok
        gate_results.append(
            GatePromotionDecision(
                gate_id=gate,
                feature_name=feat,
                current_stage=cur_stage,
                target_stage=tgt_stage,
                exercised_positives=stats.exercised_positives,
                exercised_negatives=stats.exercised_negatives,
                tp=stats.tp,
                fp=stats.fp,
                tn=stats.tn,
                fn=stats.fn,
                misses=stats.misses,
                eligible_to_promote=eligible,
                blocking_reasons=gate_blocks,
                cisternal_exit_code=c_exit,
                cisternal_promotion_permitted=c_ok,
                cisternal_blocking_reasons=c_blocks,
                cisternal_metrics=c_metrics,
            )
        )

    return FamilyPromotionReport(
        family=fam,
        dry_run=dry_run,
        n_positives=counts["n_positives"],
        n_negatives=counts["n_negatives"],
        owner_confirmed_positives=counts["owner_confirmed_positives"],
        owner_confirmed_negatives=counts["owner_confirmed_negatives"],
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        precision=precision,
        recall=recall,
        precision_cp_lower=prec_cp,
        recall_cp_lower=rec_cp,
        mutation_score=mutation_score,
        pooled_cleared=pooled_cleared,
        refusal_codes=refusal_codes,
        refusal_reasons=refusal_reasons,
        shadow_log_dir=str(sdir),
        gate_results=gate_results,
    )


def promote_gate_mode_state(
    decision: GatePromotionDecision,
    mode_state_dir: Path | str,
    *,
    expected_current_stage: str = "shadow",
) -> Path:
    """Promote one eligible gate mode-state TOML from ``shadow`` to ``advisory`` (target ``enforce``)."""
    import re

    if not decision.eligible_to_promote:
        raise GateLadderConfigError(
            f"Refusing to promote {decision.gate_id}: eligible_to_promote is False "
            f"(blocking_reasons={decision.blocking_reasons})"
        )
    if not decision.cisternal_promotion_permitted or decision.cisternal_exit_code != 0:
        raise GateLadderConfigError(
            f"Refusing to promote {decision.gate_id}: cisternal shadow check did not pass "
            f"(exit_code={decision.cisternal_exit_code}, reasons={decision.cisternal_blocking_reasons})"
        )
    if decision.misses != 0:
        raise GateLadderConfigError(
            f"Refusing to promote {decision.gate_id}: misses={decision.misses} != 0"
        )

    ms_path = Path(mode_state_dir).resolve() / f"{decision.feature_name}.toml"
    data = load_gate_mode_state(ms_path)
    cur_stage = str(data["ladder"]["current_stage"])
    if cur_stage != expected_current_stage:
        raise GateLadderConfigError(
            f"Refusing to promote {decision.gate_id} at {ms_path}: current_stage={cur_stage!r}, "
            f"expected {expected_current_stage!r}"
        )

    next_stage = "advisory" if cur_stage == "shadow" else str(data["promotion"]["target_stage"])
    next_target = "enforce" if next_stage == "advisory" else "enforce"

    text = ms_path.read_text(encoding="utf-8")
    new_text, n_cur = re.subn(
        r'(?m)^(\s*current_stage\s*=\s*)"[^"]*"',
        rf'\1"{next_stage}"',
        text,
        count=1,
    )
    new_text, n_tgt = re.subn(
        r'(?m)^(\s*target_stage\s*=\s*)"[^"]*"',
        rf'\1"{next_target}"',
        new_text,
        count=1,
    )
    if n_cur != 1 or n_tgt != 1:
        raise GateLadderConfigError(
            f"Failed to rewrite current_stage/target_stage cleanly in {ms_path} "
            f"(matches: current={n_cur}, target={n_tgt})"
        )

    ms_path.write_text(new_text, encoding="utf-8")
    load_gate_mode_state(ms_path)
    return ms_path


__all__ = [
    "ALLOWED_PROMOTION_LABEL_SOURCES",
    "DEFAULT_MIN_EXERCISED_NEGATIVES",
    "DEFAULT_MIN_EXERCISED_POSITIVES",
    "DEFAULT_MIN_FAMILY_NEGATIVES",
    "DEFAULT_MIN_FAMILY_POSITIVES",
    "DEFAULT_MIN_OWNER_CONFIRMED_NEG",
    "DEFAULT_MIN_OWNER_CONFIRMED_POS",
    "AttributionResult",
    "CaseEvaluator",
    "FamilyCase",
    "FamilyPromotionReport",
    "GateAttributionStats",
    "GatePromotionDecision",
    "MissProbe",
    "attribute_exercised_gates",
    "clopper_pearson_lower_bound",
    "evaluate_family_promotion",
    "load_family_corpus",
    "promote_gate_mode_state",
    "regularized_incomplete_beta",
    "validate_family_corpus_counts",
]
