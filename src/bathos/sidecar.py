from __future__ import annotations

import builtins
import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import sys
import tomllib
import types
import typing
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

import duckdb

from bathos.prereg_status import DEFAULT_ANCHOR_TIMEOUT_S
from bathos.telemetry import event

logger = logging.getLogger(__name__)


class SidecarError(Exception):
    pass


class SidecarKind(str, Enum):  # noqa: UP042 - inheriting str preserves str(Enum) returning Enum member value for serialization
    EXPERIMENT = "experiment"
    BENCHMARK = "benchmark"
    VALIDATION = "validation"
    DEBUG = "debug"


@dataclass
class OutcomeSpec:
    condition: str
    decision: str
    reasoning: str = ""
    is_residual: bool = False
    adversarial_check: str | None = None
    source: str = ""
    # Escape hatch for the multiple-comparisons lint (debt #1071): set to e.g. "holm" once
    # a real correction (bathos.stats_gates.holm_correction) has been applied upstream to
    # this outcome's underlying test battery, to suppress the static OR-chain heuristic.
    multiple_comparisons_correction: str = ""
    premises: tuple[str, ...] = ()
    threshold_convention: str = ""
    threshold_convention_version: str = ""


@dataclass
class InvariantSpec:
    """Sidecar `[invariants.<name>]` hard-fail assertion (spec 260707 §3)."""

    condition: str
    reasoning: str = ""
    premises: tuple[str, ...] = ()


PremiseDecidedBy: frozenset[str] = frozenset(
    {"owner_ruling", "agent_default", "inherited", "unverified"}
)
PREMISE_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "exclusion",
        "scope_restriction",
        "reason",
        "consequence",
        "decided_by",
        "quote",
        "date",
        "source",
        "sensitivity_check",
        "assumes_premises",
    }
)
_PREMISE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]*$")


@dataclass(frozen=True)
class PremiseSpec:
    """One scope premise declared in `[[premises]]` or `[premises.<id>]` (#3711)."""

    id: str
    exclusion: str = ""
    scope_restriction: str = ""
    reason: str = ""
    consequence: str = ""
    decided_by: str = "unverified"
    quote: str = ""
    date: str = ""
    source: str = ""
    sensitivity_check: str | None = None
    assumes_premises: tuple[str, ...] = ()


@dataclass
class SanityBlock:
    """Confirmatory `[sanity]` pre-flight block (spec 260707 §7)."""

    argv_suffix: list[str] = field(default_factory=lambda: ["--sanity-check"])
    assertions: dict[str, InvariantSpec] = field(default_factory=dict)


@dataclass
class ReproductionBlock:
    """Reproduction metadata for experiment sidecars (optional [reproduction] block)."""

    reproduces_paper: str = ""  # DOI or citation string
    reproduces_run: str = ""  # run UUID
    tolerance_pct: float | None = None
    requires_pass_stem: str = ""  # script stem that must have outcome='pass' first
    requires_parity_stem: str = (
        ""  # script stem that must have a passing parity run first (F3 gate)
    )
    requires_pass_sidecar_sha256: str = ""  # optional sidecar SHA256 pin for requires_pass_stem
    requires_pass_script_sha256: str = ""  # optional script SHA256 pin for requires_pass_stem


@dataclass
class RequiresWaiver:
    """`[requires.waiver]` sub-table: a reasoned opt-out from a `[requires]` check."""

    reason: str = ""


@dataclass
class RequiresBlock:
    """Optional `[requires]` block (experiment sidecars only): a precondition on an artifact.

    Parsed only; enforcement is the B2 gate, not this module. The gate reads the JSON value at
    `json_key` in the artifact and compares `str(value)` to `must_equal`. `must_equal` is stored
    as given: a literal, or the token "HEAD", which the gate resolves to the current commit.
    A `[requires]` table with no `artifact` and no waiver is accepted by the parser but the gate
    reports it as unmet. `applies_if` is stored as given and not evaluated yet; the requirement
    always applies.
    """

    workload: str | None = None  # free string, e.g. "jax"
    artifact: str | None = None  # glob, relative to the project root (stored as given)
    json_key: str | None = None  # dotted key path into the artifact JSON
    must_equal: str | None = None  # literal value, or "HEAD"
    reject_suffixes: list[str] = field(default_factory=lambda: ["-dirty", "-unverified"])
    applies_if: str | None = None  # free-form condition string (stored as given)
    waiver: RequiresWaiver | None = None
    hint: str | None = None  # echoed verbatim as the resolution hint when the requirement fails


@dataclass
class BudgetBlock:
    """Optional `[budget]` block (experiment sidecars only): a wall-time estimate for a run.

    Parsed only; `tolerance` is the relative slack the later budget check will apply, in (0, 1).
    """

    est_wall_s: float | None = None
    per_unit_s: float | None = None
    n_units: int | None = None
    probe_record: str | None = None  # path relative to the project root (stored as given)
    record_per_unit_key: str | None = None  # dotted key path into probe_record's JSON
    tolerance: float = 0.5


@dataclass
class ControlsBlock:
    """Control arm specification for experiment sidecars (optional [controls] block)."""

    positive_outcome: list[str] = field(default_factory=list)
    negative_outcome: list[str] = field(default_factory=list)


@dataclass
class DifferentialBlock:
    """Instrument-sensitivity pre-flight spec for experiment sidecars (optional [differential]
    block, debt #1071). `bth run` executes this before the main run: run the script once with
    `knob` set to `off` and once to `on`, then assert the results `expect` (differ/are identical).
    If the invariant doesn't fire, the main run is recorded with outcome='invalid_measurement'
    instead of executing -- proof the measurement can actually detect a real effect, not just
    that it produced *a* result.
    """

    knob: str = ""
    off: str = ""
    on: str = ""
    expect: str = "differs"  # "differs" or "identical"
    metric: str = ""  # optional: a result_schema key to compare numerically
    min_effect: float | None = None  # required when metric is set and numeric


@dataclass
class StatusBlock:
    """Staleness declaration for sidecars of any kind (optional [status] block).

    `bth run`'s pre-registration gate (prereg.gate_check) denies execution of a script
    whose sidecar declares `stale = true`, unless the caller passes `--allow-stale` —
    this is what stops an agent (or a human) from re-running a script known to have a
    wrong default or a superseded hypothesis, independent of whether the file has been
    physically archived (see bathos.artifact_archive).
    """

    stale: bool = False
    stale_reason: str = ""
    superseded_by: str = ""  # free text: run id / claim id / archive item id


#: Legal `disposition` values, by review kind. Validated structurally; an unknown value is a
#: validation error rather than a silent pass, because disposition is what obligation trigger
#: (4) keys on — a typo would make a citation permanently unable to be contradicted.
LITERATURE_DISPOSITIONS = frozenset({"supports", "contradicts", "scope-differs"})
IMPLEMENTATION_DISPOSITIONS = frozenset({"matches", "diverges", "not-applicable"})


@dataclass
class LiteratureReview:
    """One `[[review.literature]]` entry: a prior result, and what it bears on."""

    ref: str = ""  # DOI, arXiv id, or a bth run UUID
    claim: str = ""  # what the reference actually reports
    bears_on: str = ""  # hypothesis/confound id from the claim file (optional pre-claim, D2)
    disposition: str = ""  # one of LITERATURE_DISPOSITIONS
    checked: str = ""  # ISO date the author read it


@dataclass
class ImplementationReview:
    """One `[[review.implementation]]` entry: a reference implementation, read at a pinned commit."""

    source: str = ""  # path or URL
    commit: str = ""  # pinned revision — makes the attestation falsifiable in principle
    what_was_checked: str = ""
    bears_on: str = ""
    disposition: str = ""  # one of IMPLEMENTATION_DISPOSITIONS


@dataclass
class ReviewBlock:
    """The optional `[review]` block: targeted literature and implementation review.

    Tier is **derived, never declared** — the spec calls for tiers "mechanically graded", the
    same posture as parity's cap-lattice, so an author cannot assert a stronger tier than the
    content supports. See :func:`review_tier`.
    """

    literature: list[LiteratureReview] = field(default_factory=list)
    implementation: list[ImplementationReview] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.literature and not self.implementation


def literature_entry_reviewed(entry: LiteratureReview) -> bool:
    """Does one `[[review.literature]]` entry meet the C1 bar?

    Requires `ref` **and** `bears_on` **and** `disposition`. The spec's tier table states C1 as
    "`bears_on` + disposition" and does not mention `ref`; requiring it here is a deliberate
    tightening, because without it the lattice inverts. C0 is defined as "DOI + claim,
    unverified", so an entry carrying `bears_on` + `disposition` but *no citation* would grade
    C1 while failing C0's own content bar — and an uncited attestation ("I reviewed something
    unnamed that supports H1") is unfalsifiable in principle, which is the "review theater"
    failure mode §8 of the spec names explicitly.
    """
    return bool(entry.ref and entry.bears_on and entry.disposition)


def implementation_entry_reviewed(entry: ImplementationReview) -> bool:
    """Does one `[[review.implementation]]` entry meet the C1 bar?

    Requires `source` **and** `commit` **and** `what_was_checked` — a pinned read of a named
    thing. `source` is the same deliberate tightening as `ref` above: a `commit` with no source
    pins a revision of nothing.

    `bears_on` is deliberately NOT required. The spec grades an implementation read at a pinned
    commit as C1 on its own; binding it to a claim id is what the *coverage* gate additionally
    demands, which is a different question from how good the entry is. See :func:`covering_id`.
    """
    return bool(entry.source and entry.commit and entry.what_was_checked)


def covering_id(entry: LiteratureReview | ImplementationReview) -> str:
    """The claim id this entry substantively covers, or ``""`` if it covers nothing.

    This is the Review Coverage Gate's definition of "real enough to count", and it is
    deliberately expressed here — beside the tier standard — rather than in `claim.py`, so
    there is exactly one notion of a substantive review entry rather than two that can drift.

    Coverage is **C1 plus a binding**: an entry must both meet the tier bar and name the id it
    bears on. For literature `bears_on` is already part of C1; for implementation it is the
    extra requirement, since a pinned read that names no hypothesis covers nothing even though
    it is a perfectly good C1 entry.
    """
    if isinstance(entry, ImplementationReview):
        return entry.bears_on if implementation_entry_reviewed(entry) else ""
    return entry.bears_on if literature_entry_reviewed(entry) else ""


def review_tier(review: ReviewBlock | None) -> str:
    """Grade a review block: ``""`` (none) | ``C0`` cited | ``C1`` reviewed.

    C1 requires an entry that is actually checkable — see :func:`literature_entry_reviewed` and
    :func:`implementation_entry_reviewed` for the per-entry bar and why each field is required.
    Anything less is C0 — a citation, not a review.

    C2 (`parity`) is deliberately NOT derivable here. It is earned by the existing five-phase
    literature-parity audit, not by anything a sidecar can assert about itself.
    """
    if review is None or review.is_empty():
        return ""
    if any(literature_entry_reviewed(e) for e in review.literature):
        return "C1"
    if any(implementation_entry_reviewed(e) for e in review.implementation):
        return "C1"
    return "C0"


STAGE_KINDS = frozenset(
    {
        "input_molecules",
        "enzymatic_species_cleanup",
        "colony_cfu",
        "barcode_collision",
        "founder_inoculum",
        "pcr_template_molecules",
        "bulk_fluorometry",
        "phix_adjusted_net_reads",
    }
)
BARCODING_MODES = frozenset({"pre_barcoded_vector", "primer_pcr"})
_STAGE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

STOICHIOMETRY_KEYS = frozenset(
    {
        "schema_version",
        "barcoding_mode",
        "max_collision_prob",
        "warn_collision_prob",
        "min_consensus_reads",
        "min_template_ratio",
        "target_reads",
        "min_group_size",
        "stages",
        "subpools",
    }
)
STOICHIOMETRY_STAGE_KEYS = frozenset(
    {
        "name",
        "kind",
        "depends_on",
        "molecules",
        "species",
        "enzyme",
        "removes_species",
        "retention_fraction",
        "forbidden_species",
        "colony_cfu",
        "efficiency",
        "barcode_diversity",
        "sampling_fraction",
        "inoculum_cells",
        "copies_per_cell",
        "lysis_recovery_yield",
        "pcr_aliquot_fraction",
        "raw_reads",
        "phix_fraction",
        "qc_pass_fraction",
    }
)
SUBPOOL_KEYS = frozenset({"weight", "min_group_size"})
REAGENT_KEYS = frozenset(
    {
        "pack_rxns",
        "experiment_rxns",
        "pack_cost_usd",
        "max_waste_fraction",
        "max_unused_rxns",
        "max_total_cost_usd",
        "max_cost_per_rxn_usd",
    }
)


@dataclass(frozen=True)
class SubpoolSpec:
    """Weighted subpool stratum floor inside `[stoichiometry.subpools.<name>]`."""

    weight: float
    min_group_size: int | None = None


@dataclass(frozen=True)
class StoichiometryStage:
    """Single stage node inside `[[stoichiometry.stages]]`."""

    name: str
    kind: str
    depends_on: tuple[str, ...] = ()
    molecules: float | None = None
    species: tuple[str, ...] = ()
    enzyme: str = ""
    removes_species: tuple[str, ...] = ()
    retention_fraction: float = 1.0
    forbidden_species: tuple[str, ...] | None = None
    colony_cfu: float | None = None
    efficiency: float | None = None
    barcode_diversity: int | None = None
    sampling_fraction: float | None = None
    inoculum_cells: float | None = None
    copies_per_cell: float = 1.0
    lysis_recovery_yield: float = 1.0
    pcr_aliquot_fraction: float = 1.0
    raw_reads: int | None = None
    phix_fraction: float = 0.0
    qc_pass_fraction: float = 1.0


@dataclass(frozen=True)
class StoichiometryBlock:
    """Experiment-only physical stoichiometry stage-graph block (`[stoichiometry]`)."""

    stages: tuple[StoichiometryStage, ...]
    schema_version: int = 1
    barcoding_mode: str = "pre_barcoded_vector"
    max_collision_prob: float = 0.05
    warn_collision_prob: float | None = None
    min_consensus_reads: float = 3.0
    min_template_ratio: float = 10.0
    target_reads: int | None = None
    min_group_size: int | None = None
    subpools: dict[str, SubpoolSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class ReagentSpec:
    """Reagent pack-size and waste/cost bounds (`[reagents.<name>]`)."""

    pack_rxns: int
    experiment_rxns: int | float
    pack_cost_usd: float | None = None
    max_waste_fraction: float | None = None
    max_unused_rxns: float | None = None
    max_total_cost_usd: float | None = None
    max_cost_per_rxn_usd: float | None = None


# (DEFAULT_ANCHOR_TIMEOUT_S is re-exported at top of module from bathos.prereg_status.)

DIRECTION_KEYS: frozenset[str] = frozenset(
    {
        "avenue_id",
        "arm_id",
        "target_metric",
        "metric_role",
        "end_metric",
        "headroom_run_id",
        "headroom_waiver",
        "headroom_waiver_owner",
        "is_headroom_run",
        "headroom_baseline_arm",
        "headroom_oracle_arm",
        "scope_n",
        "scope_model",
        "scope_regime",
        "scope_change",
    }
)
_DIRECTION_AVENUE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
_DIRECTION_METRIC_ROLES: frozenset[str] = frozenset({"", "intermediate", "end"})


@dataclass(frozen=True)
class DirectionBlock:
    """Direction-check declarations inside `[direction]` (#3353)."""

    avenue_id: str = ""
    arm_id: str = ""
    target_metric: str = ""
    metric_role: str = ""
    end_metric: str = ""
    headroom_run_id: str = ""
    headroom_waiver: str = ""
    headroom_waiver_owner: str = ""
    is_headroom_run: bool = False
    headroom_baseline_arm: str = ""
    headroom_oracle_arm: str = ""
    scope_n: int | str | None = None
    scope_model: str = ""
    scope_regime: str = ""
    scope_change: str = ""


RATCHET_KEYS: frozenset[str] = frozenset(
    {
        "baseline_ref",
        "objective",
        "objective_direction",
        "max_margin_burn_warn",
        "max_margin_burn_gate",
        "max_utilization_warn",
        "max_utilization_gate",
        "max_remaining_burn_warn",
        "max_remaining_burn_gate",
        "justification",
        "justification_owner",
        "gates",
    }
)
RATCHET_GATE_KEYS: frozenset[str] = frozenset(
    {"metric", "op", "limit", "lower", "upper", "safe_origin"}
)
RATCHET_GATE_OPS: frozenset[str] = frozenset({"upper", "lower", "two_sided"})
RATCHET_OBJECTIVE_DIRECTIONS: frozenset[str] = frozenset({"", "max", "min"})


@dataclass(frozen=True)
class RatchetGateSpec:
    """One `[ratchet.gates.<col>]` gate declaration (#4023)."""

    metric: str
    op: str
    limit: float | None = None
    lower: float | None = None
    upper: float | None = None
    safe_origin: float | None = None


@dataclass(frozen=True)
class RatchetBlock:
    """Fractional margin-burn ratchet declarations inside `[ratchet]` (#4023)."""

    baseline_ref: str = ""
    objective: str = ""
    objective_direction: str = ""
    max_margin_burn_warn: float = 0.10
    max_margin_burn_gate: float = 0.15
    max_utilization_warn: float = 0.80
    max_utilization_gate: float | None = None
    max_remaining_burn_warn: float | None = None
    max_remaining_burn_gate: float | None = None
    justification: str = ""
    justification_owner: str = ""
    gates: dict[str, RatchetGateSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class PortProvenanceEntry:
    """One upstream origin entry inside `[port_provenance]` or `[[port_provenance.modules]]` (#2314, D1)."""

    upstream: str = ""
    relationship: str = ""
    revision: str = ""
    licence: str = ""
    licence_sha256: str = ""
    waiver_reason: str = ""
    read_upstream_source: bool | None = None
    module: str = ""
    cleanroom_record_id: str = ""
    parse_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class PortProvenanceBlock:
    """Top-level `[port_provenance]` run sidecar block (#2314, D1)."""

    upstream: str = ""
    relationship: str = ""
    revision: str = ""
    licence: str = ""
    licence_sha256: str = ""
    waiver_reason: str = ""
    read_upstream_source: bool | None = None
    module: str = ""
    cleanroom_record_id: str = ""
    modules: tuple[PortProvenanceEntry, ...] = ()
    unknown_keys: tuple[str, ...] = ()
    parse_errors: tuple[str, ...] = ()


@dataclass
class StageSpec:
    """One `[stages.<name>]` intermediate stage outcome spec (#7096 P2)."""

    result_schema: dict[str, str] = field(default_factory=dict)
    outcomes: dict[str, OutcomeSpec] = field(default_factory=dict)
    allow_stage_fail: bool = False


@dataclass
class Sidecar:
    kind: SidecarKind
    result_schema: dict[str, str]
    outcomes: dict[str, OutcomeSpec] = field(default_factory=dict)
    # experiment fields
    hypothesis: str = ""
    stage_name: str = "exploration"
    # True iff [experiment] carries a stage_name key at all. `stage_name` above is coerced for
    # back-compat with other modules; class resolution reads `stage_name_raw` so that a typo fails
    # closed instead of silently becoming "exploration".
    stage_name_declared: bool = False
    stage_name_raw: str | None = None
    question: str | None = None
    question_slug: str = ""
    reopen_reason: str = ""
    observe: ObserveBlock | None = None
    calibrate: CalibrateBlock | None = None
    # Top-level [outputs] roots (all sidecar kinds); None when the table is absent.
    outputs: OutputsBlock | None = None
    novel: bool = False
    # benchmark fields
    baseline_ref: str = ""
    metric: str = ""
    regression_threshold: float = 0.0
    regression_threshold_basis: str = ""
    regression_threshold_convention: str = ""
    target: str = ""
    # validation fields
    property: str = ""
    reference: str = ""
    tolerance: str = ""
    # debug fields
    symptom: str = ""
    suspected_cause: str = ""
    verification: str = ""
    # agent mode field (all kinds)
    agent_mode: str = ""
    # claim-tier discriminability (experiment sidecars only). These carry the hypothesis /
    # confound ids the run discriminates or isolates, and are what the Union Gate maps a run
    # onto a claim clause with. Parsed here and propagated to Run in runner.py -- without both
    # halves the gate reads an always-NULL column and downgrades every confirmation campaign. (#3717)
    claim_discriminates: list[str] = field(default_factory=list)
    claim_isolates: list[str] = field(default_factory=list)
    # [experiment] keys parse_sidecar did not recognise (e.g. `stage` for `stage_name`);
    # surfaced as validation warnings, never errors (debt #2195).
    unknown_experiment_keys: list[str] = field(default_factory=list)
    # popper sequential test fields (experiment sidecars only)
    popper_null_pass_rate: float | None = None
    popper_alt_pass_rate: float | None = None
    popper_stopping_threshold: float | None = None
    popper_weights: dict[str, float] = field(default_factory=dict)
    popper_continuous: ContinuousPopperSpec | None = None
    # optional [hypothesis] structured rival/pilot/pitfall pre-registration (#3098)
    hypothesis_spec: HypothesisSpec | None = None
    # reproduction metadata (experiment sidecars only)
    reproduction: ReproductionBlock | None = None
    # controls metadata (experiment sidecars only)
    controls: ControlsBlock | None = None
    # instrument-sensitivity pre-flight (experiment sidecars only, debt #1071)
    differential: DifferentialBlock | None = None
    # targeted literature / implementation review (build-order step 2). Advisory at parse
    # time; the Review Coverage Gate at campaign conclude is what consumes it.
    review: ReviewBlock | None = None
    # staleness declaration (all sidecar kinds) -- consumed by prereg.gate_check
    status: StatusBlock | None = None
    # precondition and wall-time budget (experiment sidecars only; parsed here, enforced later)
    requires: RequiresBlock | None = None
    budget: BudgetBlock | None = None
    # per-unit breakdown for worst-case aggregates (all kinds; spec 261026 D1) and the
    # separate [result_schema_meta.<col>] table (opt-in `aggregate = true`, D2)
    breakdown: BreakdownBlock | None = None
    result_schema_meta: dict[str, dict] = field(default_factory=dict)
    # step-back review configuration (optional [stepback] block, spec 261027)
    stepback: dict[str, typing.Any] = field(default_factory=dict)
    # experiment-only physical stoichiometry and reagent pack amortization (spec 261113)
    stoichiometry: StoichiometryBlock | None = None
    reagents: dict[str, ReagentSpec] = field(default_factory=dict)
    # scientific-validity gates (spec 260707 §3, §7; debt #2202, #2200)
    invariants: dict[str, InvariantSpec] = field(default_factory=dict)
    sanity: SanityBlock | None = None
    declared_levels: dict[str, list[str]] = field(default_factory=dict)
    excluded_levels: dict[str, str] = field(default_factory=dict)
    # Scope premises & decision provenance (spec 261130, #3711)
    premises: tuple[PremiseSpec, ...] = ()
    # Calibration dynamic-range gate, estimand, null roles, & assumptions (spec 261130, idea-004/#3096/#2677)
    calibration_gate: CalibrationGateSpec | None = None
    estimand: EstimandSpec | None = None
    nulls: tuple[NullSpec, ...] = ()
    assumptions: tuple[AssumptionSpec, ...] = ()
    # Direction checks: headroom-gate-before-screen & avenue binding (#3353)
    direction: DirectionBlock | None = None
    # Fractional margin-burn ratchets (`[ratchet]`, #4023)
    ratchet: RatchetBlock | None = None
    # observation promotion & holdout attestation (spec 261015 §3.4, S4)
    derived_from_observation: str = ""
    holdout: HoldoutSpec | None = None
    # parity evidence binding (spec 261123 §3.13, WP19): `[parity] record` and its declaration
    # path (relative to the sidecar), "" when absent
    parity_record: str = ""
    parity_declaration: str = ""
    parity_min_ring: int | None = None
    parity_required_capabilities: list[str] = field(default_factory=list)
    parity_allow_child_version_skew: bool = False
    # why the record binding is unusable (record_invalid, declaration_missing, declaration_absolute);
    # set on read, reported as the status reason at launch, never raised while reading
    parity_binding_error: str = ""
    # regime-scoped parity constraints (`[parity.regime]`, #3831)
    parity_regime: dict[str, Any] = field(default_factory=dict)
    parity_regime_error: str = ""
    # non-parity-record parity scope (`[parity]` without `record`, #2322)
    parity_comparison_kind: str = ""
    parity_layer_under_test: str = ""
    parity_oracle: str = ""
    parity_scope_error: str = ""
    # declared parity run inputs / corpus_file (WP59, D7)
    parity_inputs: list[str] = field(default_factory=list)
    parity_corpus_file: str = ""
    parity_inputs_error: str = ""
    # upstream port provenance (`[port_provenance]`, #2314 / D1)
    port_provenance: PortProvenanceBlock | None = None
    # sha256 of the exact bytes this object was parsed from (WP19: the status must describe them)
    source_sha256: str = ""
    # total run-start anchoring budget in seconds, `[provenance] anchor_timeout_s`
    anchor_timeout_s: float = DEFAULT_ANCHOR_TIMEOUT_S
    # intermediate stage outcome checks (#7096 P2)
    stages: dict[str, StageSpec] = field(default_factory=dict)
    allow_stage_fail: bool = False
    # P3 seed-scatter provenance & determinism flags (#7096 P3)
    deterministic: bool = False
    stochastic: bool = False
    provenance_n_seeds: int | None = None
    provenance_scatter_ref: str = ""
    provenance_sigma_est: float | None = None
    provenance_se_est: float | None = None

    def to_declaration(self) -> dict[str, typing.Any]:
        """Serialize this Sidecar to a JSON-safe declaration dict (symmetric with `from_declaration`)."""
        data = dataclasses.asdict(self)
        kind_val = data.get("kind")
        if isinstance(kind_val, Enum):
            data["kind"] = kind_val.value
        return data

    @classmethod
    def from_declaration(cls, decl: dict) -> Sidecar:
        """Rebuild the whole parsed sidecar from the JSON-safe dict `run.started.data["sidecar"]`
        carries (`dataclasses.asdict(sidecar)` after a JSON round trip; spec 261026 D3).

        Tolerant of older declarations: a missing key takes the field default and an unknown key
        is ignored, so a snapshot written before `[breakdown]` existed loads with
        `breakdown=None`. Nested blocks, `OutcomeSpec` entries and `kind` are rehydrated into
        their dataclass / enum types.
        """
        if not any(key in decl for key in ("kind", "result_schema", "outcomes")):
            # e.g. the `{"repr": ...}` fallback `sidecar_declaration_for_event` writes when a
            # sidecar cannot be serialised: not a declaration, and an empty rebuild of it would
            # pass the breakdown gate.
            raise SidecarError(
                "the declaration carries no sidecar fields (kind/result_schema/outcomes)"
            )
        try:
            defaults = {"kind": SidecarKind.EXPERIMENT, "result_schema": {}}
            return _hydrate_dataclass(cls, {**defaults, **decl})
        except (TypeError, ValueError) as e:
            raise SidecarError(f"cannot rebuild a Sidecar from the declaration: {e}") from e

    # `builtins.property`: the class body has a dataclass field named `property` (the validation
    # kind's `property = "..."`), which shadows the bare decorator name here.
    @builtins.property
    def gate_stage(self) -> str:
        """The stage the enforcement gates (requires_pass_stem, parity submit gate, linter) read.

        A declared but non-canonical `stage_name` (a typo such as "validaton") fails closed to
        "validation", the strictest enforced stage, so a typo can never make a gate advisory.
        This is the gate-side twin of `resolve_epistemic_class` (spec 261015 §3.1). The stored
        `stage_name` is left as coerced for back-compat with other readers.
        """
        if self.stage_name_declared and self.stage_name_raw not in CANONICAL_STAGES:
            return "validation"
        return self.stage_name or "exploration"


@dataclass(frozen=True)
class ObserveBlock:
    """Top-level `[observe]` block: what an exploratory run commits to producing (spec §3.2).

    This is a pre-registration of *what you will look at*, not a test. `sanity` entries are
    instrument checks over `result_schema` fields, evaluated by `check_sanity_expr`.
    """

    outputs: list[str] = field(default_factory=list)
    looking_for: str | None = None
    sanity: list[str] = field(default_factory=list)
    planned_tests: int | None = None


@dataclass(frozen=True)
class OutputsBlock:
    """Top-level `[outputs]` block: the files and directories a run declares as its whole output set
    (output-tiering standard, spec 261023 section 3.1).

    `roots` are POSIX paths relative to the run's live worktree root, expanded to regular files at run end.
    Optional `include` and `exclude` are POSIX glob patterns filtering matched relative paths
    (`exclude` overrides `include`; when `include` is non-empty, only files matching at least one
    `include` glob and no `exclude` glob are hashed).
    Distinct from `[observe].outputs`, which names what an exploratory run commits to looking at.
    """

    roots: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


# Every key parse_sidecar accepts in the top-level [outputs] table; anything else refuses.
OUTPUTS_KEYS: frozenset[str] = frozenset({"roots", "include", "exclude"})


@dataclass(frozen=True)
class BreakdownAggregate:
    """One `[breakdown.aggregates.<column>]` entry. The key may end in `*` (prefix, see
    `expand_breakdown_aggregates`); `bound`/`margin` are None when not declared."""

    direction: str = ""
    bound: float | None = None
    margin: float | None = None


@dataclass(frozen=True)
class BreakdownBlock:
    """Top-level `[breakdown]` block (spec 261026 D1): the per-unit breakdown a run commits to
    emitting for each worst-case aggregate that gates its verdict, or a `waive` reason.

    `waive` must sit directly under `[breakdown]`, before any sub-table: TOML would otherwise
    attach it to the preceding `[breakdown.aggregates.<col>]` table, where it is flagged.
    """

    unit: str = ""
    artifact: str | None = None
    waive: str | None = None
    aggregates: dict[str, BreakdownAggregate] = field(default_factory=dict)
    # Keys found inside an aggregate table that are not aggregate settings (e.g. a misplaced
    # `waive`); `validate_sidecar` turns each into an error.
    stray_aggregate_keys: tuple[str, ...] = ()


BREAKDOWN_KEYS: frozenset[str] = frozenset({"unit", "artifact", "waive", "aggregates"})
BREAKDOWN_AGGREGATE_KEYS: frozenset[str] = frozenset({"direction", "bound", "margin"})
BREAKDOWN_DIRECTIONS: frozenset[str] = frozenset({"max", "min"})


RESULT_SCHEMA_META_KEYS: frozenset[str] = frozenset(
    {
        "aggregate",
        "defining_source",
        "convention",
        "convention_version",
        "measures",
        "question_needs",
        "blind_spots",
        "calibration_uncertain",
        "calibration_probe_run",
        "uncertainty_kind",
    }
)
UNCERTAINTY_KINDS: frozenset[str] = frozenset(
    {"", "ci", "error_bar", "se", "credible_interval", "quantile_band"}
)

CALIBRATE_KEYS: frozenset[str] = frozenset(
    {
        "quantity",
        "metric",
        "polarity",
        "baseline_floor_field",
        "positive_ceiling_field",
        "saturation_onset_field",
        "snr_field",
        "sweep_points_field",
        "dynamic_range_mode",
        "expires_after_days",
        "probe_kind",
        "guarded_paths",
    }
)
CALIBRATE_POLARITIES: frozenset[str] = frozenset({"", "higher_is_better", "lower_is_better"})
DYNAMIC_RANGE_MODES: frozenset[str] = frozenset({"", "probe", "established", "uncertain"})
CALIBRATE_PROBE_KINDS: frozenset[str] = frozenset(
    {"", "dynamic_range", "coverage_validation", "power_validation"}
)


@dataclass(frozen=True)
class CalibrateBlock:
    """Top-level `[calibrate]` block: the quantity and dynamic-range probe metadata (spec §3.5, idea-004)."""

    quantity: str
    metric: str = ""
    polarity: str = ""
    baseline_floor_field: str = ""
    positive_ceiling_field: str = ""
    saturation_onset_field: str = ""
    snr_field: str = ""
    sweep_points_field: str = ""
    dynamic_range_mode: str = ""
    expires_after_days: float | None = None
    probe_kind: str = ""
    guarded_paths: tuple[str, ...] = ()


CALIBRATION_GATE_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "probe_run",
        "probe_runs",
        "metrics",
        "max_age_days",
        "min_snr",
        "min_dynamic_range_ratio",
        "exempt_reason",
        "coverage_run",
        "coverage_tolerance",
    }
)
CALIBRATION_GATE_STATUSES: frozenset[str] = frozenset(
    {"established", "uncertain", "unestablished", "exempt"}
)


@dataclass(frozen=True)
class CalibrationGateSpec:
    """Top-level `[calibration_gate]` block for confirmatory/harder stages (idea-004)."""

    status: str = ""
    probe_run: str = ""
    probe_runs: tuple[str, ...] = ()
    metrics: tuple[str, ...] = ()
    max_age_days: float | None = None
    min_snr: float | None = None
    min_dynamic_range_ratio: float | None = None
    exempt_reason: str = ""
    coverage_run: str = ""
    coverage_tolerance: float = 0.05


ESTIMAND_KEYS: frozenset[str] = frozenset(
    {
        "quantity",
        "form",
        "reported_with",
        "metric",
        "unit_of_analysis",
        "coverage_run",
        "coverage_tolerance",
        "coverage_waiver",
    }
)
ESTIMAND_FORMS: frozenset[str] = frozenset({"scalar", "interval", "ranking", "functional"})


@dataclass(frozen=True)
class EstimandSpec:
    """Top-level `[estimand]` block (#2677, Principle P1)."""

    quantity: str = ""
    form: str = ""
    reported_with: tuple[str, ...] = ()
    metric: str = ""
    unit_of_analysis: str = ""
    coverage_run: str = ""
    coverage_tolerance: float = 0.05
    coverage_waiver: str = ""


NULL_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "role",
        "tests_quantity",
        "matches_estimand",
        "propagation_argument",
        "prior_on_h0",
        "decision_table",
        "power_run",
        "power_basis",
        "power_target",
    }
)
NULL_ROLES: frozenset[str] = frozenset(
    {"significance", "calibration", "bias_estimate", "mechanism_probe"}
)
DECISION_ROW_KEYS: frozenset[str] = frozenset({"outcome", "action"})
_NULL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]*$")


@dataclass(frozen=True)
class DecisionRow:
    """One `{outcome, action}` row in `[[nulls]].decision_table` (#2677, P3)."""

    outcome: str = ""
    action: str = ""


@dataclass(frozen=True)
class NullSpec:
    """One `[[nulls]]` entry (#2677, Principles P2-P5)."""

    name: str = ""
    role: str = ""
    tests_quantity: str = ""
    matches_estimand: bool = False
    propagation_argument: str = ""
    prior_on_h0: float | None = None
    decision_table: tuple[DecisionRow, ...] = ()
    power_run: str = ""
    power_basis: str = ""
    power_target: float | None = None


ASSUMPTION_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "claim",
        "source",
        "status",
        "probe",
        "waiver",
        "applies_to",
    }
)
ASSUMPTION_STATUSES: frozenset[str] = frozenset({"verified", "unverified"})


@dataclass(frozen=True)
class AssumptionSpec:
    """One sidecar `[[assumptions]]` entry (#2677, Principle P6)."""

    id: str = ""
    claim: str = ""
    source: str = ""
    status: str = ""
    probe: str = ""
    waiver: str = ""
    applies_to: str = ""


FORBIDDEN_SIDECAR_ONLY_TABLES: frozenset[str] = frozenset(
    {
        "estimand",
        "nulls",
        "assumptions",
        "calibration_gate",
        "result_schema_meta",
    }
)


HOLDOUT_KINDS: tuple[str, ...] = (
    "new_seeds",
    "new_builds",
    "held_out_split",
    "new_system",
    "literature_prediction",
)
HOLDOUT_SPLIT_UNIT_RANKS: dict[str, int] = {
    "seed": 0,
    "build": 1,
    "system": 2,
}
FORBIDDEN_SPLIT_UNITS: frozenset[str] = frozenset({"frame", "time"})
FORBIDDEN_HOLDOUT_KINDS: frozenset[str] = frozenset({"frame_split", "time_split"})
HOLDOUT_KEYS: frozenset[str] = frozenset(
    {"kind", "unit", "split_manifest", "description", "attestation", "pool", "floor"}
)
PROVENANCE_KEYS: frozenset[str] = frozenset(
    {
        "derived_from_observation",
        "track_packages",
        "anchor_timeout_s",
        "env_capture",
        "probe_timeout_s",
        "shim_hash_budget_s",
        "n_seeds",
        "scatter_ref",
        "sigma_est",
        "se_est",
    }
)

PORT_PROVENANCE_RELATIONSHIPS: frozenset[str] = frozenset(
    {"vendored", "ported", "derived", "inspired", "clean_room"}
)
PORT_PROVENANCE_ENTRY_KEYS: frozenset[str] = frozenset(
    {
        "upstream",
        "relationship",
        "revision",
        "licence",
        "licence_sha256",
        "waiver_reason",
        "read_upstream_source",
        "module",
        "cleanroom_record_id",
    }
)
PORT_PROVENANCE_KEYS: frozenset[str] = PORT_PROVENANCE_ENTRY_KEYS | frozenset({"modules"})

PARITY_COMPARISON_KINDS: frozenset[str] = frozenset({"reference", "self_consistency", "golden_pin"})
PARITY_LAYERS_UNDER_TEST: frozenset[str] = frozenset(
    {"kernel", "module", "model", "pipeline", "api", "cli"}
)

#: Keys the sidecar `[parity]` table accepts (WP19, #6928, #2322). `record` names the parity record;
#: `declaration` is the path, relative to the sidecar, of the record's `*.parity.bth.toml`.
#: `min_parity_ring`, `required_capabilities`, and `allow_child_version_skew` configure
#: cluster capability-skew gating. Non-parity-record sidecars (when `record` is absent) may
#: declare `comparison_kind`, `layer_under_test`, and `oracle` (#2322).
PARITY_SIDECAR_KEYS: frozenset[str] = frozenset(
    {
        "record",
        "declaration",
        "min_parity_ring",
        "required_capabilities",
        "allow_child_version_skew",
        "regime",
        "comparison_kind",
        "layer_under_test",
        "oracle",
        "inputs",
        "corpus_file",
    }
)
#: A parity record id, as in a declaration (spec 261123 §3.2).
_PARITY_RECORD_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,80}")

HYPOTHESIS_KEYS: frozenset[str] = frozenset(
    {
        "rivals",
        "discriminating_pilot",
        "which_source_may_lose",
        "source_may_lose",
        "pitfalls",
        "remediations",
    }
)
CONTINUOUS_POPPER_METHODS: frozenset[str] = frozenset({"gaussian", "subgaussian"})
POPPER_CONTINUOUS_KEYS: frozenset[str] = frozenset(
    {"metric", "null_mean", "alt_mean", "std", "null_std", "alt_std", "method"}
)


@dataclass
class HypothesisSpec:
    """Optional structured `[hypothesis]` block for rival/pilot/pitfall pre-registration (#3098)."""

    rivals: list[str] = field(default_factory=list)
    discriminating_pilot: str = ""
    which_source_may_lose: str = ""
    pitfalls: list[str] = field(default_factory=list)
    remediations: list[str] = field(default_factory=list)
    unknown_keys: list[str] = field(default_factory=list)
    malformed_fields: dict[str, str] = field(default_factory=dict)


@dataclass
class ContinuousPopperSpec:
    """Optional `[popper.continuous]` spec deriving sequential e-values from a float metric."""

    metric: str = ""
    null_mean: float | None = None
    alt_mean: float | None = None
    std: float | None = None
    null_std: float | None = None
    alt_std: float | None = None
    method: str = "gaussian"
    unknown_keys: list[str] = field(default_factory=list)


@dataclass
class HoldoutSpec:
    """Independent test-data specification for observation-promoted runs (`[holdout]`, spec §3.4)."""

    kind: str = ""
    unit: str = ""
    split_manifest: str = ""
    description: str = ""
    attestation: str = ""
    pool: list[str] = field(default_factory=list)
    floor: int | None = None


def holdout_rank(holdout: HoldoutSpec, *, split_timing_ok: bool | None = None) -> int | None:
    """Return the holdout rank (0..3) per spec §3.4, or None when kind/unit is invalid.

    Rank 0 (`new_seeds`, `held_out_split` with `unit='seed'`, or `held_out_split` lacking
    verified pre-source-run timing) is a kill test only and cannot promote to confirmatory.
    """
    kind = (holdout.kind or "").strip()
    if kind == "new_seeds":
        return 0
    if kind == "new_builds":
        return 1
    if kind == "held_out_split":
        unit = (holdout.unit or "").strip()
        if unit not in HOLDOUT_SPLIT_UNIT_RANKS:
            return None
        base = min(2, HOLDOUT_SPLIT_UNIT_RANKS[unit])
        if split_timing_ok is False:
            return 0
        return base
    if kind in ("new_system", "literature_prediction"):
        return 3
    return None


def canonical_outcomes_signature(outcomes: dict[str, OutcomeSpec]) -> str:
    """Return a deterministic SHA256 over canonicalized `[outcomes]` (C3 laundering tripwire)."""
    if not outcomes:
        return ""
    rows = [
        {
            "label": label,
            "condition": " ".join((spec.condition or "").split()),
            "decision": " ".join((spec.decision or "").split()),
            "is_residual": bool(spec.is_residual),
        }
        for label, spec in sorted(outcomes.items())
    ]
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


ENFORCED_DIRS = {"experiments", "benchmarks", "validation"}

# Outcome labels bathos assigns itself out-of-band, never via evaluate_outcome's condition
# matching against a user-authored [outcomes.<label>] block. Note "error"/"unknown" are NOT
# in this set despite also being runner.py fallback values -- both are long-standing,
# user-declarable outcome labels (e.g. a sidecar's own catch-all residual branch is
# conventionally named [outcomes.unknown]; see tests/test_validate.py), so reserving them
# here would be a breaking change to existing sidecars. invalid_measurement (debt #1071) is
# new and bathos-exclusive: set only by the [differential] pre-flight short-circuit in
# runner.py when the instrument-sensitivity invariant fails to fire -- declaring it yourself
# would let a sidecar silently redefine what "the measurement is broken" means.
#
# "observed" (spec §3.2, epistemic class) is what exploratory and calibrating runs store as their
# outcome: a value was recorded, no verdict was reached. It is bathos-exclusive for the same reason.
# Bathos-exclusive epistemic trajectory disposition labels (item #3097).
# Never user-declarable in [outcomes.*]; always neutral for e-values and pass/fail obligations.
EPISTEMIC_OUTCOME_LABELS = frozenset(
    {"undecidable_with_this_data", "escalated", "stopped_no_decision_change"}
)

RESERVED_OUTCOME_LABELS = {
    "invalid_measurement",
    "observed",
    "invariant_fail",
    *EPISTEMIC_OUTCOME_LABELS,
}

# Labels that never open an outcome_failed obligation (spec 261015 §3.2, C5). "observed" is what
# exploratory and calibrating runs store; "invalid_measurement" is the instrument-failure label
# (debt #1071); "invariant_fail" is a violated [invariants] assertion (spec 260707 §3.3);
# EPISTEMIC_OUTCOME_LABELS are trajectory dispositions (#3097).
# All of them are neutral: no failure, no e-value evidence.
NEUTRAL_OUTCOME_LABELS = (
    frozenset({"", "unknown", "observed", "invalid_measurement", "invariant_fail"})
    | EPISTEMIC_OUTCOME_LABELS
)

# Canonical set: the advisory vocabulary for stage_name values.
# These are best-practice values discovered from real stage_name usage.
# Not enforced in the schema — only advisory in CI lint.
CANONICAL_STAGES = {
    "exploration",
    "calibration",
    "validation",
    "ablation",
    "production",
    "spike",
}

# Epistemic class of a run (spec §3.1). Resolved once at run start by resolve_epistemic_class.
EPISTEMIC_CLASSES = ("spike", "exploratory", "calibrating", "confirmatory", "legacy")

STAGE_ALIASES: dict[str, str] = {
    "confirmatory": "validation",
    "power": "validation",
}

STAGE_TO_EPISTEMIC_TIER: dict[str, str] = {
    "validation": "confirmatory",
    "ablation": "confirmatory",
    "production": "confirmatory",
    "confirmatory": "confirmatory",
    "power": "confirmatory",
    "calibration": "calibrating",
    "exploration": "exploratory",
    "spike": "spike",
}


def resolve_epistemic_tier(
    *,
    stage_name_declared: bool,
    stage_name_raw: str | None,
    epistemic_class: str | None = None,
) -> str:
    if not stage_name_declared:
        return "undeclared"
    if stage_name_raw and stage_name_raw in STAGE_TO_EPISTEMIC_TIER:
        return STAGE_TO_EPISTEMIC_TIER[stage_name_raw]
    if epistemic_class in ("confirmatory", "calibrating", "exploratory", "spike"):
        return epistemic_class
    return "undeclared"


def _hydrate(tp, value):
    """Rebuild `value` (JSON-decoded) as the annotated type `tp`: dataclasses and enums are
    reconstructed, `list` becomes `tuple` where annotated, everything else passes through."""
    if value is None:
        return None
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        return _hydrate(args[0], value) if len(args) == 1 else value
    if origin is dict:
        args = typing.get_args(tp)
        if len(args) == 2 and isinstance(value, dict):
            # a null table entry (e.g. `outcomes = {"x": null}`) reads as an empty one
            empty = {} if dataclasses.is_dataclass(args[1]) else None
            return {
                k: _hydrate(args[1], empty if v is None and empty is not None else v)
                for k, v in value.items()
            }
        return value
    if origin in (list, tuple):
        args = typing.get_args(tp)
        if not isinstance(value, (list, tuple)):
            return value
        items = [_hydrate(args[0], v) if args else v for v in value]
        return tuple(items) if origin is tuple else items
    if isinstance(tp, type):
        if issubclass(tp, Enum):
            return tp(value)
        if dataclasses.is_dataclass(tp) and isinstance(value, dict):
            return _hydrate_dataclass(tp, value)
    return value


def _hydrate_dataclass(cls, data: dict):
    hints = typing.get_type_hints(cls)
    kwargs = {}
    for f in dataclasses.fields(cls):
        if not f.init:
            continue
        if f.name in data:
            kwargs[f.name] = _hydrate(hints[f.name], data[f.name])
        elif (
            f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING
            and hints[f.name] is str
        ):
            # A required string the declaration never carried (e.g. an outcome with no
            # `decision`): the old rebuild read these as "", and so does this one.
            kwargs[f.name] = ""
    return cls(**kwargs)


def _str_list(value) -> list[str]:
    """Coerce a sidecar list-of-ids field to list[str], tolerating a bare string. (#3717)

    Returns [] for None/absent so an unset field is indistinguishable from an empty one --
    both mean "this run declares no clause coverage".
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return []


# Every key parse_sidecar reads from the [experiment] table. Keep in sync with the
# `section.get(...)` calls in the experiment branch of parse_sidecar.
EXPERIMENT_KEYS: frozenset[str] = frozenset(
    {
        "hypothesis",
        "question",  # exploratory sidecars state a question instead of a hypothesis (spec 261015)
        "stage_name",
        "novel",
        "agent_mode",
        "claim_discriminates",
        "claim_isolates",
        "question_slug",
        "reopen_reason",
        "declared_levels",
        "excluded_levels",
        "deterministic",
        "stochastic",
        "allow_stage_fail",
    }
)


def _parse_port_provenance_entry(
    raw: dict[str, Any],
    *,
    where: str,
    allow_modules_key: bool = False,
) -> tuple[PortProvenanceEntry, tuple[str, ...]]:
    allowed = PORT_PROVENANCE_KEYS if allow_modules_key else PORT_PROVENANCE_ENTRY_KEYS
    unknown = tuple(sorted(k for k in raw if k not in allowed))
    errors: list[str] = []

    def _opt_str(key: str) -> str:
        val = raw.get(key)
        if val is None:
            return ""
        if not isinstance(val, str):
            errors.append(f"{where}.{key} must be a string, got {type(val).__name__}")
            return ""
        return val.strip()

    read_upstream: bool | None = None
    if "read_upstream_source" in raw and raw["read_upstream_source"] is not None:
        val = raw["read_upstream_source"]
        if isinstance(val, bool):
            read_upstream = val
        else:
            errors.append(f"{where}.read_upstream_source must be a bool, got {type(val).__name__}")

    return (
        PortProvenanceEntry(
            upstream=_opt_str("upstream"),
            relationship=_opt_str("relationship"),
            revision=_opt_str("revision"),
            licence=_opt_str("licence"),
            licence_sha256=_opt_str("licence_sha256"),
            waiver_reason=_opt_str("waiver_reason"),
            read_upstream_source=read_upstream,
            module=_opt_str("module"),
            cleanroom_record_id=_opt_str("cleanroom_record_id"),
            parse_errors=tuple(errors),
        ),
        unknown,
    )


def _parse_port_provenance_block(raw: Any, path: Path) -> PortProvenanceBlock:
    if not isinstance(raw, dict):
        msg = f"{path}: [port_provenance] must be a table, got {type(raw).__name__}"
        logger.warning(msg)
        return PortProvenanceBlock(parse_errors=(msg,))

    top_entry, unknown = _parse_port_provenance_entry(
        raw, where="port_provenance", allow_modules_key=True
    )
    errors: list[str] = list(top_entry.parse_errors)
    modules: list[PortProvenanceEntry] = []

    raw_mods = raw.get("modules")
    if raw_mods is not None:
        if isinstance(raw_mods, list):
            for idx, item in enumerate(raw_mods):
                if not isinstance(item, dict):
                    errors.append(
                        f"port_provenance.modules[{idx}] must be a table, got {type(item).__name__}"
                    )
                    continue
                mod_entry, mod_unknown = _parse_port_provenance_entry(
                    item, where=f"port_provenance.modules[{idx}]"
                )
                errors.extend(mod_entry.parse_errors)
                if mod_unknown:
                    errors.append(
                        f"port_provenance.modules[{idx}] has unknown keys: {', '.join(mod_unknown)}"
                    )
                modules.append(mod_entry)
        elif isinstance(raw_mods, dict):
            for mod_name, item in raw_mods.items():
                if not isinstance(item, dict):
                    errors.append(
                        f"port_provenance.modules.{mod_name} must be a table, got {type(item).__name__}"
                    )
                    continue
                item_with_mod = {"module": str(mod_name), **item}
                mod_entry, mod_unknown = _parse_port_provenance_entry(
                    item_with_mod, where=f"port_provenance.modules.{mod_name}"
                )
                errors.extend(mod_entry.parse_errors)
                if mod_unknown:
                    errors.append(
                        f"port_provenance.modules.{mod_name} has unknown keys: {', '.join(mod_unknown)}"
                    )
                modules.append(mod_entry)
        else:
            errors.append(
                f"port_provenance.modules must be a list or table, got {type(raw_mods).__name__}"
            )

    if unknown:
        logger.warning(f"{path}: unknown keys in [port_provenance]: {', '.join(unknown)}")
    for err in errors:
        logger.warning(f"{path}: {err}")

    return PortProvenanceBlock(
        upstream=top_entry.upstream,
        relationship=top_entry.relationship,
        revision=top_entry.revision,
        licence=top_entry.licence,
        licence_sha256=top_entry.licence_sha256,
        waiver_reason=top_entry.waiver_reason,
        read_upstream_source=top_entry.read_upstream_source,
        module=top_entry.module,
        cleanroom_record_id=top_entry.cleanroom_record_id,
        modules=tuple(modules),
        unknown_keys=unknown,
        parse_errors=tuple(errors),
    )


def parse_sidecar(path: Path) -> Sidecar:
    try:
        # One read: the parse and the recorded source_sha256 come from the same bytes (WP19).
        sidecar_bytes = path.read_bytes()
        data = tomllib.loads(sidecar_bytes.decode("utf-8"))
    except Exception as e:
        event("sidecar.parse_error", path=str(path), exc_type=type(e).__name__, exc_msg=str(e))
        raise SidecarError(f"Failed to parse {path}: {e}") from e

    if "premises" in data and (
        "project" in data
        or "claim" in data
        or "attestation" in data
        or (
            "parity" in data
            and not any(k in data for k in ("experiment", "benchmark", "validation", "debug"))
        )
        or is_parity_or_discrepancy_toml(path)
        or path.name in {"claim.bth.toml", "parity.bth.toml"}
        or path.name.endswith((".attestation.bth.toml", ".bth.lock.toml"))
    ):
        raise SidecarError(
            f"{path}: [premises]/[[premises]] are only allowed in script sidecars, "
            "not in project .bth.toml or non-sidecar artifact files"
        )

    is_non_sidecar_file = (
        "project" in data
        or "claim" in data
        or "attestation" in data
        or (
            "parity" in data
            and not any(k in data for k in ("experiment", "benchmark", "validation", "debug"))
        )
        or is_parity_or_discrepancy_toml(path)
        or path.name in {"claim.bth.toml", "parity.bth.toml"}
        or path.name.endswith((".attestation.bth.toml", ".bth.lock.toml"))
    )
    if is_non_sidecar_file:
        forbidden_present = sorted(
            k
            for k in FORBIDDEN_SIDECAR_ONLY_TABLES
            if k in data
            and not (
                k == "assumptions"
                and (
                    "claim" in data
                    or path.name == "claim.bth.toml"
                    or path.name.endswith(".claim.toml")
                )
                and "project" not in data
            )
        )
        if forbidden_present:
            raise SidecarError(
                f"{path}: {', '.join(forbidden_present)} are only allowed in script sidecars, "
                "not in project .bth.toml or non-sidecar artifact files"
            )
        if "ratchet" in data and "project" not in data:
            raise SidecarError(
                f"{path}: [ratchet] is only allowed in script sidecars or project .bth.toml, "
                "not in non-sidecar artifact files"
            )

    sidecar = None
    if "experiment" in data:
        kind = SidecarKind.EXPERIMENT
        section = data["experiment"]
        outcomes = _parse_outcomes(data, path)

        # Parse stage_name with validation and coercion. The literal is kept in stage_name_raw
        # so epistemic-class resolution can fail closed on a typo (spec §3.1).
        stage_declared = "stage_name" in section
        stage_raw = str(section["stage_name"]) if stage_declared else None
        stage_name = section.get("stage_name", "exploration")
        if isinstance(stage_name, str) and stage_name in STAGE_ALIASES:
            stage_name = STAGE_ALIASES[stage_name]
        if not (isinstance(stage_name, str) and stage_name in CANONICAL_STAGES):
            logger.warning(
                f"Invalid stage_name '{stage_name}' in {path}; must be one of {CANONICAL_STAGES}. "
                "Coercing to 'exploration'."
            )
            stage_name = "exploration"

        # Parse novel field
        novel = bool(section.get("novel", False))
        deterministic = bool(section.get("deterministic", False))
        stochastic = bool(section.get("stochastic", False))
        allow_stage_fail_exp = bool(section.get("allow_stage_fail", False))

        question = section.get("question")
        if question is not None:
            question = str(question)

        question_slug = str(section.get("question_slug", ""))
        reopen_reason = str(section.get("reopen_reason", ""))

        sidecar = Sidecar(
            kind=kind,
            hypothesis=section.get("hypothesis", ""),
            stage_name=stage_name,
            stage_name_declared=stage_declared,
            stage_name_raw=stage_raw,
            question=question,
            question_slug=question_slug,
            reopen_reason=reopen_reason,
            novel=novel,
            outcomes=outcomes,
            result_schema=data.get("result_schema", {}),
            agent_mode=section.get("agent_mode", ""),
            claim_discriminates=_str_list(section.get("claim_discriminates")),
            claim_isolates=_str_list(section.get("claim_isolates")),
            unknown_experiment_keys=sorted(set(section) - EXPERIMENT_KEYS),
            deterministic=deterministic,
            stochastic=stochastic,
            allow_stage_fail=allow_stage_fail_exp,
        )
        popper = data.get("popper", {})
        if popper:
            sidecar.popper_null_pass_rate = popper.get("null_pass_rate")
            sidecar.popper_alt_pass_rate = popper.get("alt_pass_rate")
            sidecar.popper_stopping_threshold = popper.get("stopping_threshold")
            weights = popper.get("weights", {})
            if isinstance(weights, dict):
                sidecar.popper_weights = {k: float(v) for k, v in weights.items()}
            if "continuous" in popper:
                sidecar.popper_continuous = _parse_popper_continuous(popper["continuous"], path)

        # Parse [reproduction] block (optional)
        repro_data = data.get("reproduction", {})
        if repro_data:
            sidecar.reproduction = ReproductionBlock(
                reproduces_paper=repro_data.get("reproduces_paper", ""),
                reproduces_run=repro_data.get("reproduces_run", ""),
                tolerance_pct=repro_data.get("tolerance_pct", None),
                requires_pass_stem=repro_data.get("requires_pass_stem", ""),
                requires_parity_stem=repro_data.get("requires_parity_stem", ""),
                requires_pass_sidecar_sha256=repro_data.get("requires_pass_sidecar_sha256", ""),
                requires_pass_script_sha256=repro_data.get("requires_pass_script_sha256", ""),
            )
            # Warn on unknown keys in [reproduction]
            for key in repro_data:
                if key not in {
                    "reproduces_paper",
                    "reproduces_run",
                    "tolerance_pct",
                    "requires_pass_stem",
                    "requires_parity_stem",
                    "requires_pass_sidecar_sha256",
                    "requires_pass_script_sha256",
                }:
                    logger.warning(f"Unknown key in [reproduction]: {key!r}")

        # Parse [controls] block (optional)
        if "controls" in data:
            controls_data = data.get("controls", {})
            sidecar.controls = ControlsBlock(
                positive_outcome=controls_data.get("positive_outcome", []),
                negative_outcome=controls_data.get("negative_outcome", []),
            )
            # Warn on unknown keys in [controls]
            for key in controls_data:
                if key not in {"positive_outcome", "negative_outcome"}:
                    logger.warning(f"Unknown key in [controls]: {key!r}")

        # Parse [observe] block (optional, exploratory class, spec §3.2)
        if "observe" in data:
            obs = data.get("observe", {})
            planned = obs.get("planned_tests")
            if planned is not None and (isinstance(planned, bool) or not isinstance(planned, int)):
                raise SidecarError(f"[observe].planned_tests must be an integer in {path}")
            sidecar.observe = ObserveBlock(
                outputs=_str_list(obs.get("outputs")),
                looking_for=obs.get("looking_for"),
                sanity=_str_list(obs.get("sanity")),
                planned_tests=planned,
            )
            for key in obs:
                if key not in {"outputs", "looking_for", "sanity", "planned_tests"}:
                    logger.warning(f"Unknown key in [observe]: {key!r}")

        # Parse [calibrate] block (optional, calibrating class, spec §3.5, idea-004)
        if "calibrate" in data:
            sidecar.calibrate = _parse_calibrate(data["calibrate"], path)

        # Parse [differential] block (optional, debt #1071)
        if "differential" in data:
            diff_data = data.get("differential", {})
            sidecar.differential = DifferentialBlock(
                knob=diff_data.get("knob", ""),
                off=str(diff_data.get("off", "")),
                on=str(diff_data.get("on", "")),
                expect=diff_data.get("expect", "differs"),
                metric=diff_data.get("metric", ""),
                min_effect=diff_data.get("min_effect", None),
            )
            # Warn on unknown keys in [differential]
            for key in diff_data:
                if key not in {"knob", "off", "on", "expect", "metric", "min_effect"}:
                    logger.warning(f"Unknown key in [differential]: {key!r}")
    elif "benchmark" in data:
        kind = SidecarKind.BENCHMARK
        section = data["benchmark"]
        outcomes = _parse_outcomes(data, path)
        raw_rtc = section.get("regression_threshold_convention", "")
        if raw_rtc is not None and not isinstance(raw_rtc, str):
            raise SidecarError(
                f"{path}: [benchmark].regression_threshold_convention must be a string, "
                f"got {type(raw_rtc).__name__}"
            )
        sidecar = Sidecar(
            kind=kind,
            baseline_ref=section.get("baseline_ref", ""),
            metric=section.get("metric", ""),
            regression_threshold=section.get("regression_threshold", 0.0),
            regression_threshold_basis=section.get("regression_threshold_basis", ""),
            regression_threshold_convention=(raw_rtc or "").strip(),
            target=section.get("target", ""),
            outcomes=outcomes,
            result_schema=data.get("result_schema", {}),
            agent_mode=section.get("agent_mode", ""),
        )
    elif "validation" in data:
        kind = SidecarKind.VALIDATION
        section = data["validation"]
        outcomes = _parse_outcomes(data, path)
        sidecar = Sidecar(
            kind=kind,
            property=section.get("property", ""),
            reference=section.get("reference", ""),
            tolerance=section.get("tolerance", ""),
            outcomes=outcomes,
            result_schema=data.get("result_schema", {}),
            agent_mode=section.get("agent_mode", ""),
        )
    elif "debug" in data:
        kind = SidecarKind.DEBUG
        section = data["debug"]
        outcomes = _parse_outcomes(data, path)
        sidecar = Sidecar(
            kind=kind,
            symptom=section.get("symptom", ""),
            suspected_cause=section.get("suspected_cause", ""),
            verification=section.get("verification", ""),
            outcomes=outcomes,
            result_schema=data.get("result_schema", {}) or data.get("verdict_schema", {}),
            agent_mode=section.get("agent_mode", ""),
        )
    else:
        raise SidecarError(
            f"{path}: must have one of [experiment], [benchmark], [validation], [debug] sections"
        )

    if sidecar:
        sha256_val = hashlib.sha256(path.read_bytes()).hexdigest()
        outcome_labels = list(sidecar.outcomes.keys())
        event(
            "sidecar.parsed",
            path=str(path),
            sha256=sha256_val,
            outcomes=outcome_labels,
            kind=sidecar.kind.value,
        )

    # Parse [outputs] block (optional, all sidecar kinds): the declared output roots.
    if "outputs" in data:
        sidecar.outputs = _parse_outputs(data["outputs"], path)

    # Parse [breakdown] and [result_schema_meta] (optional, all sidecar kinds). Parsing only:
    # `validate_sidecar` reports the semantic errors; the runner and gates read the fields.
    if "breakdown" in data:
        sidecar.breakdown = _parse_breakdown(data["breakdown"], path)
    if "result_schema_meta" in data:
        sidecar.result_schema_meta = _parse_result_schema_meta(data["result_schema_meta"], path)

    # Parse [review] block (optional, build-order step 2). Applies to every sidecar kind,
    # not just experiments: a benchmark or validation script can equally rest on prior work.
    if "review" in data:
        review_data = data.get("review") or {}
        # A bare scalar/array `review = "..."` is legal TOML and satisfies the `in` test;
        # calling .get() on it would raise AttributeError out of parse_sidecar rather than
        # SidecarError. Treat a non-table as absent.
        if not isinstance(review_data, dict):
            logger.warning("[review] is not a table; ignoring")
            review_data = {}
        lit = [
            LiteratureReview(
                ref=str(e.get("ref", "")),
                claim=str(e.get("claim", "")),
                bears_on=str(e.get("bears_on", "")),
                disposition=str(e.get("disposition", "")),
                checked=str(e.get("checked", "")),
            )
            for e in review_data.get("literature", [])
            if isinstance(e, dict)
        ]
        impl = [
            ImplementationReview(
                source=str(e.get("source", "")),
                commit=str(e.get("commit", "")),
                what_was_checked=str(e.get("what_was_checked", "")),
                bears_on=str(e.get("bears_on", "")),
                disposition=str(e.get("disposition", "")),
            )
            for e in review_data.get("implementation", [])
            if isinstance(e, dict)
        ]
        sidecar.review = ReviewBlock(literature=lit, implementation=impl)
        for key in review_data:
            if key not in {"literature", "implementation"}:
                logger.warning(f"Unknown key in [review]: {key!r}")

    # Parse [status] block (optional, all sidecar kinds).
    if "status" in data:
        status_data = data.get("status") or {}
        if not isinstance(status_data, dict):
            logger.warning("[status] is not a table; ignoring")
            status_data = {}
        sidecar.status = StatusBlock(
            stale=bool(status_data.get("stale", False)),
            stale_reason=str(status_data.get("stale_reason", "")),
            superseded_by=str(status_data.get("superseded_by", "")),
        )
        for key in status_data:
            if key not in {"stale", "stale_reason", "superseded_by"}:
                logger.warning(f"Unknown key in [status]: {key!r}")

    # Parse [requires] and [budget] (optional, experiment sidecars only). Parsing only: the
    # gate that enforces them reads these fields later.
    if ("requires" in data or "budget" in data) and sidecar.kind != SidecarKind.EXPERIMENT:
        raise SidecarError(
            f"{path}: [requires] and [budget] are only allowed on [experiment] sidecars, "
            f"not on [{sidecar.kind.value}]"
        )
    if "requires" in data:
        sidecar.requires = _parse_requires(data["requires"], path)
    if "budget" in data:
        sidecar.budget = _parse_budget(data["budget"], path)

    # Parse [stepback] block (optional, all sidecar kinds; spec 261027).
    if "stepback" in data and isinstance(data["stepback"], dict):
        sidecar.stepback = dict(data["stepback"])

    # Parse [stoichiometry] and [reagents] (optional, experiment sidecars only; spec 261113 D1).
    if ("stoichiometry" in data or "reagents" in data) and sidecar.kind != SidecarKind.EXPERIMENT:
        raise SidecarError(
            f"{path}: [stoichiometry] and [reagents] are only allowed on [experiment] sidecars, "
            f"not on [{sidecar.kind.value}]"
        )
    if "stoichiometry" in data:
        sidecar.stoichiometry = _parse_stoichiometry(data["stoichiometry"], path)
    if "reagents" in data:
        sidecar.reagents = _parse_reagents(data["reagents"], path)
    if "invariants" in data:
        sidecar.invariants = _parse_invariants(data["invariants"], path)
    if "sanity" in data:
        sidecar.sanity = _parse_sanity(data["sanity"], path)
    declared_levels, excluded_levels = _parse_factors_and_exclusions(data, path)
    sidecar.declared_levels = declared_levels
    sidecar.excluded_levels = excluded_levels

    # Parse [provenance] block (optional; shares table with dependency_provenance.track_packages)
    if "provenance" in data:
        prov_data = data.get("provenance")
        if not isinstance(prov_data, dict):
            logger.warning("[provenance] is not a table; ignoring")
        else:
            raw_dfo = prov_data.get("derived_from_observation")
            if raw_dfo is not None:
                sidecar.derived_from_observation = str(raw_dfo).strip()
            raw_n_seeds = prov_data.get("n_seeds")
            if (
                raw_n_seeds is not None
                and not isinstance(raw_n_seeds, bool)
                and isinstance(raw_n_seeds, int)
            ):
                sidecar.provenance_n_seeds = raw_n_seeds
            raw_scatter_ref = prov_data.get("scatter_ref")
            if isinstance(raw_scatter_ref, str) and raw_scatter_ref.strip():
                sidecar.provenance_scatter_ref = raw_scatter_ref.strip()
            for est_key, attr_name in (
                ("sigma_est", "provenance_sigma_est"),
                ("se_est", "provenance_se_est"),
            ):
                raw_est = prov_data.get(est_key)
                if (
                    raw_est is not None
                    and not isinstance(raw_est, bool)
                    and isinstance(raw_est, (int, float))
                ):
                    setattr(sidecar, attr_name, float(raw_est))
            if "anchor_timeout_s" in prov_data:
                raw_budget = prov_data["anchor_timeout_s"]
                if (
                    isinstance(raw_budget, bool)
                    or not isinstance(raw_budget, int | float)
                    or not 0 < raw_budget <= 600
                ):
                    # Reading must not fail on a budget; the default applies and the warning says so.
                    logger.warning(
                        f"{path}: [provenance] anchor_timeout_s must be a number in (0, 600] "
                        f"(got {raw_budget!r}); using {DEFAULT_ANCHOR_TIMEOUT_S} s"
                    )
                else:
                    sidecar.anchor_timeout_s = float(raw_budget)
            for key in prov_data:
                if key not in PROVENANCE_KEYS:
                    logger.warning(f"Unknown key in [provenance]: {key!r}")

    if "port_provenance" in data:
        sidecar.port_provenance = _parse_port_provenance_block(data.get("port_provenance"), path)

    # Parse [stages.<name>] intermediate stage blocks (#7096 P2)
    if "stages" in data:
        stages_raw = data.get("stages")
        if not isinstance(stages_raw, dict):
            raise SidecarError(f"{path}: [stages] must be a table")
        if "allow_stage_fail" in stages_raw:
            sidecar.allow_stage_fail = sidecar.allow_stage_fail or bool(
                stages_raw["allow_stage_fail"]
            )
        for st_name, st_tbl in stages_raw.items():
            if st_name == "allow_stage_fail":
                continue
            if not isinstance(st_tbl, dict):
                raise SidecarError(f"{path}: [stages.{st_name}] must be a table")
            st_schema = st_tbl.get("result_schema", {})
            if not isinstance(st_schema, dict):
                raise SidecarError(f"{path}: [stages.{st_name}].result_schema must be a table")
            st_outcomes = _parse_outcomes_map(
                st_tbl.get("outcomes", {}), path, prefix=f"stages.{st_name}.outcomes"
            )
            sidecar.stages[str(st_name)] = StageSpec(
                result_schema=dict(st_schema),
                outcomes=st_outcomes,
                allow_stage_fail=bool(st_tbl.get("allow_stage_fail", False)),
            )

    # Parse [parity] block (optional, WP19): names the parity record this run is a pilot or
    # evidence run of. Reading never fails on it: a stored sidecar must still display, lint and
    # snapshot. A problem with the `record` binding is kept in parity_binding_error, and the
    # launch path turns it into an `uncommitted` status with that reason (prereg_status).
    # Unknown keys and an old `[parity] run_type = ...` table (tests/test_outputs_remote_binding.py)
    # only warn. Only genuinely malformed TOML raises.
    if "parity" in data:
        parity_data = data.get("parity")
        allowed = ", ".join(sorted(PARITY_SIDECAR_KEYS))
        if not isinstance(parity_data, dict):
            logger.warning(f"{path}: [parity] is not a table; ignoring")
            parity_data = {}
        for key in parity_data:
            if key not in PARITY_SIDECAR_KEYS:
                logger.warning(
                    f"{path}: unknown key in [parity]: {key!r} (allowed keys: {allowed})"
                )
        if "record" in parity_data:
            raw_record = parity_data.get("record")
            if not isinstance(raw_record, str) or not _PARITY_RECORD_ID_RE.fullmatch(raw_record):
                logger.warning(
                    f"{path}: [parity] record must match {_PARITY_RECORD_ID_RE.pattern} "
                    f"(got {raw_record!r}; allowed keys: {allowed})"
                )
                sidecar.parity_binding_error = "record_invalid"
            else:
                sidecar.parity_record = raw_record
                raw_decl = parity_data.get("declaration")
                decl = raw_decl.strip() if isinstance(raw_decl, str) else ""
                sidecar.parity_declaration = decl
                if not decl:
                    sidecar.parity_binding_error = "declaration_missing"
                elif Path(decl).is_absolute():
                    sidecar.parity_binding_error = "declaration_absolute"
        if "min_parity_ring" in parity_data:
            raw_ring = parity_data.get("min_parity_ring")
            if isinstance(raw_ring, int) and not isinstance(raw_ring, bool) and raw_ring >= 0:
                sidecar.parity_min_ring = raw_ring
            else:
                logger.warning(
                    f"{path}: [parity] min_parity_ring must be a non-negative integer "
                    f"(got {raw_ring!r}); ignoring"
                )
        if "required_capabilities" in parity_data:
            raw_caps = parity_data.get("required_capabilities")
            if isinstance(raw_caps, list) and all(
                isinstance(c, str) and c.strip() for c in raw_caps
            ):
                sidecar.parity_required_capabilities = [c.strip() for c in raw_caps]
            else:
                logger.warning(
                    f"{path}: [parity] required_capabilities must be a list of non-empty strings "
                    f"(got {raw_caps!r}); ignoring"
                )
        if "allow_child_version_skew" in parity_data:
            raw_skew = parity_data.get("allow_child_version_skew")
            if isinstance(raw_skew, bool):
                sidecar.parity_allow_child_version_skew = raw_skew
            else:
                logger.warning(
                    f"{path}: [parity] allow_child_version_skew must be a bool "
                    f"(got {raw_skew!r}); ignoring"
                )
        if "regime" in parity_data:
            parsed_regime, regime_err = _parse_parity_regime_lenient(parity_data.get("regime"))
            sidecar.parity_regime = parsed_regime
            if regime_err:
                sidecar.parity_regime_error = regime_err
                logger.warning(f"{path}: [parity.regime] {regime_err}")
        scope_errors: list[str] = []
        if "comparison_kind" in parity_data:
            raw_ck = parity_data.get("comparison_kind")
            if isinstance(raw_ck, str) and raw_ck.strip():
                ck = raw_ck.strip()
                sidecar.parity_comparison_kind = ck
                if ck not in PARITY_COMPARISON_KINDS:
                    msg = (
                        f"comparison_kind must be one of {sorted(PARITY_COMPARISON_KINDS)} "
                        f"(got {ck!r})"
                    )
                    scope_errors.append(msg)
                    logger.warning(f"{path}: [parity] {msg}")
            else:
                msg = f"comparison_kind must be a non-empty string (got {raw_ck!r})"
                scope_errors.append(msg)
                logger.warning(f"{path}: [parity] {msg}")
        if "layer_under_test" in parity_data:
            raw_lut = parity_data.get("layer_under_test")
            if isinstance(raw_lut, str) and raw_lut.strip():
                lut = raw_lut.strip()
                sidecar.parity_layer_under_test = lut
                if lut not in PARITY_LAYERS_UNDER_TEST:
                    msg = (
                        f"layer_under_test must be one of {sorted(PARITY_LAYERS_UNDER_TEST)} "
                        f"(got {lut!r})"
                    )
                    scope_errors.append(msg)
                    logger.warning(f"{path}: [parity] {msg}")
            else:
                msg = f"layer_under_test must be a non-empty string (got {raw_lut!r})"
                scope_errors.append(msg)
                logger.warning(f"{path}: [parity] {msg}")
        if "oracle" in parity_data:
            raw_oracle = parity_data.get("oracle")
            if isinstance(raw_oracle, str) and raw_oracle.strip():
                sidecar.parity_oracle = raw_oracle.strip()
            else:
                msg = f"oracle must be a non-empty string (got {raw_oracle!r})"
                scope_errors.append(msg)
                logger.warning(f"{path}: [parity] {msg}")
        if scope_errors:
            sidecar.parity_scope_error = "; ".join(scope_errors)
        if "inputs" in parity_data:
            raw_inputs = parity_data.get("inputs")
            if (
                isinstance(raw_inputs, list)
                and raw_inputs
                and all(isinstance(item, str) and item.strip() for item in raw_inputs)
            ):
                sidecar.parity_inputs = [item.strip() for item in raw_inputs]
            else:
                sidecar.parity_inputs_error = "inputs_invalid"
                logger.warning(
                    f"{path}: [parity] inputs must be a non-empty list of non-empty strings "
                    f"(got {raw_inputs!r})"
                )
        if "corpus_file" in parity_data:
            raw_cf = parity_data.get("corpus_file")
            if isinstance(raw_cf, str) and raw_cf.strip():
                sidecar.parity_corpus_file = raw_cf.strip()
            else:
                sidecar.parity_inputs_error = "corpus_file_invalid"
                logger.warning(
                    f"{path}: [parity] corpus_file must be a non-empty string (got {raw_cf!r})"
                )

    # Parse [holdout] block (optional, experiment/benchmark sidecars, spec 261015 §3.4, #4025)
    if "holdout" in data:
        holdout_data = data.get("holdout")
        if not isinstance(holdout_data, dict):
            raise SidecarError(f"{path}: [holdout] must be a table")
        raw_pool = holdout_data.get("pool")
        parsed_pool: list[str] = []
        if raw_pool is not None:
            if not isinstance(raw_pool, list) or any(
                not isinstance(item, str) or not item.strip() for item in raw_pool
            ):
                raise SidecarError(f"{path}: [holdout].pool must be a list of non-empty strings")
            parsed_pool = [item.strip() for item in raw_pool]
        raw_floor = holdout_data.get("floor")
        parsed_floor: int | None = None
        if raw_floor is not None:
            if isinstance(raw_floor, bool) or not isinstance(raw_floor, int):
                raise SidecarError(
                    f"{path}: [holdout].floor must be an integer, got {type(raw_floor).__name__}"
                )
            parsed_floor = raw_floor
        sidecar.holdout = HoldoutSpec(
            kind=str(holdout_data.get("kind", "") or "").strip(),
            unit=str(holdout_data.get("unit", "") or "").strip(),
            split_manifest=str(holdout_data.get("split_manifest", "") or "").strip(),
            description=str(holdout_data.get("description", "") or "").strip(),
            attestation=str(holdout_data.get("attestation", "") or "").strip(),
            pool=parsed_pool,
            floor=parsed_floor,
        )
        for key in holdout_data:
            if key not in HOLDOUT_KEYS:
                logger.warning(f"Unknown key in [holdout]: {key!r}")

    # Parse [hypothesis] block (optional, #3098)
    if "hypothesis" in data:
        sidecar.hypothesis_spec = _parse_hypothesis(data["hypothesis"], path)

    # Parse [[premises]] or [premises.<id>] (optional, all sidecar kinds, #3711)
    if "premises" in data:
        sidecar.premises = _parse_premises(data["premises"], path)

    # Parse [calibration_gate], [estimand], [[nulls]], [[assumptions]] (spec 261130)
    if "calibration_gate" in data:
        sidecar.calibration_gate = _parse_calibration_gate(data["calibration_gate"], path)
    if "estimand" in data:
        sidecar.estimand = _parse_estimand(data["estimand"], path)
    if "nulls" in data:
        sidecar.nulls = _parse_nulls(data["nulls"], path)
    if "assumptions" in data:
        sidecar.assumptions = _parse_assumptions(data["assumptions"], path)
    # Parse [direction] block (experiment, benchmark, validation only; #3353)
    if "direction" in data:
        if sidecar.kind not in (
            SidecarKind.EXPERIMENT,
            SidecarKind.BENCHMARK,
            SidecarKind.VALIDATION,
        ):
            raise SidecarError(
                f"{path}: [direction] is only allowed on [experiment], [benchmark], or "
                f"[validation] sidecars, not [{sidecar.kind.value}]"
            )
        sidecar.direction = _parse_direction(data["direction"], path)

    # Parse [ratchet] block (experiment, benchmark, validation only; #4023)
    if "ratchet" in data:
        if sidecar.kind not in (
            SidecarKind.EXPERIMENT,
            SidecarKind.BENCHMARK,
            SidecarKind.VALIDATION,
        ):
            raise SidecarError(
                f"{path}: [ratchet] is only allowed on [experiment], [benchmark], or "
                f"[validation] sidecars, not [{sidecar.kind.value}]"
            )
        sidecar.ratchet = _parse_ratchet(data["ratchet"], path, sidecar=sidecar)

    sidecar.source_sha256 = hashlib.sha256(sidecar_bytes).hexdigest()
    return sidecar


def _parse_parity_regime_lenient(raw: object) -> tuple[dict[str, Any], str]:
    """Leniently parse `[parity.regime]` on sidecar read (never raises `SidecarError`).

    Stores valid scalar or list-of-scalar entries in the returned dict and reports
    non-table/invalid entries in the error string for downstream validators.
    """
    if not isinstance(raw, dict):
        return {}, f"must be a table, got {type(raw).__name__}"

    parsed: dict[str, Any] = {}
    errors: list[str] = []
    for raw_k, raw_v in raw.items():
        key = str(raw_k).strip()
        if not key:
            errors.append("regime key must not be blank")
            continue
        if isinstance(raw_v, (bool, int)):
            parsed[key] = raw_v
        elif isinstance(raw_v, float):
            if not math.isfinite(raw_v):
                errors.append(f"{key} must be finite, got {raw_v!r}")
            else:
                parsed[key] = raw_v
        elif isinstance(raw_v, str):
            stripped = raw_v.strip()
            if not stripped:
                errors.append(f"{key} must not be empty")
            else:
                parsed[key] = stripped
        elif isinstance(raw_v, list):
            if not raw_v:
                errors.append(f"{key} list must not be empty")
                continue
            items: list[Any] = []
            bad_item = False
            for idx, item in enumerate(raw_v):
                if isinstance(item, (bool, int)):
                    items.append(item)
                elif isinstance(item, float):
                    if not math.isfinite(item):
                        errors.append(f"{key}[{idx}] must be finite, got {item!r}")
                        bad_item = True
                        break
                    items.append(item)
                elif isinstance(item, str):
                    stripped_item = item.strip()
                    if not stripped_item:
                        errors.append(f"{key}[{idx}] must not be empty")
                        bad_item = True
                        break
                    items.append(stripped_item)
                else:
                    errors.append(f"{key}[{idx}] must be a scalar, got {type(item).__name__}")
                    bad_item = True
                    break
            if not bad_item:
                parsed[key] = items
        else:
            errors.append(f"{key} must be a scalar or list of scalars, got {type(raw_v).__name__}")
    return parsed, "; ".join(errors)


def _parse_str_list_field(raw_val: object, field_name: str, malformed: dict[str, str]) -> list[str]:
    """Parse a list-of-non-empty-strings TOML field, recording shape issues in `malformed`."""
    if raw_val is None:
        return []
    if not isinstance(raw_val, list):
        malformed[field_name] = f"must be a list of strings, got {type(raw_val).__name__}"
        return []
    out: list[str] = []
    for idx, item in enumerate(raw_val):
        if not isinstance(item, str):
            malformed[field_name] = f"entry [{idx}] must be a string, got {type(item).__name__}"
            return []
        stripped = item.strip()
        if not stripped:
            malformed[field_name] = f"entry [{idx}] must not be empty"
            return []
        out.append(stripped)
    return out


def _parse_hypothesis(raw: object, path: Path) -> HypothesisSpec:
    """Parse top-level `[hypothesis]` table (#3098)."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [hypothesis] must be a table")

    malformed: dict[str, str] = {}
    unknown = sorted(set(raw) - HYPOTHESIS_KEYS)

    rivals = _parse_str_list_field(raw.get("rivals"), "rivals", malformed)

    raw_pilot = raw.get("discriminating_pilot")
    if raw_pilot is None:
        discriminating_pilot = ""
    elif not isinstance(raw_pilot, str):
        malformed["discriminating_pilot"] = f"must be a string, got {type(raw_pilot).__name__}"
        discriminating_pilot = ""
    else:
        discriminating_pilot = raw_pilot.strip()

    has_canonical_source = "which_source_may_lose" in raw
    has_alias_source = "source_may_lose" in raw
    which_source_may_lose = ""
    if has_canonical_source:
        raw_src = raw["which_source_may_lose"]
        if not isinstance(raw_src, str):
            malformed["which_source_may_lose"] = f"must be a string, got {type(raw_src).__name__}"
        else:
            which_source_may_lose = raw_src.strip()
    if has_alias_source:
        raw_alias = raw["source_may_lose"]
        if not isinstance(raw_alias, str):
            malformed["which_source_may_lose"] = f"must be a string, got {type(raw_alias).__name__}"
        elif (
            has_canonical_source
            and which_source_may_lose
            and raw_alias.strip() != which_source_may_lose
        ):
            malformed["which_source_may_lose"] = (
                "conflicting 'which_source_may_lose' and 'source_may_lose' values"
            )
        elif not has_canonical_source:
            which_source_may_lose = raw_alias.strip()

    raw_pitfalls = raw.get("pitfalls")
    raw_remediations = raw.get("remediations")
    pitfalls: list[str] = []
    remediations: list[str] = []

    if (
        isinstance(raw_pitfalls, list)
        and raw_pitfalls
        and all(isinstance(item, dict) for item in raw_pitfalls)
    ):
        for idx, item in enumerate(raw_pitfalls):
            extra_item_keys = set(item) - {"pitfall", "description", "name", "remediation"}
            if extra_item_keys:
                malformed["pitfalls"] = (
                    f"entry [{idx}] has unknown key(s): {', '.join(sorted(extra_item_keys))}"
                )
                break
            p_val = item.get("pitfall")
            if p_val is None:
                p_val = item.get("description")
            if p_val is None:
                p_val = item.get("name")
            r_val = item.get("remediation")
            if not isinstance(p_val, str) or not p_val.strip():
                malformed["pitfalls"] = f"entry [{idx}] requires a non-empty 'pitfall' string"
                break
            if not isinstance(r_val, str) or not r_val.strip():
                malformed["remediations"] = (
                    f"pitfalls[{idx}] requires a non-empty 'remediation' string"
                )
                break
            pitfalls.append(p_val.strip())
            remediations.append(r_val.strip())
        if raw_remediations is not None:
            remediations.extend(_parse_str_list_field(raw_remediations, "remediations", malformed))
    else:
        pitfalls = _parse_str_list_field(raw_pitfalls, "pitfalls", malformed)
        remediations = _parse_str_list_field(raw_remediations, "remediations", malformed)

    return HypothesisSpec(
        rivals=rivals,
        discriminating_pilot=discriminating_pilot,
        which_source_may_lose=which_source_may_lose,
        pitfalls=pitfalls,
        remediations=remediations,
        unknown_keys=unknown,
        malformed_fields=malformed,
    )


def _opt_popper_float(raw: dict[str, object], key: str, path: Path) -> float | None:
    if key not in raw or raw[key] is None:
        return None
    val = raw[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SidecarError(
            f"{path}: [popper.continuous].{key} must be a number, got {type(val).__name__}"
        )
    return float(val)


def _parse_popper_continuous(raw: object, path: Path) -> ContinuousPopperSpec:
    """Parse `[popper.continuous]` sub-table."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [popper.continuous] must be a table")
    unknown = sorted(set(raw) - POPPER_CONTINUOUS_KEYS)
    metric_raw = raw.get("metric", "")
    if metric_raw is None:
        metric = ""
    elif not isinstance(metric_raw, str):
        raise SidecarError(
            f"{path}: [popper.continuous].metric must be a string, got {type(metric_raw).__name__}"
        )
    else:
        metric = metric_raw.strip()

    method_raw = raw.get("method", "gaussian")
    if method_raw is None:
        method = "gaussian"
    elif not isinstance(method_raw, str):
        raise SidecarError(
            f"{path}: [popper.continuous].method must be a string, got {type(method_raw).__name__}"
        )
    else:
        method = method_raw.strip().lower()

    return ContinuousPopperSpec(
        metric=metric,
        null_mean=_opt_popper_float(raw, "null_mean", path),
        alt_mean=_opt_popper_float(raw, "alt_mean", path),
        std=_opt_popper_float(raw, "std", path),
        null_std=_opt_popper_float(raw, "null_std", path),
        alt_std=_opt_popper_float(raw, "alt_std", path),
        method=method,
        unknown_keys=unknown,
    )


def _breakdown_number(path: Path, where: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SidecarError(f"{path}: {where} must be a number, got {value!r}")
    return float(value)


def _parse_breakdown(raw, path: Path) -> BreakdownBlock:
    """Parse the top-level `[breakdown]` table. Shape errors (not a table, a non-table aggregate,
    a non-numeric bound/margin) raise; meaning errors are `validate_sidecar`'s."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [breakdown] must be a table")
    for key in raw:
        if key not in BREAKDOWN_KEYS:
            logger.warning(f"Unknown key in [breakdown]: {key!r}")
    aggs_raw = raw.get("aggregates", {})
    if not isinstance(aggs_raw, dict):
        raise SidecarError(f"{path}: [breakdown.aggregates] must be a table")
    aggregates: dict[str, BreakdownAggregate] = {}
    stray: list[str] = []
    for col, entry in aggs_raw.items():
        if not isinstance(entry, dict):
            raise SidecarError(f"{path}: [breakdown.aggregates.{col}] must be a table")
        stray += [f"{col}.{key}" for key in entry if key not in BREAKDOWN_AGGREGATE_KEYS]
        where = f"[breakdown.aggregates.{col}]"
        bound = entry.get("bound")
        margin = entry.get("margin")
        aggregates[col] = BreakdownAggregate(
            direction=str(entry.get("direction", "")),
            bound=None if bound is None else _breakdown_number(path, f"{where} bound", bound),
            margin=None if margin is None else _breakdown_number(path, f"{where} margin", margin),
        )
    artifact = raw.get("artifact")
    waive = raw.get("waive")
    return BreakdownBlock(
        unit=str(raw.get("unit", "")),
        artifact=None if artifact is None else str(artifact),
        waive=None if waive is None else str(waive).strip(),
        aggregates=aggregates,
        stray_aggregate_keys=tuple(stray),
    )


def _parse_result_schema_meta(raw, path: Path) -> dict[str, dict]:
    """Parse the top-level `[result_schema_meta.<col>]` tables (kept raw; `validate_sidecar`
    checks the keys and values)."""
    if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
        raise SidecarError(f"{path}: [result_schema_meta] must hold one table per column")
    return {str(k): dict(v) for k, v in raw.items()}


def _parse_outputs_glob_list(raw_list: object, key: str, path: Path) -> tuple[str, ...]:
    """Validate `[outputs].include` / `[outputs].exclude` as a list of non-empty relative glob strings."""
    if not isinstance(raw_list, list):
        raise SidecarError(f"{path}: [outputs].{key} must be a list of glob patterns")
    parsed: list[str] = []
    for pat in raw_list:
        if not isinstance(pat, str) or not pat.strip():
            raise SidecarError(
                f"{path}: [outputs].{key} entries must be non-empty strings, got {pat!r}"
            )
        if "\x00" in pat:
            raise SidecarError(f"{path}: [outputs].{key} entry {pat!r} must not contain NUL bytes")
        if "\\" in pat:
            raise SidecarError(
                f"{path}: [outputs].{key} entry {pat!r} must be a POSIX glob (no backslashes)"
            )
        if "//" in pat:
            raise SidecarError(
                f"{path}: [outputs].{key} entry {pat!r} must not contain empty path segments ('//')"
            )
        if pat.strip() == ".":
            raise SidecarError(f"{path}: [outputs].{key} entry {pat!r} must name a glob pattern")
        _check_sidecar_relative_path(path, f"[outputs].{key}", pat, noun="glob pattern")
        parsed.append(pat)
    return tuple(parsed)


def _parse_outputs(raw, path: Path) -> OutputsBlock:
    """Parse and validate the top-level `[outputs]` table. Strict: an unknown key, a non-list `roots`
    or `include`/`exclude`, an empty/non-string glob, or a root that is absolute, has `..`, or is not
    a string refuses (a typo must not silently declare nothing)."""
    from bathos.output_tiers.reference import check_root_syntax

    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [outputs] must be a table")
    unknown = sorted(set(raw) - OUTPUTS_KEYS)
    if unknown:
        raise SidecarError(
            f"{path}: unknown key(s) in [outputs]: {', '.join(repr(k) for k in unknown)} "
            f"(allowed: {', '.join(sorted(OUTPUTS_KEYS))})"
        )
    roots = raw.get("roots", [])
    if not isinstance(roots, list):
        raise SidecarError(f"{path}: [outputs].roots must be a list of paths")
    for value in roots:
        problem = check_root_syntax(value)
        if problem:
            raise SidecarError(f"{path}: [outputs].roots entry {value!r} {problem}")
    include = _parse_outputs_glob_list(raw["include"], "include", path) if "include" in raw else ()
    exclude = _parse_outputs_glob_list(raw["exclude"], "exclude", path) if "exclude" in raw else ()
    return OutputsBlock(roots=tuple(roots), include=include, exclude=exclude)


def _check_sidecar_relative_path(
    path: Path, field_name: str, value: str, noun: str = "path"
) -> None:
    """Reject an absolute path or one with '..' in a project-root-relative glob or path."""
    parts = Path(value).parts
    if Path(value).is_absolute() or ".." in parts:
        raise SidecarError(
            f"{path}: {field_name} must be a {noun} relative to the project root and stay "
            f"inside it (no absolute path, no '..'), got {value!r}"
        )


def _check_dotted_key(path: Path, field_name: str, value: str) -> None:
    """Reject a dotted key path with an empty segment (e.g. 'a..b', '.a', 'a.')."""
    if any(seg == "" for seg in value.split(".")):
        raise SidecarError(
            f"{path}: {field_name} must be a dotted key path with no empty segments, got {value!r}"
        )


def _parse_requires(raw, path: Path) -> RequiresBlock:
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [requires] must be a table")

    def opt_str(key: str) -> str | None:
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            raise SidecarError(
                f"{path}: [requires].{key} must be a string, got {type(value).__name__}"
            )
        return value

    def opt_nonblank(key: str) -> str | None:
        value = opt_str(key)
        if value is not None and not value.strip():
            raise SidecarError(f"{path}: [requires].{key} must be a non-empty string")
        return value

    workload = opt_str("workload")
    artifact = opt_nonblank("artifact")
    json_key = opt_nonblank("json_key")
    must_equal = opt_nonblank("must_equal")
    applies_if = opt_str("applies_if")

    hint = opt_nonblank("hint")

    if artifact is not None:
        _check_sidecar_relative_path(path, "[requires].artifact", artifact, noun="glob")
    if json_key is not None:
        _check_dotted_key(path, "[requires].json_key", json_key)

    if "reject_suffixes" in raw:
        suffixes = raw["reject_suffixes"]
        if not (isinstance(suffixes, list) and all(isinstance(s, str) for s in suffixes)):
            raise SidecarError(f"{path}: [requires].reject_suffixes must be a list of strings")
        if any(s == "" for s in suffixes):
            raise SidecarError(
                f"{path}: [requires].reject_suffixes must not contain an empty string "
                "(an empty list means no suffix rejection)"
            )
        reject_suffixes = list(suffixes)
    else:
        reject_suffixes = ["-dirty", "-unverified"]

    if json_key is not None and artifact is None:
        raise SidecarError(f"{path}: [requires].json_key is set but [requires].artifact is not")
    if must_equal is not None and artifact is None:
        raise SidecarError(f"{path}: [requires].must_equal is set but [requires].artifact is not")
    if must_equal is not None and json_key is None:
        raise SidecarError(f"{path}: [requires].must_equal is set but [requires].json_key is not")

    if applies_if is not None:
        logger.warning("[requires] applies_if is not evaluated yet; the requirement always applies")

    waiver = None
    if "waiver" in raw:
        waiver_raw = raw["waiver"]
        if not isinstance(waiver_raw, dict):
            raise SidecarError(f"{path}: [requires.waiver] must be a table")
        reason = waiver_raw.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise SidecarError(f"{path}: [requires.waiver].reason must be a non-empty string")
        for key in waiver_raw:
            if key != "reason":
                logger.warning(f"Unknown key in [requires.waiver]: {key!r}")
        waiver = RequiresWaiver(reason=reason)

    for key in raw:
        if key not in {
            "workload",
            "artifact",
            "json_key",
            "must_equal",
            "reject_suffixes",
            "applies_if",
            "waiver",
            "hint",
        }:
            logger.warning(f"Unknown key in [requires]: {key!r}")

    return RequiresBlock(
        workload=workload,
        artifact=artifact,
        json_key=json_key,
        must_equal=must_equal,
        reject_suffixes=reject_suffixes,
        applies_if=applies_if,
        waiver=waiver,
        hint=hint,
    )


def _budget_float(path: Path, key: str, value) -> float:
    """Convert a validated TOML number to float; an int too large for float is a SidecarError."""
    try:
        return float(value)
    except OverflowError as exc:
        raise SidecarError(f"{path}: [budget].{key} is too large to be a finite number") from exc


def _parse_budget(raw, path: Path) -> BudgetBlock:
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [budget] must be a table")

    def opt_positive_float(key: str) -> float | None:
        value = raw.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SidecarError(
                f"{path}: [budget].{key} must be a number, got {type(value).__name__}"
            )
        number = _budget_float(path, key, value)
        if not math.isfinite(number) or number <= 0:
            raise SidecarError(f"{path}: [budget].{key} must be finite and > 0, got {value!r}")
        return number

    est_wall_s = opt_positive_float("est_wall_s")
    per_unit_s = opt_positive_float("per_unit_s")

    n_units = raw.get("n_units")
    if n_units is not None:
        if isinstance(n_units, bool) or not isinstance(n_units, int):
            raise SidecarError(
                f"{path}: [budget].n_units must be an integer, got {type(n_units).__name__}"
            )
        if n_units <= 0:
            raise SidecarError(f"{path}: [budget].n_units must be > 0, got {n_units}")

    probe_record = raw.get("probe_record")
    if probe_record is not None and not isinstance(probe_record, str):
        raise SidecarError(
            f"{path}: [budget].probe_record must be a string, got {type(probe_record).__name__}"
        )
    if probe_record is not None:
        _check_sidecar_relative_path(path, "[budget].probe_record", probe_record)

    record_per_unit_key = raw.get("record_per_unit_key")
    if record_per_unit_key is not None:
        if not isinstance(record_per_unit_key, str) or not record_per_unit_key.strip():
            raise SidecarError(
                f"{path}: [budget].record_per_unit_key must be a non-empty string, "
                f"got {record_per_unit_key!r}"
            )
        _check_dotted_key(path, "[budget].record_per_unit_key", record_per_unit_key)
        if probe_record is None:
            raise SidecarError(
                f"{path}: [budget].record_per_unit_key is set but [budget].probe_record is not"
            )

    # Relative slack for the later budget check: the estimate may undershoot per_unit_s * n_units
    # by at most this fraction. Must be in (0, 1): at >= 1 the consistency floor is non-positive
    # and the check is vacuous. Bools, NaN and inf are rejected.
    tolerance_raw = raw.get("tolerance", 0.5)
    if isinstance(tolerance_raw, bool) or not isinstance(tolerance_raw, (int, float)):
        raise SidecarError(
            f"{path}: [budget].tolerance must be a number, got {type(tolerance_raw).__name__}"
        )
    tolerance = _budget_float(path, "tolerance", tolerance_raw)
    if not math.isfinite(tolerance) or not (0 < tolerance < 1):
        raise SidecarError(
            f"{path}: [budget].tolerance must be finite and in (0, 1), got {tolerance_raw!r}"
        )

    # The estimate must not contradict its own parts (beyond the stated tolerance).
    if est_wall_s is not None and per_unit_s is not None and n_units is not None:
        overflow_msg = (
            f"{path}: [budget].per_unit_s and [budget].n_units are too large to check "
            "est_wall_s against their product"
        )
        try:
            floor = per_unit_s * n_units * (1 - tolerance)
        except OverflowError as exc:
            raise SidecarError(overflow_msg) from exc
        if not math.isfinite(floor):
            raise SidecarError(overflow_msg)
        if est_wall_s < floor:
            raise SidecarError(
                f"{path}: [budget].est_wall_s={est_wall_s} contradicts per_unit_s * n_units = "
                f"{per_unit_s * n_units} at tolerance {tolerance}; est_wall_s must be >= {floor}"
            )

    for key in raw:
        if key not in {
            "est_wall_s",
            "per_unit_s",
            "n_units",
            "probe_record",
            "record_per_unit_key",
            "tolerance",
        }:
            logger.warning(f"Unknown key in [budget]: {key!r}")

    return BudgetBlock(
        est_wall_s=est_wall_s,
        per_unit_s=per_unit_s,
        n_units=n_units,
        probe_record=probe_record,
        record_per_unit_key=record_per_unit_key,
        tolerance=tolerance,
    )


def _reject_unknown_keys(raw: dict, allowed: frozenset[str], path: Path, section: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise SidecarError(
            f"{path}: unknown key(s) in {section}: {', '.join(repr(k) for k in unknown)} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )


def _strict_int(
    path: Path,
    where: str,
    value,
    *,
    min_value: int = 1,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SidecarError(f"{path}: {where} must be an integer, got {type(value).__name__}")
    if value < min_value:
        raise SidecarError(f"{path}: {where} must be >= {min_value}, got {value}")
    return value


def _strict_float(
    path: Path,
    where: str,
    value,
    *,
    gt: float | None = None,
    ge: float | None = None,
    lt: float | None = None,
    le: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SidecarError(f"{path}: {where} must be a number, got {type(value).__name__}")
    try:
        num = float(value)
    except OverflowError as exc:
        raise SidecarError(f"{path}: {where} is too large to be finite: {value!r}") from exc
    if not math.isfinite(num):
        raise SidecarError(f"{path}: {where} must be finite, got {value!r}")
    if gt is not None and not (num > gt):
        raise SidecarError(f"{path}: {where} must be > {gt}, got {num}")
    if ge is not None and not (num >= ge):
        raise SidecarError(f"{path}: {where} must be >= {ge}, got {num}")
    if lt is not None and not (num < lt):
        raise SidecarError(f"{path}: {where} must be < {lt}, got {num}")
    if le is not None and not (num <= le):
        raise SidecarError(f"{path}: {where} must be <= {le}, got {num}")
    return num


def _strict_number_preserve(path: Path, where: str, value) -> int | float:
    _strict_float(path, where, value, gt=0.0)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return float(value)


def _strict_str_tuple(
    path: Path,
    where: str,
    value,
    *,
    default: tuple[str, ...] | None = (),
) -> tuple[str, ...] | None:
    if value is None:
        return default
    if not isinstance(value, list):
        raise SidecarError(f"{path}: {where} must be a list of strings")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise SidecarError(f"{path}: {where} entries must be non-empty strings, got {entry!r}")
        items.append(entry)
    return tuple(items)


def _parse_stoichiometry_subpools(raw, path: Path) -> dict[str, SubpoolSpec]:
    if not isinstance(raw, dict) or not raw:
        raise SidecarError(f"{path}: [stoichiometry.subpools] must be a non-empty table")
    subpools: dict[str, SubpoolSpec] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise SidecarError(f"{path}: [stoichiometry.subpools] key must be non-empty")
        section = f"[stoichiometry.subpools.{name}]"
        if not isinstance(entry, dict):
            raise SidecarError(f"{path}: {section} must be a table")
        _reject_unknown_keys(entry, SUBPOOL_KEYS, path, section)
        if "weight" not in entry:
            raise SidecarError(f"{path}: {section}.weight is required")
        weight = _strict_float(path, f"{section}.weight", entry["weight"], gt=0.0)
        min_group = (
            _strict_int(path, f"{section}.min_group_size", entry["min_group_size"], min_value=1)
            if entry.get("min_group_size") is not None
            else None
        )
        subpools[name] = SubpoolSpec(weight=weight, min_group_size=min_group)
    return subpools


def _parse_stoichiometry_stage(raw, index: int, path: Path) -> StoichiometryStage:
    where = f"[[stoichiometry.stages]][{index}]"
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: {where} must be a table")
    _reject_unknown_keys(raw, STOICHIOMETRY_STAGE_KEYS, path, where)

    name = raw.get("name")
    if not isinstance(name, str) or not _STAGE_NAME_RE.match(name):
        raise SidecarError(f"{path}: {where}.name must match ^[a-z][a-z0-9_]*$, got {name!r}")

    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in STAGE_KINDS:
        raise SidecarError(
            f"{path}: {where}.kind must be one of {sorted(STAGE_KINDS)}, got {kind!r}"
        )

    depends_on = _strict_str_tuple(path, f"{where}.depends_on", raw.get("depends_on"), default=())
    assert depends_on is not None

    molecules = (
        _strict_float(path, f"{where}.molecules", raw["molecules"], gt=0.0)
        if raw.get("molecules") is not None
        else None
    )
    if kind == "input_molecules" and molecules is None:
        raise SidecarError(f"{path}: {where} ({kind}) requires 'molecules'")

    species = _strict_str_tuple(path, f"{where}.species", raw.get("species"), default=())
    assert species is not None

    enzyme = raw.get("enzyme", "")
    if not isinstance(enzyme, str):
        raise SidecarError(f"{path}: {where}.enzyme must be a string, got {type(enzyme).__name__}")

    removes_species = _strict_str_tuple(
        path, f"{where}.removes_species", raw.get("removes_species"), default=()
    )
    assert removes_species is not None

    retention_fraction = (
        _strict_float(
            path, f"{where}.retention_fraction", raw["retention_fraction"], gt=0.0, le=1.0
        )
        if raw.get("retention_fraction") is not None
        else 1.0
    )

    forbidden_species = (
        _strict_str_tuple(
            path, f"{where}.forbidden_species", raw.get("forbidden_species"), default=None
        )
        if "forbidden_species" in raw
        else None
    )

    colony_cfu = (
        _strict_float(path, f"{where}.colony_cfu", raw["colony_cfu"], gt=0.0)
        if raw.get("colony_cfu") is not None
        else None
    )
    efficiency = (
        _strict_float(path, f"{where}.efficiency", raw["efficiency"], gt=0.0, le=1.0)
        if raw.get("efficiency") is not None
        else None
    )
    if kind == "colony_cfu" and (colony_cfu is not None) == (efficiency is not None):
        raise SidecarError(
            f"{path}: {where} (colony_cfu) requires exactly one of 'colony_cfu' or 'efficiency'"
        )

    barcode_diversity = (
        _strict_int(path, f"{where}.barcode_diversity", raw["barcode_diversity"], min_value=1)
        if raw.get("barcode_diversity") is not None
        else None
    )
    if kind == "barcode_collision" and barcode_diversity is None:
        raise SidecarError(f"{path}: {where} (barcode_collision) requires 'barcode_diversity'")

    sampling_fraction = (
        _strict_float(path, f"{where}.sampling_fraction", raw["sampling_fraction"], gt=0.0, le=1.0)
        if raw.get("sampling_fraction") is not None
        else None
    )
    inoculum_cells = (
        _strict_float(path, f"{where}.inoculum_cells", raw["inoculum_cells"], gt=0.0)
        if raw.get("inoculum_cells") is not None
        else None
    )
    if kind == "founder_inoculum" and (sampling_fraction is not None) == (
        inoculum_cells is not None
    ):
        raise SidecarError(
            f"{path}: {where} (founder_inoculum) requires exactly one of "
            "'sampling_fraction' or 'inoculum_cells'"
        )

    copies_per_cell = (
        _strict_float(path, f"{where}.copies_per_cell", raw["copies_per_cell"], gt=0.0)
        if raw.get("copies_per_cell") is not None
        else 1.0
    )
    lysis_recovery_yield = (
        _strict_float(
            path, f"{where}.lysis_recovery_yield", raw["lysis_recovery_yield"], gt=0.0, le=1.0
        )
        if raw.get("lysis_recovery_yield") is not None
        else 1.0
    )
    pcr_aliquot_fraction = (
        _strict_float(
            path, f"{where}.pcr_aliquot_fraction", raw["pcr_aliquot_fraction"], gt=0.0, le=1.0
        )
        if raw.get("pcr_aliquot_fraction") is not None
        else 1.0
    )

    raw_reads = (
        _strict_int(path, f"{where}.raw_reads", raw["raw_reads"], min_value=1)
        if raw.get("raw_reads") is not None
        else None
    )
    if kind == "phix_adjusted_net_reads" and raw_reads is None:
        raise SidecarError(f"{path}: {where} (phix_adjusted_net_reads) requires 'raw_reads'")

    phix_fraction = (
        _strict_float(path, f"{where}.phix_fraction", raw["phix_fraction"], ge=0.0, lt=1.0)
        if raw.get("phix_fraction") is not None
        else 0.0
    )
    qc_pass_fraction = (
        _strict_float(path, f"{where}.qc_pass_fraction", raw["qc_pass_fraction"], gt=0.0, le=1.0)
        if raw.get("qc_pass_fraction") is not None
        else 1.0
    )

    return StoichiometryStage(
        name=name,
        kind=kind,
        depends_on=depends_on,
        molecules=molecules,
        species=species,
        enzyme=enzyme,
        removes_species=removes_species,
        retention_fraction=retention_fraction,
        forbidden_species=forbidden_species,
        colony_cfu=colony_cfu,
        efficiency=efficiency,
        barcode_diversity=barcode_diversity,
        sampling_fraction=sampling_fraction,
        inoculum_cells=inoculum_cells,
        copies_per_cell=copies_per_cell,
        lysis_recovery_yield=lysis_recovery_yield,
        pcr_aliquot_fraction=pcr_aliquot_fraction,
        raw_reads=raw_reads,
        phix_fraction=phix_fraction,
        qc_pass_fraction=qc_pass_fraction,
    )


def _parse_stoichiometry(raw, path: Path) -> StoichiometryBlock:
    if not isinstance(raw, dict) or not raw:
        raise SidecarError(f"{path}: [stoichiometry] must be a non-empty table")
    _reject_unknown_keys(raw, STOICHIOMETRY_KEYS, path, "[stoichiometry]")

    schema_version = (
        _strict_int(path, "[stoichiometry].schema_version", raw["schema_version"], min_value=1)
        if raw.get("schema_version") is not None
        else 1
    )
    if schema_version != 1:
        raise SidecarError(
            f"{path}: [stoichiometry].schema_version must be 1, got {schema_version}"
        )

    barcoding_mode = raw.get("barcoding_mode", "pre_barcoded_vector")
    if not isinstance(barcoding_mode, str) or barcoding_mode not in BARCODING_MODES:
        raise SidecarError(
            f"{path}: [stoichiometry].barcoding_mode must be one of {sorted(BARCODING_MODES)}, "
            f"got {barcoding_mode!r}"
        )

    max_collision_prob = (
        _strict_float(
            path, "[stoichiometry].max_collision_prob", raw["max_collision_prob"], gt=0.0, lt=1.0
        )
        if raw.get("max_collision_prob") is not None
        else 0.05
    )
    warn_collision_prob = (
        _strict_float(
            path,
            "[stoichiometry].warn_collision_prob",
            raw["warn_collision_prob"],
            gt=0.0,
            lt=1.0,
        )
        if raw.get("warn_collision_prob") is not None
        else None
    )
    min_consensus_reads = (
        _strict_float(
            path, "[stoichiometry].min_consensus_reads", raw["min_consensus_reads"], gt=0.0
        )
        if raw.get("min_consensus_reads") is not None
        else 3.0
    )
    min_template_ratio = (
        _strict_float(path, "[stoichiometry].min_template_ratio", raw["min_template_ratio"], gt=0.0)
        if raw.get("min_template_ratio") is not None
        else 10.0
    )
    target_reads = (
        _strict_int(path, "[stoichiometry].target_reads", raw["target_reads"], min_value=1)
        if raw.get("target_reads") is not None
        else None
    )
    min_group_size = (
        _strict_int(path, "[stoichiometry].min_group_size", raw["min_group_size"], min_value=1)
        if raw.get("min_group_size") is not None
        else None
    )

    stages_raw = raw.get("stages")
    if not isinstance(stages_raw, list) or not stages_raw:
        raise SidecarError(f"{path}: [stoichiometry].stages must be a non-empty array of tables")

    parsed_stages: list[StoichiometryStage] = []
    seen_names: set[str] = set()
    for index, stage_raw in enumerate(stages_raw):
        stage = _parse_stoichiometry_stage(stage_raw, index, path)
        if stage.name in seen_names:
            raise SidecarError(
                f"{path}: duplicate stage name in [[stoichiometry.stages]]: {stage.name!r}"
            )
        seen_names.add(stage.name)
        parsed_stages.append(stage)

    subpools = _parse_stoichiometry_subpools(raw["subpools"], path) if "subpools" in raw else {}

    return StoichiometryBlock(
        stages=tuple(parsed_stages),
        schema_version=schema_version,
        barcoding_mode=barcoding_mode,
        max_collision_prob=max_collision_prob,
        warn_collision_prob=warn_collision_prob,
        min_consensus_reads=min_consensus_reads,
        min_template_ratio=min_template_ratio,
        target_reads=target_reads,
        min_group_size=min_group_size,
        subpools=subpools,
    )


def _parse_reagents(raw, path: Path) -> dict[str, ReagentSpec]:
    if not isinstance(raw, dict) or not raw:
        raise SidecarError(f"{path}: [reagents] must be a non-empty table")
    reagents: dict[str, ReagentSpec] = {}
    for reagent_name, entry in raw.items():
        if not isinstance(reagent_name, str) or not reagent_name.strip():
            raise SidecarError(f"{path}: [reagents] key must be a non-empty string")
        section = f"[reagents.{reagent_name}]"
        if not isinstance(entry, dict):
            raise SidecarError(f"{path}: {section} must be a table")
        _reject_unknown_keys(entry, REAGENT_KEYS, path, section)

        if "pack_rxns" not in entry:
            raise SidecarError(f"{path}: {section}.pack_rxns is required")
        if "experiment_rxns" not in entry:
            raise SidecarError(f"{path}: {section}.experiment_rxns is required")

        pack_rxns = _strict_int(path, f"{section}.pack_rxns", entry["pack_rxns"], min_value=1)
        experiment_rxns = _strict_number_preserve(
            path, f"{section}.experiment_rxns", entry["experiment_rxns"]
        )
        pack_cost_usd = (
            _strict_float(path, f"{section}.pack_cost_usd", entry["pack_cost_usd"], ge=0.0)
            if entry.get("pack_cost_usd") is not None
            else None
        )
        max_waste_fraction = (
            _strict_float(
                path,
                f"{section}.max_waste_fraction",
                entry["max_waste_fraction"],
                ge=0.0,
                lt=1.0,
            )
            if entry.get("max_waste_fraction") is not None
            else None
        )
        max_unused_rxns = (
            _strict_float(path, f"{section}.max_unused_rxns", entry["max_unused_rxns"], ge=0.0)
            if entry.get("max_unused_rxns") is not None
            else None
        )
        max_total_cost_usd = (
            _strict_float(
                path, f"{section}.max_total_cost_usd", entry["max_total_cost_usd"], ge=0.0
            )
            if entry.get("max_total_cost_usd") is not None
            else None
        )
        max_cost_per_rxn_usd = (
            _strict_float(
                path, f"{section}.max_cost_per_rxn_usd", entry["max_cost_per_rxn_usd"], ge=0.0
            )
            if entry.get("max_cost_per_rxn_usd") is not None
            else None
        )
        reagents[reagent_name] = ReagentSpec(
            pack_rxns=pack_rxns,
            experiment_rxns=experiment_rxns,
            pack_cost_usd=pack_cost_usd,
            max_waste_fraction=max_waste_fraction,
            max_unused_rxns=max_unused_rxns,
            max_total_cost_usd=max_total_cost_usd,
            max_cost_per_rxn_usd=max_cost_per_rxn_usd,
        )
    return reagents


def normalize_premise_text(text: str) -> str:
    """Canonical normalization for comparing premise exclusion/scope_restriction across runs."""
    return " ".join(text.strip().split()).lower()


def parse_premise_source(source: str) -> tuple[str, str, str] | None:
    """Parse a premise `source` ref (`run:<id>[:<pid>]`, `sidecar:<path>:<pid>`, `doc:<ref>`, `avenue:<id>`).

    Returns ``(kind, target, sub_id)`` or ``None`` if invalid.
    """
    s = source.strip()
    if not s:
        return None
    if s.startswith("run:"):
        rest = s[4:].strip()
        if not rest:
            return None
        if ":" in rest:
            rid, pid = rest.split(":", 1)
            rid, pid = rid.strip(), pid.strip()
            if not rid or not pid:
                return None
            return ("run", rid, pid)
        return ("run", rest, "")
    if s.startswith("sidecar:"):
        rest = s[8:].strip()
        sc_path, sep, pid = rest.rpartition(":")
        if not sep or not sc_path.strip() or not pid.strip():
            return None
        return ("sidecar", sc_path.strip(), pid.strip())
    if s.startswith("doc:"):
        ref = s[4:].strip()
        if not ref:
            return None
        return ("doc", ref, "")
    if s.startswith("avenue:"):
        aid = s[7:].strip()
        if not aid:
            return None
        return ("avenue", aid, "")
    return None


def premise_backs_excluded_level(premise: PremiseSpec, key: str, _reason: str = "") -> bool:
    """Return True if *premise* explicitly backs an `[excluded_levels]` entry `(key, reason)`."""
    norm_key = normalize_premise_text(key)
    if not norm_key:
        return False
    norm_pid = normalize_premise_text(premise.id)
    if norm_pid == norm_key or norm_pid in {
        f"excluded_{norm_key}",
        norm_key.replace(".", "_"),
        norm_key.replace(".", ":"),
        f"excluded_{norm_key.replace('.', '_')}",
    }:
        return True
    haystack = normalize_premise_text(
        f"{premise.exclusion} {premise.scope_restriction} {premise.reason}"
    )
    if norm_key in haystack:
        return True
    if "." in norm_key:
        parts = [p.strip() for p in norm_key.split(".") if p.strip()]
        if len(parts) >= 2 and all(
            re.search(rf"(?<![a-z0-9_]){re.escape(part)}(?![a-z0-9_])", haystack) for part in parts
        ):
            return True
    else:
        if re.search(rf"(?<![a-z0-9_]){re.escape(norm_key)}(?![a-z0-9_])", haystack):
            return True
    return False


def unbacked_excluded_levels(sidecar: Sidecar) -> list[tuple[str, str]]:
    """Return `[excluded_levels]` `(key, reason)` pairs lacking a backing `[[premises]]` entry."""
    if not sidecar.excluded_levels:
        return []
    unbacked: list[tuple[str, str]] = []
    for key, reason in sorted(sidecar.excluded_levels.items()):
        if not any(premise_backs_excluded_level(p, key, reason) for p in sidecar.premises):
            unbacked.append((key, reason))
    return unbacked


def _parse_premise_id_tuple(
    raw: object,
    where: str,
    path: Path | None,
    *,
    forbid_id: str | None = None,
) -> tuple[str, ...]:
    """Parse an optional list/tuple of distinct valid premise IDs."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise SidecarError(f"{path}: {where} must be a list of premise ID strings")
    seen: set[str] = set()
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not _PREMISE_ID_RE.fullmatch(item):
            raise SidecarError(
                f"{path}: {where}[{idx}] must be a valid premise ID string "
                f"(matching {_PREMISE_ID_RE.pattern}), got {item!r}"
            )
        if forbid_id is not None and item == forbid_id:
            raise SidecarError(f"{path}: {where} cannot reference itself ({forbid_id!r})")
        if item in seen:
            raise SidecarError(f"{path}: {where} contains duplicate premise ID {item!r}")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _parse_direction_str(raw: dict[str, Any], key: str, path: Path) -> str:
    if key not in raw:
        return ""
    val = raw[key]
    if not isinstance(val, str):
        raise SidecarError(f"{path}: [direction].{key} must be a string, got {type(val).__name__}")
    return val.strip()


def _parse_direction(raw: object, path: Path) -> DirectionBlock:
    """Parse and type-validate a `[direction]` table (#3353)."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [direction] must be a TOML table")
    _reject_unknown_keys(raw, DIRECTION_KEYS, path, "[direction]")

    avenue_id = _parse_direction_str(raw, "avenue_id", path)
    if avenue_id and not _DIRECTION_AVENUE_ID_RE.fullmatch(avenue_id):
        raise SidecarError(
            f"{path}: [direction].avenue_id {avenue_id!r} must match {_DIRECTION_AVENUE_ID_RE.pattern}"
        )

    if "arm_id" in raw:
        raw_arm = raw["arm_id"]
        if not isinstance(raw_arm, str):
            raise SidecarError(
                f"{path}: [direction].arm_id must be a string, got {type(raw_arm).__name__}"
            )
        if raw_arm != "" and (not raw_arm.strip() or any(ch.isspace() for ch in raw_arm)):
            raise SidecarError(
                f"{path}: [direction].arm_id {raw_arm!r} must be a non-whitespace slug when set"
            )
        arm_id = raw_arm
    else:
        arm_id = ""

    metric_role = _parse_direction_str(raw, "metric_role", path)
    if metric_role not in _DIRECTION_METRIC_ROLES:
        raise SidecarError(
            f"{path}: [direction].metric_role must be one of {sorted(_DIRECTION_METRIC_ROLES)}, "
            f"got {metric_role!r}"
        )

    raw_is_hr = raw.get("is_headroom_run", False)
    if not isinstance(raw_is_hr, bool):
        raise SidecarError(
            f"{path}: [direction].is_headroom_run must be a boolean, got {type(raw_is_hr).__name__}"
        )

    scope_n: int | str | None = None
    if "scope_n" in raw and raw["scope_n"] is not None:
        raw_n = raw["scope_n"]
        if isinstance(raw_n, bool):
            raise SidecarError(f"{path}: [direction].scope_n cannot be a boolean")
        if isinstance(raw_n, int):
            if raw_n < 0:
                raise SidecarError(f"{path}: [direction].scope_n must be >= 0, got {raw_n}")
            scope_n = raw_n
        elif isinstance(raw_n, str):
            stripped_n = raw_n.strip()
            if not stripped_n:
                raise SidecarError(f"{path}: [direction].scope_n string cannot be empty")
            scope_n = stripped_n
        else:
            raise SidecarError(
                f"{path}: [direction].scope_n must be a non-negative int or non-empty str, "
                f"got {type(raw_n).__name__}"
            )

    return DirectionBlock(
        avenue_id=avenue_id,
        arm_id=arm_id,
        target_metric=_parse_direction_str(raw, "target_metric", path),
        metric_role=metric_role,
        end_metric=_parse_direction_str(raw, "end_metric", path),
        headroom_run_id=_parse_direction_str(raw, "headroom_run_id", path),
        headroom_waiver=_parse_direction_str(raw, "headroom_waiver", path),
        headroom_waiver_owner=_parse_direction_str(raw, "headroom_waiver_owner", path),
        is_headroom_run=raw_is_hr,
        headroom_baseline_arm=_parse_direction_str(raw, "headroom_baseline_arm", path),
        headroom_oracle_arm=_parse_direction_str(raw, "headroom_oracle_arm", path),
        scope_n=scope_n,
        scope_model=_parse_direction_str(raw, "scope_model", path),
        scope_regime=_parse_direction_str(raw, "scope_regime", path),
        scope_change=_parse_direction_str(raw, "scope_change", path),
    )


def _infer_benchmark_objective_direction(target: str) -> str:
    """Infer `'max'` / `'min'` from a `[benchmark].target` leading `>` / `<`, else `''`."""
    stripped = (target or "").strip()
    if stripped.startswith(">"):
        return "max"
    if stripped.startswith("<"):
        return "min"
    return ""


def _parse_ratchet_str(
    raw: dict[str, Any], key: str, path: Path, section: str = "[ratchet]"
) -> str:
    if key not in raw:
        return ""
    val = raw[key]
    if not isinstance(val, str):
        raise SidecarError(f"{path}: {section}.{key} must be a string, got {type(val).__name__}")
    return val.strip()


def _parse_ratchet_float(
    raw: dict[str, Any], key: str, path: Path, section: str = "[ratchet]"
) -> float | None:
    if key not in raw or raw[key] is None:
        return None
    val = raw[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SidecarError(
            f"{path}: {section}.{key} must be a finite number (not bool), got {val!r}"
        )
    fval = float(val)
    if not math.isfinite(fval):
        raise SidecarError(f"{path}: {section}.{key} must be finite, got {val!r}")
    return fval


def _parse_ratchet(raw: object, path: Path, *, sidecar: Sidecar | None = None) -> RatchetBlock:
    """Parse and type-validate a `[ratchet]` table (#4023)."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [ratchet] must be a TOML table")
    _reject_unknown_keys(raw, RATCHET_KEYS, path, "[ratchet]")

    baseline_ref = _parse_ratchet_str(raw, "baseline_ref", path)
    objective = _parse_ratchet_str(raw, "objective", path)
    objective_direction = _parse_ratchet_str(raw, "objective_direction", path)
    if objective_direction not in RATCHET_OBJECTIVE_DIRECTIONS:
        raise SidecarError(
            f"{path}: [ratchet].objective_direction must be one of "
            f"{sorted(RATCHET_OBJECTIVE_DIRECTIONS)}, got {objective_direction!r}"
        )

    if sidecar is not None and sidecar.kind == SidecarKind.BENCHMARK:
        if not baseline_ref and sidecar.baseline_ref:
            baseline_ref = sidecar.baseline_ref.strip()
        if not objective and sidecar.metric:
            objective = sidecar.metric.strip()
        if not objective_direction:
            objective_direction = _infer_benchmark_objective_direction(sidecar.target)

    burn_warn = _parse_ratchet_float(raw, "max_margin_burn_warn", path)
    burn_gate = _parse_ratchet_float(raw, "max_margin_burn_gate", path)
    util_warn = _parse_ratchet_float(raw, "max_utilization_warn", path)
    util_gate = _parse_ratchet_float(raw, "max_utilization_gate", path)
    rem_warn = _parse_ratchet_float(raw, "max_remaining_burn_warn", path)
    rem_gate = _parse_ratchet_float(raw, "max_remaining_burn_gate", path)

    gates: dict[str, RatchetGateSpec] = {}
    if "gates" in raw:
        raw_gates = raw["gates"]
        if not isinstance(raw_gates, dict):
            raise SidecarError(f"{path}: [ratchet.gates] must be a TOML table")
        for g_key, g_raw in raw_gates.items():
            g_name = str(g_key).strip()
            if not g_name:
                raise SidecarError(f"{path}: [ratchet.gates] key must not be empty")
            sec = f"[ratchet.gates.{g_name}]"
            if not isinstance(g_raw, dict):
                raise SidecarError(f"{path}: {sec} must be a TOML table")
            _reject_unknown_keys(g_raw, RATCHET_GATE_KEYS, path, sec)
            metric = _parse_ratchet_str(g_raw, "metric", path, sec) or g_name
            op = _parse_ratchet_str(g_raw, "op", path, sec)
            if op not in RATCHET_GATE_OPS:
                raise SidecarError(
                    f"{path}: {sec}.op must be one of {sorted(RATCHET_GATE_OPS)}, got {op!r}"
                )
            gates[g_name] = RatchetGateSpec(
                metric=metric,
                op=op,
                limit=_parse_ratchet_float(g_raw, "limit", path, sec),
                lower=_parse_ratchet_float(g_raw, "lower", path, sec),
                upper=_parse_ratchet_float(g_raw, "upper", path, sec),
                safe_origin=_parse_ratchet_float(g_raw, "safe_origin", path, sec),
            )

    return RatchetBlock(
        baseline_ref=baseline_ref,
        objective=objective,
        objective_direction=objective_direction,
        max_margin_burn_warn=0.10 if burn_warn is None else burn_warn,
        max_margin_burn_gate=0.15 if burn_gate is None else burn_gate,
        max_utilization_warn=0.80 if util_warn is None else util_warn,
        max_utilization_gate=util_gate,
        max_remaining_burn_warn=rem_warn,
        max_remaining_burn_gate=rem_gate,
        justification=_parse_ratchet_str(raw, "justification", path),
        justification_owner=_parse_ratchet_str(raw, "justification_owner", path),
        gates=gates,
    )


def _parse_premises(raw: object, path: Path) -> tuple[PremiseSpec, ...]:
    """Parse `[[premises]]` or `[premises.<id>]` into a tuple of `PremiseSpec`."""
    entries: list[tuple[str | None, dict[str, Any], str]] = []
    if isinstance(raw, list):
        if not raw:
            raise SidecarError(f"{path}: [[premises]] cannot be empty")
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                raise SidecarError(f"{path}: premises[{idx}] must be a table")
            entries.append((None, item, f"premises[{idx}]"))
    elif isinstance(raw, dict):
        if not raw:
            raise SidecarError(f"{path}: [premises] cannot be empty")
        for key, val in raw.items():
            if not isinstance(val, dict):
                raise SidecarError(
                    f"{path}: [premises].{key} must be a subtable (found {type(val).__name__}); "
                    "use [[premises]] or [premises.<id>]"
                )
            entries.append((str(key), val, f"premises.{key}"))
    else:
        raise SidecarError(
            f"{path}: premises must be an array of tables ([[premises]]) or keyed subtables "
            f"([premises.<id>]), got {type(raw).__name__}"
        )

    parsed: list[PremiseSpec] = []
    seen_ids: set[str] = set()
    for keyed_id, entry, where in entries:
        _reject_unknown_keys(entry, PREMISE_KEYS, path, where)

        if keyed_id is not None:
            if "id" in entry:
                raw_inner_id = entry["id"]
                if not isinstance(raw_inner_id, str) or raw_inner_id != keyed_id:
                    raise SidecarError(
                        f"{path}: {where}.id={raw_inner_id!r} conflicts with subtable key {keyed_id!r}"
                    )
            pid = keyed_id
        else:
            raw_id = entry.get("id")
            if not isinstance(raw_id, str):
                raise SidecarError(f"{path}: {where} requires string field 'id'")
            pid = raw_id

        if not _PREMISE_ID_RE.fullmatch(pid):
            raise SidecarError(f"{path}: {where}.id {pid!r} must match {_PREMISE_ID_RE.pattern}")
        if pid in seen_ids:
            raise SidecarError(f"{path}: duplicate premise id {pid!r}")
        seen_ids.add(pid)

        exclusion = ""
        if "exclusion" in entry:
            raw_excl = entry["exclusion"]
            if not isinstance(raw_excl, str) or not raw_excl.strip():
                raise SidecarError(f"{path}: {where}.exclusion must be a non-whitespace string")
            exclusion = raw_excl.strip()

        scope_restriction = ""
        if "scope_restriction" in entry:
            raw_scope = entry["scope_restriction"]
            if not isinstance(raw_scope, str) or not raw_scope.strip():
                raise SidecarError(
                    f"{path}: {where}.scope_restriction must be a non-whitespace string"
                )
            scope_restriction = raw_scope.strip()

        if not exclusion and not scope_restriction:
            raise SidecarError(
                f"{path}: {where} ({pid!r}) must set at least one of 'exclusion' or 'scope_restriction'"
            )

        raw_reason = entry.get("reason")
        if not isinstance(raw_reason, str) or not raw_reason.strip():
            raise SidecarError(f"{path}: {where}.reason must be a non-empty string")
        reason = raw_reason.strip()

        raw_consequence = entry.get("consequence")
        if not isinstance(raw_consequence, str) or not raw_consequence.strip():
            raise SidecarError(f"{path}: {where}.consequence must be a non-empty string")
        consequence = raw_consequence.strip()

        raw_decided_by = entry.get("decided_by")
        if not isinstance(raw_decided_by, str) or raw_decided_by not in PremiseDecidedBy:
            raise SidecarError(
                f"{path}: {where}.decided_by must be one of {sorted(PremiseDecidedBy)}, "
                f"got {raw_decided_by!r}"
            )
        decided_by = raw_decided_by

        has_quote = "quote" in entry and entry["quote"] is not None
        has_date = "date" in entry and entry["date"] is not None
        quote = ""
        parsed_date = ""

        if decided_by == "owner_ruling":
            if not has_quote or not isinstance(entry["quote"], str) or not entry["quote"].strip():
                raise SidecarError(
                    f"{path}: {where}.quote must be a non-empty string when decided_by='owner_ruling'"
                )
            quote = entry["quote"].strip()
            if not has_date:
                raise SidecarError(
                    f"{path}: {where}.date is required (YYYY-MM-DD) when decided_by='owner_ruling'"
                )
            raw_date = entry["date"]
            if isinstance(raw_date, datetime):
                raise SidecarError(f"{path}: {where}.date must be YYYY-MM-DD date, not datetime")
            if isinstance(raw_date, date):
                parsed_date = raw_date.isoformat()
            elif isinstance(raw_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date.strip()):
                try:
                    date.fromisoformat(raw_date.strip())
                except ValueError as e:
                    raise SidecarError(
                        f"{path}: {where}.date {raw_date!r} is not a valid calendar date: {e}"
                    ) from e
                parsed_date = raw_date.strip()
            else:
                raise SidecarError(
                    f"{path}: {where}.date must be an ISO-8601 YYYY-MM-DD date string, got {raw_date!r}"
                )
        else:
            if has_quote:
                raise SidecarError(
                    f"{path}: {where}.quote is disallowed when decided_by={decided_by!r}"
                )
            if has_date:
                raise SidecarError(
                    f"{path}: {where}.date is disallowed when decided_by={decided_by!r}"
                )

        source = ""
        if "source" in entry and entry["source"] is not None:
            raw_source = entry["source"]
            if not isinstance(raw_source, str):
                raise SidecarError(f"{path}: {where}.source must be a string")
            if not raw_source.strip():
                if decided_by == "inherited" or raw_source != "":
                    raise SidecarError(f"{path}: {where}.source cannot be empty/whitespace")
            else:
                if parse_premise_source(raw_source) is None:
                    raise SidecarError(
                        f"{path}: {where}.source {raw_source!r} must match one of "
                        "run:<id>[:<pid>], sidecar:<path>:<pid>, doc:<ref>, or avenue:<id>"
                    )
                source = raw_source.strip()
        if decided_by == "inherited" and not source:
            raise SidecarError(f"{path}: {where}.source is required when decided_by='inherited'")

        sensitivity_check: str | None = None
        if "sensitivity_check" in entry and entry["sensitivity_check"] is not None:
            raw_sc = entry["sensitivity_check"]
            if not isinstance(raw_sc, str) or not raw_sc.strip():
                raise SidecarError(
                    f"{path}: {where}.sensitivity_check must be 'not run' or a non-empty run ID"
                )
            sensitivity_check = raw_sc.strip()

        assumes_premises = _parse_premise_id_tuple(
            entry.get("assumes_premises"),
            f"{where}.assumes_premises",
            path,
            forbid_id=pid,
        )

        parsed.append(
            PremiseSpec(
                id=pid,
                exclusion=exclusion,
                scope_restriction=scope_restriction,
                reason=reason,
                consequence=consequence,
                decided_by=decided_by,
                quote=quote,
                date=parsed_date,
                source=source,
                sensitivity_check=sensitivity_check,
                assumes_premises=assumes_premises,
            )
        )
    return tuple(parsed)


def _parse_outcomes_map(
    outcomes_data: Any,
    path: Path | None = None,
    *,
    prefix: str = "outcomes",
) -> dict[str, OutcomeSpec]:
    if outcomes_data is None:
        return {}
    if not isinstance(outcomes_data, dict):
        raise SidecarError(f"{path}: [{prefix}] must be a table")
    parsed: dict[str, OutcomeSpec] = {}
    for label, spec in outcomes_data.items():
        if not isinstance(spec, dict):
            raise SidecarError(f"{path}: [{prefix}.{label}] must be a table")
        raw_tc = spec.get("threshold_convention", "")
        if raw_tc is not None and not isinstance(raw_tc, str):
            raise SidecarError(
                f"{path}: [{prefix}.{label}].threshold_convention must be a string, "
                f"got {type(raw_tc).__name__}"
            )
        raw_tcv = spec.get("threshold_convention_version", "")
        if raw_tcv is not None and not isinstance(raw_tcv, str):
            raise SidecarError(
                f"{path}: [{prefix}.{label}].threshold_convention_version must be a string, "
                f"got {type(raw_tcv).__name__}"
            )
        parsed[label] = OutcomeSpec(
            condition=spec.get("condition", ""),
            decision=spec.get("decision", ""),
            reasoning=spec.get("reasoning", ""),
            is_residual=bool(spec.get("is_residual", False)),
            adversarial_check=spec.get("adversarial_check"),
            source=spec.get("source", ""),
            multiple_comparisons_correction=spec.get("multiple_comparisons_correction", ""),
            premises=_parse_premise_id_tuple(
                spec.get("premises"), f"{prefix}.{label}.premises", path
            ),
            threshold_convention=(raw_tc or "").strip(),
            threshold_convention_version=(raw_tcv or "").strip(),
        )
    return parsed


def _parse_outcomes(data: dict, path: Path | None = None) -> dict[str, OutcomeSpec]:
    return _parse_outcomes_map(data.get("outcomes", {}), path, prefix="outcomes")


def _opt_strict_str(raw: dict, key: str, path: Path, section: str) -> str:
    if key not in raw or raw[key] is None:
        return ""
    val = raw[key]
    if not isinstance(val, str):
        raise SidecarError(f"{path}: {section}.{key} must be a string, got {type(val).__name__}")
    return val.strip()


def _parse_strict_str_tuple(
    raw: object,
    where: str,
    path: Path,
    *,
    allow_single_str: bool = False,
) -> tuple[str, ...]:
    if raw is None:
        return ()
    if allow_single_str and isinstance(raw, str):
        s = raw.strip()
        return (s,) if s else ()
    if not isinstance(raw, list):
        raise SidecarError(f"{path}: {where} must be a list of strings, got {type(raw).__name__}")
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise SidecarError(f"{path}: {where}[{idx}] must be a non-empty string, got {item!r}")
        out.append(item.strip())
    return tuple(out)


def _parse_calibrate(raw: object, path: Path) -> CalibrateBlock:
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [calibrate] must be a table")
    for key in raw:
        if key not in CALIBRATE_KEYS:
            logger.warning(f"Unknown key in [calibrate]: {key!r}")
    quantity = _opt_strict_str(raw, "quantity", path, "[calibrate]")
    metric = _opt_strict_str(raw, "metric", path, "[calibrate]")
    polarity = _opt_strict_str(raw, "polarity", path, "[calibrate]")
    if polarity not in CALIBRATE_POLARITIES:
        raise SidecarError(
            f"{path}: [calibrate].polarity must be one of {sorted(CALIBRATE_POLARITIES - {''})}, "
            f"got {polarity!r}"
        )
    baseline_floor_field = _opt_strict_str(raw, "baseline_floor_field", path, "[calibrate]")
    positive_ceiling_field = _opt_strict_str(raw, "positive_ceiling_field", path, "[calibrate]")
    saturation_onset_field = _opt_strict_str(raw, "saturation_onset_field", path, "[calibrate]")
    snr_field = _opt_strict_str(raw, "snr_field", path, "[calibrate]")
    sweep_points_field = _opt_strict_str(raw, "sweep_points_field", path, "[calibrate]")
    dynamic_range_mode = _opt_strict_str(raw, "dynamic_range_mode", path, "[calibrate]")
    if dynamic_range_mode not in DYNAMIC_RANGE_MODES:
        raise SidecarError(
            f"{path}: [calibrate].dynamic_range_mode must be one of "
            f"{sorted(DYNAMIC_RANGE_MODES - {''})}, got {dynamic_range_mode!r}"
        )
    expires_after_days: float | None = None
    if "expires_after_days" in raw and raw["expires_after_days"] is not None:
        expires_after_days = _strict_float(
            path, "[calibrate].expires_after_days", raw["expires_after_days"], gt=0.0
        )
    probe_kind = _opt_strict_str(raw, "probe_kind", path, "[calibrate]")
    if probe_kind not in CALIBRATE_PROBE_KINDS:
        raise SidecarError(
            f"{path}: [calibrate].probe_kind must be one of "
            f"{sorted(CALIBRATE_PROBE_KINDS - {''})}, got {probe_kind!r}"
        )
    guarded_paths = _parse_strict_str_tuple(
        raw.get("guarded_paths"), "[calibrate].guarded_paths", path
    )
    for gp in guarded_paths:
        if "\x00" in gp or "\\" in gp:
            raise SidecarError(
                f"{path}: [calibrate].guarded_paths entry {gp!r} must be a POSIX relative path"
            )
        _check_sidecar_relative_path(path, "[calibrate].guarded_paths", gp)
    return CalibrateBlock(
        quantity=quantity,
        metric=metric,
        polarity=polarity,
        baseline_floor_field=baseline_floor_field,
        positive_ceiling_field=positive_ceiling_field,
        saturation_onset_field=saturation_onset_field,
        snr_field=snr_field,
        sweep_points_field=sweep_points_field,
        dynamic_range_mode=dynamic_range_mode,
        expires_after_days=expires_after_days,
        probe_kind=probe_kind,
        guarded_paths=guarded_paths,
    )


def _parse_calibration_gate(raw: object, path: Path) -> CalibrationGateSpec:
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [calibration_gate] must be a table")
    _reject_unknown_keys(raw, CALIBRATION_GATE_KEYS, path, "[calibration_gate]")
    status = ""
    if "status" in raw and raw["status"] is not None:
        status = _opt_strict_str(raw, "status", path, "[calibration_gate]")
        if status not in CALIBRATION_GATE_STATUSES:
            raise SidecarError(
                f"{path}: [calibration_gate].status must be one of "
                f"{sorted(CALIBRATION_GATE_STATUSES)}, got {status!r}"
            )
    probe_run = _opt_strict_str(raw, "probe_run", path, "[calibration_gate]")
    probe_runs = _parse_strict_str_tuple(
        raw.get("probe_runs"), "[calibration_gate].probe_runs", path
    )
    metrics = _parse_strict_str_tuple(raw.get("metrics"), "[calibration_gate].metrics", path)
    max_age_days = (
        _strict_float(path, "[calibration_gate].max_age_days", raw["max_age_days"], gt=0.0)
        if "max_age_days" in raw and raw["max_age_days"] is not None
        else None
    )
    min_snr = (
        _strict_float(path, "[calibration_gate].min_snr", raw["min_snr"], gt=0.0)
        if "min_snr" in raw and raw["min_snr"] is not None
        else None
    )
    min_dynamic_range_ratio = (
        _strict_float(
            path,
            "[calibration_gate].min_dynamic_range_ratio",
            raw["min_dynamic_range_ratio"],
            gt=1.0,
        )
        if "min_dynamic_range_ratio" in raw and raw["min_dynamic_range_ratio"] is not None
        else None
    )
    exempt_reason = _opt_strict_str(raw, "exempt_reason", path, "[calibration_gate]")
    coverage_run = _opt_strict_str(raw, "coverage_run", path, "[calibration_gate]")
    coverage_tolerance = (
        _strict_float(
            path,
            "[calibration_gate].coverage_tolerance",
            raw["coverage_tolerance"],
            gt=0.0,
            le=0.5,
        )
        if "coverage_tolerance" in raw and raw["coverage_tolerance"] is not None
        else 0.05
    )
    return CalibrationGateSpec(
        status=status,
        probe_run=probe_run,
        probe_runs=probe_runs,
        metrics=metrics,
        max_age_days=max_age_days,
        min_snr=min_snr,
        min_dynamic_range_ratio=min_dynamic_range_ratio,
        exempt_reason=exempt_reason,
        coverage_run=coverage_run,
        coverage_tolerance=coverage_tolerance,
    )


def _parse_estimand(raw: object, path: Path) -> EstimandSpec:
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [estimand] must be a table")
    _reject_unknown_keys(raw, ESTIMAND_KEYS, path, "[estimand]")
    quantity = _opt_strict_str(raw, "quantity", path, "[estimand]")
    form = ""
    if "form" in raw and raw["form"] is not None:
        form = _opt_strict_str(raw, "form", path, "[estimand]")
        if form not in ESTIMAND_FORMS:
            raise SidecarError(
                f"{path}: [estimand].form must be one of {sorted(ESTIMAND_FORMS)}, got {form!r}"
            )
    reported_with = _parse_strict_str_tuple(
        raw.get("reported_with"), "[estimand].reported_with", path, allow_single_str=True
    )
    metric = _opt_strict_str(raw, "metric", path, "[estimand]")
    unit_of_analysis = _opt_strict_str(raw, "unit_of_analysis", path, "[estimand]")
    coverage_run = _opt_strict_str(raw, "coverage_run", path, "[estimand]")
    coverage_tolerance = (
        _strict_float(
            path,
            "[estimand].coverage_tolerance",
            raw["coverage_tolerance"],
            gt=0.0,
            le=0.5,
        )
        if "coverage_tolerance" in raw and raw["coverage_tolerance"] is not None
        else 0.05
    )
    coverage_waiver = _opt_strict_str(raw, "coverage_waiver", path, "[estimand]")
    return EstimandSpec(
        quantity=quantity,
        form=form,
        reported_with=reported_with,
        metric=metric,
        unit_of_analysis=unit_of_analysis,
        coverage_run=coverage_run,
        coverage_tolerance=coverage_tolerance,
        coverage_waiver=coverage_waiver,
    )


def _parse_nulls(raw: object, path: Path) -> tuple[NullSpec, ...]:
    if not isinstance(raw, list):
        raise SidecarError(
            f"{path}: nulls must be an array of tables ([[nulls]]), got {type(raw).__name__}"
        )
    if not raw:
        raise SidecarError(f"{path}: [[nulls]] cannot be empty")
    parsed: list[NullSpec] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw):
        where = f"nulls[{idx}]"
        if not isinstance(entry, dict):
            raise SidecarError(f"{path}: {where} must be a table")
        _reject_unknown_keys(entry, NULL_KEYS, path, where)
        name = _opt_strict_str(entry, "name", path, where)
        if name:
            if not _NULL_NAME_RE.fullmatch(name):
                raise SidecarError(
                    f"{path}: {where}.name {name!r} must match {_NULL_NAME_RE.pattern}"
                )
            if name in seen_names:
                raise SidecarError(f"{path}: duplicate null name {name!r}")
            seen_names.add(name)
        role = ""
        if "role" in entry and entry["role"] is not None:
            role = _opt_strict_str(entry, "role", path, where)
            if role not in NULL_ROLES:
                raise SidecarError(
                    f"{path}: {where}.role must be one of {sorted(NULL_ROLES)}, got {role!r}"
                )
        tests_quantity = _opt_strict_str(entry, "tests_quantity", path, where)
        matches_estimand = False
        if "matches_estimand" in entry and entry["matches_estimand"] is not None:
            raw_me = entry["matches_estimand"]
            if not isinstance(raw_me, bool):
                raise SidecarError(
                    f"{path}: {where}.matches_estimand must be a boolean, got {type(raw_me).__name__}"
                )
            matches_estimand = raw_me
        propagation_argument = _opt_strict_str(entry, "propagation_argument", path, where)
        prior_on_h0 = (
            _strict_float(path, f"{where}.prior_on_h0", entry["prior_on_h0"], ge=0.0, le=1.0)
            if "prior_on_h0" in entry and entry["prior_on_h0"] is not None
            else None
        )
        decision_rows: list[DecisionRow] = []
        if "decision_table" in entry and entry["decision_table"] is not None:
            raw_dt = entry["decision_table"]
            if not isinstance(raw_dt, list):
                raise SidecarError(
                    f"{path}: {where}.decision_table must be a list of tables, "
                    f"got {type(raw_dt).__name__}"
                )
            for j, row in enumerate(raw_dt):
                row_where = f"{where}.decision_table[{j}]"
                if not isinstance(row, dict):
                    raise SidecarError(f"{path}: {row_where} must be a table")
                _reject_unknown_keys(row, DECISION_ROW_KEYS, path, row_where)
                decision_rows.append(
                    DecisionRow(
                        outcome=_opt_strict_str(row, "outcome", path, row_where),
                        action=_opt_strict_str(row, "action", path, row_where),
                    )
                )
        power_run = _opt_strict_str(entry, "power_run", path, where)
        power_basis = _opt_strict_str(entry, "power_basis", path, where)
        power_target = (
            _strict_float(path, f"{where}.power_target", entry["power_target"], gt=0.0, le=1.0)
            if "power_target" in entry and entry["power_target"] is not None
            else None
        )
        parsed.append(
            NullSpec(
                name=name,
                role=role,
                tests_quantity=tests_quantity,
                matches_estimand=matches_estimand,
                propagation_argument=propagation_argument,
                prior_on_h0=prior_on_h0,
                decision_table=tuple(decision_rows),
                power_run=power_run,
                power_basis=power_basis,
                power_target=power_target,
            )
        )
    return tuple(parsed)


def _parse_assumptions(raw: object, path: Path) -> tuple[AssumptionSpec, ...]:
    if not isinstance(raw, list):
        raise SidecarError(
            f"{path}: assumptions must be an array of tables ([[assumptions]]), "
            f"got {type(raw).__name__}"
        )
    if not raw:
        raise SidecarError(f"{path}: [[assumptions]] cannot be empty")
    parsed: list[AssumptionSpec] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw):
        where = f"assumptions[{idx}]"
        if not isinstance(entry, dict):
            raise SidecarError(f"{path}: {where} must be a table")
        _reject_unknown_keys(entry, ASSUMPTION_KEYS, path, where)
        aid = _opt_strict_str(entry, "id", path, where)
        if aid:
            if aid in seen_ids:
                raise SidecarError(f"{path}: duplicate assumption id {aid!r}")
            seen_ids.add(aid)
        claim = _opt_strict_str(entry, "claim", path, where)
        source = _opt_strict_str(entry, "source", path, where)
        status = ""
        if "status" in entry and entry["status"] is not None:
            status = _opt_strict_str(entry, "status", path, where)
            if status not in ASSUMPTION_STATUSES:
                raise SidecarError(
                    f"{path}: {where}.status must be one of {sorted(ASSUMPTION_STATUSES)}, "
                    f"got {status!r}"
                )
        probe = _opt_strict_str(entry, "probe", path, where)
        waiver = _opt_strict_str(entry, "waiver", path, where)
        applies_to = _opt_strict_str(entry, "applies_to", path, where)
        parsed.append(
            AssumptionSpec(
                id=aid,
                claim=claim,
                source=source,
                status=status,
                probe=probe,
                waiver=waiver,
                applies_to=applies_to,
            )
        )
    return tuple(parsed)


def _parse_assertion_table(
    raw: object, section_name: str, path: Path | None
) -> dict[str, InvariantSpec]:
    """Parse a table of named `{condition, reasoning}` assertions (`[invariants]` or `[sanity.assertions]`)."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [{section_name}] must be a table")
    parsed: dict[str, InvariantSpec] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            raise SidecarError(f"{path}: [{section_name}.{name}] must be a table")
        for key in spec:
            if key not in {"condition", "reasoning", "premises"}:
                logger.warning(f"Unknown key in [{section_name}.{name}]: {key!r}")
        cond = spec.get("condition", "")
        reason = spec.get("reasoning", "")
        parsed[str(name)] = InvariantSpec(
            condition="" if cond is None else str(cond),
            reasoning="" if reason is None else str(reason),
            premises=_parse_premise_id_tuple(
                spec.get("premises"), f"{section_name}.{name}.premises", path
            ),
        )
    return parsed


def _parse_invariants(raw: object, path: Path | None = None) -> dict[str, InvariantSpec]:
    """Parse the optional top-level `[invariants]` block (spec 260707 §3)."""
    return _parse_assertion_table(raw, "invariants", path)


def _parse_sanity(raw: object, path: Path | None = None) -> SanityBlock:
    """Parse the optional top-level `[sanity]` confirmatory pre-flight block (spec 260707 §7)."""
    if not isinstance(raw, dict):
        raise SidecarError(f"{path}: [sanity] must be a table")
    for key in raw:
        if key not in {"argv_suffix", "assertions"}:
            logger.warning(f"Unknown key in [sanity]: {key!r}")
    if "argv_suffix" in raw:
        suffix_raw = raw["argv_suffix"]
        if isinstance(suffix_raw, str):
            argv_suffix = [suffix_raw]
        elif isinstance(suffix_raw, list) and all(isinstance(x, str) for x in suffix_raw):
            argv_suffix = list(suffix_raw)
        else:
            raise SidecarError(f"{path}: [sanity].argv_suffix must be a list of strings")
    else:
        argv_suffix = ["--sanity-check"]
    assertions_raw = raw.get("assertions", {})
    assertions = _parse_assertion_table(assertions_raw, "sanity.assertions", path)
    return SanityBlock(argv_suffix=argv_suffix, assertions=assertions)


def _parse_factors_and_exclusions(
    data: dict, path: Path | None = None
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Parse optional `[factors]` / `[excluded_levels]` / `[experiment]` level declarations (#2200)."""
    declared: dict[str, list[str]] = {}
    excluded: dict[str, str] = {}

    def _merge_declared(src: object, where: str) -> None:
        if src is None:
            return
        if not isinstance(src, dict):
            raise SidecarError(f"{path}: {where} must be a table mapping factor -> levels")
        for factor, levels in src.items():
            if isinstance(levels, (list, tuple)):
                declared[str(factor)] = [str(v) for v in levels]
            elif isinstance(levels, str):
                declared[str(factor)] = [levels]
            else:
                raise SidecarError(f"{path}: {where}.{factor} must be a list of level names")

    def _merge_excluded(src: object, where: str) -> None:
        if src is None:
            return
        if not isinstance(src, dict):
            raise SidecarError(f"{path}: {where} must be a table mapping level -> reason")
        for key, val in src.items():
            if isinstance(val, dict):
                # Nested [excluded_levels.<factor>] { level = "reason" }
                for sub_level, reason in val.items():
                    if not isinstance(reason, str):
                        raise SidecarError(
                            f"{path}: {where}.{key}.{sub_level} reason must be a string"
                        )
                    excluded[f"{key}.{sub_level}"] = reason.strip()
            else:
                if not isinstance(val, str):
                    raise SidecarError(f"{path}: {where}.{key} reason must be a string")
                excluded[str(key)] = val.strip()

    exp = data.get("experiment")
    if isinstance(exp, dict):
        _merge_declared(exp.get("declared_levels"), "[experiment].declared_levels")
        _merge_excluded(exp.get("excluded_levels"), "[experiment].excluded_levels")

    factors = data.get("factors")
    if factors is not None:
        if not isinstance(factors, dict):
            raise SidecarError(f"{path}: [factors] must be a table")
        for key in factors:
            if key not in {"levels", "declared_levels", "excluded_levels"}:
                logger.warning(f"Unknown key in [factors]: {key!r}")
        _merge_declared(factors.get("levels"), "[factors.levels]")
        _merge_declared(factors.get("declared_levels"), "[factors.declared_levels]")
        _merge_excluded(factors.get("excluded_levels"), "[factors.excluded_levels]")

    if "excluded_levels" in data:
        _merge_excluded(data.get("excluded_levels"), "[excluded_levels]")

    return declared, excluded


def _quote_sql_ident(name: str) -> str:
    """Quote a SQL identifier so DuckDB reserved keywords (e.g. `case`) never fail."""
    escaped = str(name).replace('"', '""')
    return f'"{escaped}"'


def schema_type_to_sql(spec_val: object) -> str | None:
    """Map a `[result_schema]` value (scalar type string or nested table dict) to a DuckDB SQL type."""
    mapping = {
        "int": "INTEGER",
        "float": "DOUBLE",
        "str": "VARCHAR",
        "bool": "BOOLEAN",
    }
    if isinstance(spec_val, str):
        return mapping.get(spec_val, "VARCHAR")
    if isinstance(spec_val, dict):
        fields: list[str] = []
        for sub_k, sub_v in spec_val.items():
            sub_sql = schema_type_to_sql(sub_v)
            if sub_sql is not None:
                fields.append(f"{_quote_sql_ident(sub_k)} {sub_sql}")
        if fields:
            return f"STRUCT({', '.join(fields)})"
        return "VARCHAR"
    return None


def missing_result_schema_fields(
    result_schema: dict[str, Any],
    result: dict[str, Any],
    *,
    exclude: Collection[str] = frozenset(),
    _prefix: str = "",
) -> list[str]:
    """Return declared `[result_schema]` field names omitted from ``result``."""
    missing: list[str] = []
    for key, spec_val in result_schema.items():
        if not _prefix and key in exclude:
            continue
        dotted = f"{_prefix}.{key}" if _prefix else str(key)
        if key not in result:
            missing.append(dotted)
            continue
        if isinstance(spec_val, dict) and isinstance(result[key], dict):
            missing.extend(
                missing_result_schema_fields(
                    spec_val,
                    result[key],
                    exclude=frozenset(),
                    _prefix=dotted,
                )
            )
    return missing


def single_row_projection(
    row: dict,
    *,
    result_schema: dict[str, Any] | None = None,
) -> str:
    """Render a dict as a DuckDB single-row SELECT projection.

    Produces the `{cols}` of `SELECT (<condition>) FROM (SELECT {cols})` — the shape used
    to evaluate a scalar SQL fragment against one row of in-memory facts, with no table
    or catalog access.

    Promoted to module level so the corpus's `applies_when` fragments evaluate through the
    *same* mechanism as `[outcomes].condition` rather than a copy of it. Note the two share
    the mechanism only: the columns differ entirely, because outcome conditions see a
    script's `result` dict while `applies_when` sees facts about a script and its sidecar.

    Values are rendered as SQL literals. Nested structures (dict/list) cannot be addressed
    by a scalar condition anyway, so they are encoded as inert JSON strings — the row still
    evaluates instead of raising on Python-repr syntax.

    Non-finite floats (`inf`, `-inf`, `nan`) are special-cased: `repr()` renders them as the
    bare tokens `inf`/`-inf`/`nan`, which DuckDB parses as unqualified column references, not
    float literals — `SELECT inf::DOUBLE` fails with "Referenced column \"inf\" was not found"
    rather than producing a value at all (debt #1941). Quoting them as string literals cast to
    DOUBLE (`'inf'::DOUBLE`) is the form DuckDB accepts, and DuckDB then applies IEEE 754
    semantics for the finite comparisons that matter here (`inf < 5` is `false`, `-inf < 5` is
    `true`). NaN is rendered as SQL `NULL`, not `'nan'::DOUBLE`: DuckDB orders NaN above
    +inf (so `'nan'::DOUBLE > 0.9` is TRUE), which would let a broken measurement satisfy a
    `pass` condition. As NULL, every comparison on it is NULL, no condition matches, and the
    outcome is `unknown` unless a condition tests `x IS NULL` explicitly.

    When ``result_schema`` is given, any column declared in ``result_schema`` that is absent
    from ``row`` is bound as a typed SQL ``NULL`` so partial/refusal payloads can still be
    graded without a DuckDB ``BinderException`` (while undeclared columns still fail closed).
    """
    parts = [f"{_sql_scalar_expr(v)} AS {_quote_sql_ident(k)}" for k, v in row.items()]
    if result_schema:
        for k, spec_val in result_schema.items():
            if k in row:
                continue
            sql_t = schema_type_to_sql(spec_val)
            if sql_t is not None:
                parts.append(f"NULL::{sql_t} AS {_quote_sql_ident(k)}")
    return ", ".join(parts)


def _sql_scalar_expr(v: object) -> str:
    """Render a non-nested value as a DuckDB scalar literal (see single_row_projection)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        if v != v:  # NaN: NULL so it can never satisfy a comparison (see single_row_projection)
            return "NULL::DOUBLE"
        if v == float("inf"):
            return "'inf'::DOUBLE"
        if v == float("-inf"):
            return "'-inf'::DOUBLE"
        return f"{v!r}::DOUBLE"
    if isinstance(v, int):
        return f"{v!r}"
    if isinstance(v, (dict, list)):
        v = json.dumps(v)
    escaped = str(v).replace("'", "''")
    return f"'{escaped}'"


def _sql_struct_expr(
    d: dict,
    *,
    schema_dict: dict[str, Any] | None = None,
) -> str:
    """Render a dict as a DuckDB STRUCT literal, recursing into nested dicts.

    Lists inside a struct stay inert JSON text, as they do at top level. An empty dict has no
    DuckDB STRUCT form (`{}` is rejected), so it is NULL: any `a.b` on it is NULL, not a match.
    """
    fields = []
    for key, value in d.items():
        sub_schema = (
            schema_dict.get(key)
            if isinstance(schema_dict, dict) and isinstance(schema_dict.get(key), dict)
            else None
        )
        value_sql = (
            _sql_struct_expr(value, schema_dict=sub_schema)
            if isinstance(value, dict)
            else _sql_scalar_expr(value)
        )
        fields.append(f"{_sql_scalar_expr(str(key))}: {value_sql}")
    if isinstance(schema_dict, dict):
        for sub_k, sub_v in schema_dict.items():
            if sub_k in d:
                continue
            sql_t = schema_type_to_sql(sub_v)
            if sql_t is not None:
                fields.append(f"{_sql_scalar_expr(str(sub_k))}: NULL::{sql_t}")
    if not fields:
        return "NULL"
    return "{" + ", ".join(fields) + "}"


def _struct_row_projection(
    row: dict,
    *,
    result_schema: dict[str, Any] | None = None,
) -> str:
    """Like single_row_projection, but each dict-valued column is a STRUCT, so `a.b` addresses it."""
    parts: list[str] = []
    for k, v in row.items():
        sub_schema = (
            result_schema.get(k)
            if isinstance(result_schema, dict) and isinstance(result_schema.get(k), dict)
            else None
        )
        expr = (
            _sql_struct_expr(v, schema_dict=sub_schema)
            if isinstance(v, dict)
            else _sql_scalar_expr(v)
        )
        parts.append(f"{expr} AS {_quote_sql_ident(k)}")
    if result_schema:
        for k, spec_val in result_schema.items():
            if k in row:
                continue
            sql_t = schema_type_to_sql(spec_val)
            if sql_t is not None:
                parts.append(f"NULL::{sql_t} AS {_quote_sql_ident(k)}")
    return ", ".join(parts)


def _condition_value(
    condition: str,
    result: dict,
    *,
    con: duckdb.DuckDBPyConnection | None = None,
    result_schema: dict[str, Any] | None = None,
) -> object:
    """Evaluate one outcome SQL fragment against `result` and return its value (None if no row).

    Top-level values bind exactly as they always have (single_row_projection). Only when that
    raises AND the result holds a nested dict is the fragment retried with dicts bound as STRUCTs,
    so `a.b` addresses a nested field. A fragment that evaluates the legacy way is never re-bound,
    so every case that already worked keeps its meaning. A failure raises; callers must report it.
    """
    owns_con = con is None
    if con is None:
        con = duckdb.connect(":memory:")
    try:
        try:
            rows = con.execute(
                f"SELECT ({condition}) FROM (SELECT {single_row_projection(result, result_schema=result_schema)})"
            ).fetchall()
        except Exception:
            if not any(isinstance(v, dict) for v in result.values()):
                raise
            rows = con.execute(
                f"SELECT ({condition}) FROM (SELECT {_struct_row_projection(result, result_schema=result_schema)})"
            ).fetchall()
        return rows[0][0] if rows else None
    finally:
        if owns_con:
            con.close()


# Labels that name a non-pass result, whatever the author spelled them. Moved here from
# linter.py (where they were private) so the runner's failed-run rule uses the same definition.
NON_PASS_OUTCOME_LABELS = frozenset(
    {
        "invalid",
        "fail",
        "failed",
        "marginal",
        "error",
        "unknown",
        "rejected",
        "falsified",
        "no_go",
        "no-go",
    }
)
NON_PASS_OUTCOME_SUFFIXES = ("_invalid", "_fail", "_failed", "_rejected")
# Rejecting the null hypothesis is the usual name of a supporting result.
_NULL_REJECTED_LABEL = re.compile(r"(^|_)(null|h0)_rejected$")
_NEGATED_LABEL = re.compile(r"(^|_)(non|not)_")


def is_pass_direction_outcome(sidecar: Any, label: str, spec: Any) -> bool:
    """Return True if `label` is a pass-direction outcome.

    In this order: a residual or reserved label never is; neither is ``fail``, or a label listed
    in ``[controls] negative_outcome``. A label listed in ``[controls] positive_outcome`` is,
    whatever its name, and so are ``null_rejected`` and ``h0_rejected``, also with a prefix.
    Otherwise a label is pass-direction unless its name is a known non-pass word (``rejected``,
    ``no_go``, ...) or ends in a non-pass suffix (``_failed``, ...). Names the rule does not know
    (for example ``unstable``) count as pass-direction.
    """
    if spec.is_residual or label in RESERVED_OUTCOME_LABELS:
        return False
    low = label.lower()
    controls = getattr(sidecar, "controls", None)
    if low == "fail" or (controls is not None and label in (controls.negative_outcome or ())):
        return False
    if controls is not None and label in (controls.positive_outcome or ()):
        return True
    return is_pass_direction_name(label)


def is_pass_direction_name(label: str) -> bool:
    """The label rules alone, for when no declaration can be read."""
    low = label.lower()
    if label in RESERVED_OUTCOME_LABELS:
        return False
    if _NULL_REJECTED_LABEL.search(low):
        return not _NEGATED_LABEL.search(low)
    return low not in NON_PASS_OUTCOME_LABELS and not low.endswith(NON_PASS_OUTCOME_SUFFIXES)


def pass_direction_labels(sidecar: Sidecar) -> set[str]:
    """The set of pass-direction outcome labels, by :func:`is_pass_direction_outcome`.

    Used for evidence: e-values (`compute_evalue`), the Union Gate's failure verdict, the
    contradicted-citation check and the tentative label of an observation run. Debt #4342 moved these off `derive_pass_labels`,
    which counts a non-residual `fail` as a pass. `is_failure_outcome` still uses
    `derive_pass_labels` (its post-mortem trigger is left unchanged until after the campaign).
    """
    return {
        label
        for label, spec in sidecar.outcomes.items()
        if is_pass_direction_outcome(sidecar, label, spec)
    }


def derive_pass_labels(sidecar: Sidecar) -> set[str]:
    """Outcome labels in the *pass* direction.

    Outcome labels have no canonical set — unlike `stage_name`, which is constrained to
    CANONICAL_STAGES, the author names each `[outcomes.<label>]` branch freely — so this is
    derived from the sidecar's own declarations rather than matched against a fixed vocabulary.

    Excluded: residual catch-all branches, the bookkeeping labels `marginal` / `error` /
    `unknown`, and every bathos-reserved label (`observed`, `invalid_measurement`), none of which
    is a declared scientific outcome.
    """
    return {
        label
        for label, spec in sidecar.outcomes.items()
        if not spec.is_residual
        and label not in ("marginal", "error", "unknown")
        and label not in RESERVED_OUTCOME_LABELS
    }


def is_failure_outcome(sidecar: Sidecar | None, outcome_label: str) -> bool:
    """Did this run land outside the pass direction? (obligation trigger 1, spec §5.1)

    **Not** a literal match on ``"fail"``: `unstable`, `rejected` and `no-go` are all legal
    names for the same thing and a string match would silently miss every one of them. The
    spec defines the trigger against the same `pass_labels` set `compute_evalue` derives,
    which is why that derivation now lives in :func:`derive_pass_labels`.

    ``""`` and ``"unknown"`` are **not** failures — they mean no outcome was evaluated at all,
    which is a different thing from an evaluated non-pass, and an obligation to explain a
    result that was never computed would be noise.

    ``"observed"`` is treated the same way: an exploratory or calibrating run records a value,
    not a verdict, so it never opens a `outcome_failed` obligation whatever its tentative label
    (spec §3.2, C5).

    `marginal`, `error`, and residual catch-all branches **are** failures here: none of them is
    a pass. That is the spec's rule applied literally, and it is the widest of the four
    triggers — see the calibration note in `obligations.TRIGGERS`.
    """
    if sidecar is None or outcome_label in NEUTRAL_OUTCOME_LABELS:
        return False
    return outcome_label not in derive_pass_labels(sidecar)


def _resolve_continuous_stds(spec: ContinuousPopperSpec) -> tuple[float, float]:
    """Return effective (null_std, alt_std) from a ContinuousPopperSpec, raising ValueError if invalid."""
    sigma0 = spec.null_std if spec.null_std is not None else spec.std
    sigma1 = spec.alt_std if spec.alt_std is not None else spec.std
    if sigma0 is None or sigma1 is None:
        raise ValueError("ContinuousPopperSpec requires 'std' or both 'null_std' and 'alt_std'")
    if not (math.isfinite(sigma0) and sigma0 > 0):
        raise ValueError(f"null_std/std must be finite and > 0, got {sigma0!r}")
    if not (math.isfinite(sigma1) and sigma1 > 0):
        raise ValueError(f"alt_std/std must be finite and > 0, got {sigma1!r}")
    return float(sigma0), float(sigma1)


def _equal_std_log_e(x: float, mu0: float, mu1: float, sigma0: float) -> float:
    """Compute log(e-value) when null and alt standard deviations are equal."""
    d = (mu1 - mu0) / sigma0
    z0 = (x - mu0) / sigma0
    z1 = (x - mu1) / sigma0
    if d == 0.0:
        return 0.0
    if math.isfinite(d) and math.isfinite(z0) and math.isfinite(z1):
        z_sum = z0 + z1
        if z_sum == 0.0:
            return 0.0
        return 0.5 * d * z_sum
    mid = mu0 + 0.5 * (mu1 - mu0)
    if x == mid:
        return 0.0
    return 700.0 if (x > mid) == (mu1 > mu0) else -700.0


def compute_continuous_evalue(
    spec: ContinuousPopperSpec,
    value: float,
) -> float:
    """Compute a strictly positive e-value for a continuous metric observation.

    Supports ``method="gaussian"`` (normal likelihood ratio between
    ``N(null_mean, sigma0^2)`` and ``N(alt_mean, sigma1^2)``) and
    ``method="subgaussian"`` (exponential MGF e-value with variance proxy ``std^2``).
    Log-evalue is clamped to ``[-700, 700]`` so the returned float is always finite and ``> 0``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Continuous metric value must be numeric, got {value!r}")
    x = float(value)
    if not math.isfinite(x):
        raise ValueError(f"Continuous metric value must be finite, got {value!r}")
    if spec.null_mean is None or not math.isfinite(spec.null_mean):
        raise ValueError(f"ContinuousPopperSpec.null_mean must be finite, got {spec.null_mean!r}")
    if spec.alt_mean is None or not math.isfinite(spec.alt_mean):
        raise ValueError(f"ContinuousPopperSpec.alt_mean must be finite, got {spec.alt_mean!r}")

    mu0 = float(spec.null_mean)
    mu1 = float(spec.alt_mean)
    sigma0, sigma1 = _resolve_continuous_stds(spec)

    method = (spec.method or "gaussian").strip().lower()
    if method == "gaussian":
        if sigma0 == sigma1:
            log_e = _equal_std_log_e(x, mu0, mu1, sigma0)
        else:
            z0 = (x - mu0) / sigma0
            z1 = (x - mu1) / sigma1
            log_scale = math.log(sigma0 / sigma1)
            if math.isfinite(z0) and math.isfinite(z1):
                scale = max(abs(z0), abs(z1))
                if scale <= 1e150:
                    log_e = log_scale + 0.5 * (z0 * z0 - z1 * z1)
                else:
                    u0 = z0 / scale
                    u1 = z1 / scale
                    diff = u0 * u0 - u1 * u1
                    log_e = log_scale if diff == 0.0 else log_scale + 0.5 * scale * (scale * diff)
            elif not math.isfinite(z0) and math.isfinite(z1):
                log_e = 700.0
            elif math.isfinite(z0) and not math.isfinite(z1):
                log_e = -700.0
            else:
                log_e = 700.0 if sigma0 < sigma1 else -700.0
    elif method == "subgaussian":
        if sigma0 != sigma1:
            raise ValueError("subgaussian method requires equal null and alt std")
        log_e = _equal_std_log_e(x, mu0, mu1, sigma0)
    else:
        raise ValueError(f"Unsupported continuous popper method {method!r}")

    log_e = max(-700.0, min(700.0, log_e))
    evalue = math.exp(log_e)
    assert evalue > 0, f"compute_continuous_evalue produced non-positive value {evalue}"
    return evalue


def compute_evalue(
    sidecar: Sidecar,
    outcome_label: str,
    pass_labels: set[str] | None = None,
    result_values: dict[str, typing.Any] | None = None,
    *,
    run_failed: bool = False,
) -> float:
    """Compute the likelihood-ratio e-value for a single run outcome.

    ``run_failed`` (the run crashed or was refused) caps the value at 1.0: a failed run can count
    against a hypothesis but never for it, whatever label, weight or metric it stored.

    When ``sidecar.popper_continuous`` is configured and ``result_values`` supplies a
    finite numeric value for ``sidecar.popper_continuous.metric``, computes the
    continuous metric e-value via :func:`compute_continuous_evalue`. Otherwise falls back
    to discrete outcome e-value computation.

    Returns 1.0 (neutral) if the sidecar has no [popper] block.
    Error, unknown, observed, invalid_measurement, and invariant_fail outcomes always
    return 1.0 (non-overridable).
    """
    if run_failed:
        return min(1.0, compute_evalue(sidecar, outcome_label, pass_labels, result_values))
    # Same neutral set as before plus invalid_measurement, invariant_fail, and epistemic labels;
    # "" is deliberately not here (it always fell through to the fail-direction formula, and still does).
    if outcome_label == "error" or outcome_label in (NEUTRAL_OUTCOME_LABELS - {""}):
        return 1.0

    if sidecar.popper_continuous is not None and isinstance(result_values, dict):
        metric_name = sidecar.popper_continuous.metric
        if metric_name and metric_name in result_values:
            raw_val = result_values[metric_name]
            if (
                raw_val is not None
                and not isinstance(raw_val, bool)
                and isinstance(raw_val, (int, float))
                and math.isfinite(float(raw_val))
            ):
                return compute_continuous_evalue(sidecar.popper_continuous, float(raw_val))

    if sidecar.popper_null_pass_rate is None:
        return 1.0

    # Explicit weight override takes priority
    if outcome_label in sidecar.popper_weights:
        return float(sidecar.popper_weights[outcome_label])

    null = sidecar.popper_null_pass_rate
    alt = sidecar.popper_alt_pass_rate
    if alt is None:
        return 1.0

    # Marginal: hard default 1.0
    if outcome_label == "marginal":
        return 1.0

    # Determine pass-direction labels if not provided (debt #4342: the pass-direction rule)
    if pass_labels is None:
        pass_labels = pass_direction_labels(sidecar)

    evalue = alt / null if outcome_label in pass_labels else (1.0 - alt) / (1.0 - null)

    assert evalue > 0, (
        f"compute_evalue produced non-positive value {evalue} for outcome '{outcome_label}'"
    )
    return evalue


def resolve_epistemic_class(sidecar: Sidecar, *, stem_has_prior_runs: bool) -> str | None:
    """Resolve a run's epistemic class from its sidecar (spec §3.1 table, in order).

    Returns one of :data:`EPISTEMIC_CLASSES`, or ``None`` meaning "invalid": an exploration or
    calibration stage without its block, on a stem with no prior runs. The validator turns
    ``None`` into an error. Shape gating: a declared stage only takes the new class when the
    sidecar has the new shape, so the 66 legacy sidecars that declare `exploration`/`calibration`
    with real `[outcomes]` keep today's rules.
    """
    if sidecar.kind != SidecarKind.EXPERIMENT:
        return "legacy"
    if not sidecar.stage_name_declared:
        return "legacy"
    raw = sidecar.stage_name_raw
    if raw in STAGE_ALIASES:
        raw = STAGE_ALIASES[raw]
    if raw not in CANONICAL_STAGES:
        # A typo ("validaton") fails closed: it can never loosen the rules.
        return "confirmatory"
    if raw == "spike":
        return "spike"
    if raw == "exploration":
        if sidecar.observe is not None:
            return "exploratory"
    elif raw == "calibration":
        if sidecar.calibrate is not None:
            return "calibrating"
    else:
        # validation / ablation / production
        return "confirmatory"
    # exploration or calibration, but its block is missing.
    return "legacy" if stem_has_prior_runs else None


# --- source grammar (spec §3.2 "source grammar", closed) ----------------------------------------


@dataclass(frozen=True)
class SourceRef:
    """A parsed `source = "..."` value. Only the fields its `kind` uses are set."""

    kind: str  # "lit" | "run" | "sesoi" | "provisional" | "card"
    ref: str = ""  # lit:<ref>, card:<id>
    field: str = ""  # run:<id>:<field>
    value: float | None = None  # sesoi:<value>:<why>
    why: str = ""  # sesoi / provisional


def parse_source(s: str) -> SourceRef | None:
    """Parse a `source` value against the closed grammar. Returns None when malformed.

    Accepted: ``lit:<ref>``, ``run:<id>:<field>``, ``sesoi:<finite float>:<why>``,
    ``provisional:<why>``, ``card:<id>``. Every part must be non-empty. Any ``${`` is rejected
    (an unexpanded template placeholder is never a source).
    """
    if not isinstance(s, str) or "${" in s:
        return None
    kind, sep, rest = s.partition(":")
    if not sep or not rest.strip():
        return None
    if kind == "lit":
        return SourceRef(kind="lit", ref=rest)
    if kind == "card":
        return SourceRef(kind="card", ref=rest)
    if kind == "provisional":
        return SourceRef(kind="provisional", why=rest)
    if kind == "run":
        parts = rest.split(":")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            return None
        return SourceRef(kind="run", ref=parts[0], field=parts[1])
    if kind == "sesoi":
        value_s, sep2, why = rest.partition(":")
        if not sep2 or not why.strip():
            return None
        try:
            value = float(value_s)
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        return SourceRef(kind="sesoi", value=value, why=why)
    return None


# --- sanity expressions (spec §3.2 validator rules) ---------------------------------------------

# Allowlist of serialized expression node classes (spec 261015 §3.2). Every class not named here
# is rejected, so a new DuckDB node type (CASE, SUBQUERY, BETWEEN, WINDOW, ...) cannot slip in.
# CAST is admitted only as the bare TRUE/FALSE literal form (see _sanity_bool_cast_ok). FUNCTION
# is admitted only over result fields with no literal anywhere beneath it (see _sanity_walk), so
# `isfinite(x)` is an instrument check while `x > 1+1+1` or `sum(x) FILTER (WHERE x > 5)` is not.
_SANITY_NODE_CLASSES = {
    "COLUMN_REF",
    "CONSTANT",
    "COMPARISON",
    "CONJUNCTION",
    "OPERATOR",
    "CAST",
    "FUNCTION",
}
# OPERATOR types admitted. `x IN (...)` is an OPERATOR of type COMPARE_IN, so it is rejected here.
_SANITY_OPERATOR_TYPES = {"OPERATOR_NOT", "OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL"}
_SANITY_NUMERIC_TYPES = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "FLOAT",
    "DOUBLE",
    "DECIMAL",
}


def _sanity_children(node: dict) -> list[dict]:
    """Every dict under `node`, whatever the key, including dicts inside lists.

    Deliberately generic. A fixed key list (left/right/child/children) let constants hide under
    other keys (FUNCTION `filter`, `order_bys`, CASE branches, window parts) and never be
    inspected. Walking every value means nothing in the serialized tree is skipped.
    """
    kids: list[dict] = []
    for value in node.values():
        if isinstance(value, dict):
            kids.append(value)
        elif isinstance(value, list):
            kids.extend(v for v in value if isinstance(v, dict))
    return kids


def _sanity_descendants(node: dict) -> list[dict]:
    out: list[dict] = []
    stack = _sanity_children(node)
    while stack:
        n = stack.pop()
        out.append(n)
        stack.extend(_sanity_children(n))
    return out


def _sanity_constant_ok(node: dict) -> bool:
    """A literal is allowed only if it is 0, 1, NULL or a boolean (spec §3.2)."""
    literal = node.get("literal")
    if isinstance(literal, dict):
        # DuckDB 2.x serializes a constant as {"literal": {"kind", "text"}}; 1.x used "value"
        # (handled below). The text is parsed exactly, so `1e9`, `-5`, `0.5` stay rejected.
        kind = literal.get("kind")
        if kind in ("NULL_LITERAL", "BOOLEAN"):
            return True
        if kind in ("INTEGER", "NUMERIC"):
            from decimal import Decimal, InvalidOperation

            try:
                return Decimal(str(literal.get("text", ""))) in (0, 1)
            except InvalidOperation:
                return False
        return False
    value = node.get("value") or {}
    typ = value.get("type") or {}
    type_id = typ.get("id")
    if value.get("is_null") or type_id == "NULL":
        return True
    if type_id == "BOOLEAN":
        return True
    if type_id in _SANITY_NUMERIC_TYPES:
        raw = value.get("value")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return False
        if type_id == "DECIMAL":
            raw = raw / (10 ** int((typ.get("type_info") or {}).get("scale", 0)))
        return raw in (0, 1)
    return False


def _sanity_bool_cast_ok(node: dict) -> bool:
    """`TRUE` / `FALSE` parse as CAST(CONSTANT VARCHAR 't'|'f' AS BOOLEAN); accept only that."""
    child = node.get("child") or {}
    value = (child.get("value") or {}) if child.get("class") == "CONSTANT" else {}
    return (
        (node.get("cast_type") or {}).get("id") == "BOOLEAN"
        and (value.get("type") or {}).get("id") == "VARCHAR"
        and value.get("value") in ("t", "f")
    )


def _sanity_walk(node: dict, fields: set[str], errors: list[str], expr: str) -> None:
    cls = node.get("class")
    if cls is None:
        # A payload dict (a type, a value, a type_info), not an expression node. Carries no
        # semantics of its own, but may hold expression nodes, so keep descending.
        for kid in _sanity_children(node):
            _sanity_walk(kid, fields, errors, expr)
        return
    if cls not in _SANITY_NODE_CLASSES:
        errors.append(f"sanity {expr!r}: unsupported expression ({cls})")
        return
    if cls == "COLUMN_REF":
        names = node.get("column_names") or []
        if len(names) != 1:
            errors.append(f"sanity {expr!r}: qualified reference {'.'.join(names)!r} not allowed")
        elif names[0] not in fields:
            errors.append(f"sanity {expr!r}: unknown field {names[0]!r}")
    elif cls == "CONSTANT":
        if not _sanity_constant_ok(node):
            errors.append(f"sanity {expr!r}: literal not allowed (only 0, 1, NULL, true, false)")
    elif cls == "CAST":
        # TRUE / FALSE parse as CAST('t'|'f' AS BOOLEAN). That exact shape is the literal and its
        # child is consumed here; any other cast (CAST(x AS INT), ...) is rejected outright.
        if not _sanity_bool_cast_ok(node):
            errors.append(f"sanity {expr!r}: cast not allowed")
        return
    elif cls == "OPERATOR":
        op_type = node.get("type")
        if op_type not in _SANITY_OPERATOR_TYPES:
            errors.append(
                f"sanity {expr!r}: operator not allowed ({op_type}); only NOT, IS NULL, IS NOT NULL"
            )
            return
    elif cls == "FUNCTION":
        # Spec §3.2: a function (arithmetic included) may not carry any literal, even 0 or 1,
        # because that is how a cutoff hides (`x > 1+1+1`). The walk is over the whole subtree,
        # so a literal under `filter`/`order_bys` counts too. It must also read a result field.
        descendants = _sanity_descendants(node)
        if any(d.get("class") in ("CONSTANT", "CAST") for d in descendants):
            errors.append(
                f"sanity {expr!r}: literal inside a function or arithmetic expression "
                "(e.g. 'x > 1+1+1') is not allowed"
            )
            return
        if not any(d.get("class") == "COLUMN_REF" for d in descendants):
            errors.append(f"sanity {expr!r}: function call must reference a result field")
            return
    # COMPARISON, CONJUNCTION and an admitted FUNCTION are allowed as written; their operands are
    # checked below.
    for kid in _sanity_children(node):
        _sanity_walk(kid, fields, errors, expr)


def check_sanity_expr(expr: str, schema_fields: set[str]) -> list[str]:
    """Check one `[observe].sanity` entry. Returns error messages; empty means acceptable.

    The expression is parsed by DuckDB (not regex), so the check sees what will actually run.
    Only boolean combinations of `schema_fields` columns and the literals 0, 1, NULL and
    booleans pass. A literal inside arithmetic is rejected, so `x > 1+1+1` cannot hide a cutoff.
    """
    if not isinstance(expr, str) or not expr.strip():
        return ["sanity expression is empty"]
    try:
        row = (
            duckdb.connect()
            .execute("SELECT json_serialize_sql(?)", ["SELECT (" + expr + ")"])
            .fetchone()
        )
    except duckdb.Error as e:
        return [f"sanity {expr!r}: does not parse ({e})"]
    if row is None:
        return [f"sanity {expr!r}: does not parse (no serialization returned)"]
    parsed = json.loads(row[0])
    if parsed.get("error"):
        return [f"sanity {expr!r}: does not parse ({parsed.get('error_message', 'parse error')})"]
    statements = parsed.get("statements", [])
    if len(statements) != 1:
        return [f"sanity {expr!r}: must be a single expression"]
    node = statements[0].get("node", {})
    # Fail closed on anything but a bare `SELECT (<expr>)`: no FROM, WHERE, set ops or extra items.
    if (
        node.get("type") != "SELECT_NODE"
        or len(node.get("select_list", [])) != 1
        or (node.get("from_table") or {}).get("type") != "EMPTY"
        or node.get("where_clause") is not None
    ):
        return [f"sanity {expr!r}: must be a single expression"]
    errors: list[str] = []
    _sanity_walk(node["select_list"][0], schema_fields, errors, expr)
    return errors


# ── distributional breakdown (spec 261026) ───────────────────────────────────────────

#: Name heuristic for a worst-case aggregate: a max/min/worst/peak token, or a leading p_max.
_AGGREGATE_NAME_RE = re.compile(r"(?i)(^|_)(max|min|worst|peak)(_|$)|^p_?max")
_AGGREGATE_NAME_PREFIXES = ("n_", "is_", "has_")
_AGGREGATE_NAME_SUFFIXES = ("_n", "_count", "_samples", "_steps", "_idx", "_flag")
#: Result labels a breakdown check never applies to (no verdict was reached).
_BREAKDOWN_EXEMPT_LABELS = frozenset({"", "error", "invalid_measurement"})


@dataclass(frozen=True)
class UncoveredAggregate:
    """A worst-case aggregate that gates a verdict with no `[breakdown]` entry or waiver."""

    column: str
    sources: tuple[str, ...]  # e.g. ("outcomes.pass", "observe.sanity")
    reason: str  # "result_schema_meta" (opt-in) or "name" (heuristic)


def columns_referenced(fragment: str, known_columns) -> set[str]:
    """Which declared result_schema columns a SQL fragment mentions (word-boundary match)."""
    return {c for c in known_columns if re.search(rf"\b{re.escape(c)}\b", fragment)}


def expand_breakdown_aggregates(
    sidecar: Sidecar,
) -> tuple[dict[str, BreakdownAggregate], list[str]]:
    """Expand `[breakdown.aggregates]` keys against `[result_schema]` (spec D1).

    A key ending in `*` matches every **float** `[result_schema]` column that starts with the
    prefix and contains no `__`, so a prefix never matches its own summary columns. Returns
    (column -> settings, unmatched prefix keys). Explicit keys pass through unchanged; whether
    they are declared is `validate_sidecar`'s check. Expand first, then check summary columns.
    """
    block = sidecar.breakdown
    if block is None:
        return {}, []
    float_cols = [
        c for c, t in sidecar.result_schema.items() if isinstance(t, str) and t == "float"
    ]
    expanded: dict[str, BreakdownAggregate] = {}
    unmatched: list[str] = []
    for key, agg in block.aggregates.items():
        if not key.endswith("*"):
            expanded[key] = agg
            continue
        prefix = key[:-1]
        matches = [c for c in float_cols if "__" not in c and c.startswith(prefix)]
        if not matches:
            unmatched.append(key)
        for c in matches:
            expanded.setdefault(c, agg)
    return expanded, unmatched


def breakdown_summary_columns(sidecar: Sidecar) -> dict[str, str]:
    """Required summary columns (column -> declared type) for every expanded aggregate (D1)."""
    cols: dict[str, str] = {}
    expanded, _ = expand_breakdown_aggregates(sidecar)
    for col, agg in expanded.items():
        cols[f"{col}__worst_unit"] = "str"
        cols[f"{col}__second"] = "float"
        cols[f"{col}__median"] = "float"
        cols[f"{col}__n_units"] = "int"
        if agg.bound is not None:
            cols[f"{col}__n_over"] = "int"
    return cols


def effective_label(outcome: str | None, tentative_outcome: str | None) -> str | None:
    """The label a breakdown check reads: an exploratory run's `observed` defers to its
    `tentative_outcome` (spec D1, A18)."""
    if outcome == "observed" and tentative_outcome:
        return tentative_outcome
    return outcome


def label_names_nonresidual_outcome(sidecar: Sidecar, label: str | None) -> bool:
    """True iff `label` is a declared, non-residual `[outcomes.*]` label (None, `error`,
    `invalid_measurement` and residual labels are exempt from the breakdown checks)."""
    if label is None or label in _BREAKDOWN_EXEMPT_LABELS:
        return False
    spec = sidecar.outcomes.get(label)
    return spec is not None and not spec.is_residual


def missing_breakdown_columns(sidecar: Sidecar, result: dict) -> list[str]:
    """Summary columns a declared `[breakdown]` requires that `result` lacks."""
    return [c for c in breakdown_summary_columns(sidecar) if c not in result]


def _aggregate_like_name(col: str, declared_type: str) -> bool:
    if declared_type != "float" or "__" in col:
        return False
    if col.startswith(_AGGREGATE_NAME_PREFIXES) or col.endswith(_AGGREGATE_NAME_SUFFIXES):
        return False
    return _AGGREGATE_NAME_RE.search(col) is not None


def uncovered_aggregates(sidecar: Sidecar) -> list[UncoveredAggregate]:
    """Worst-case aggregates referenced by a verdict that no `[breakdown]` entry covers (D2).

    Reads every `[outcomes.*].condition` and every `[observe].sanity` expression. A column is
    aggregate-like when it opts in via `[result_schema_meta.<col>] aggregate = true` (which
    overrides the type and name rules), or when it is a float column with no `__` whose name
    matches the max/min/worst/peak heuristic and is not a count/flag/index. A `[breakdown]`
    `waive` covers everything. Pure; no I/O.
    """
    if sidecar.breakdown is not None and sidecar.breakdown.waive:
        return []
    schema = {c: t for c, t in sidecar.result_schema.items() if isinstance(t, str)}
    fragments: list[tuple[str, str]] = [
        (f"outcomes.{label}", spec.condition)
        for label, spec in sidecar.outcomes.items()
        if spec.condition
    ]
    if sidecar.observe is not None:
        fragments += [("observe.sanity", expr) for expr in sidecar.observe.sanity]
    covered, _ = expand_breakdown_aggregates(sidecar)
    found: dict[str, list[str]] = {}
    for source, fragment in fragments:
        for col in sorted(columns_referenced(fragment, schema)):
            sources = found.setdefault(col, [])
            if source not in sources:
                sources.append(source)
    out: list[UncoveredAggregate] = []
    for col, sources in found.items():
        if col in covered:
            continue
        if sidecar.result_schema_meta.get(col, {}).get("aggregate") is True:
            reason = "result_schema_meta"
        elif _aggregate_like_name(col, schema[col]):
            reason = "name"
        else:
            continue
        out.append(UncoveredAggregate(col, tuple(sources), reason))
    return out


def uncovered_aggregate_message(u: UncoveredAggregate) -> str:
    """One-line advisory for an uncovered aggregate, shared by the runner and `validate_sidecar`."""
    return (
        f"{u.column!r} gates a verdict ({', '.join(u.sources)}) with no [breakdown] covering it; "
        f"declare [breakdown.aggregates.{u.column}] (per-unit worst/second/median/n_units/n_over) "
        'or [breakdown] waive = "reason" (rule STAT-005)'
    )


@dataclass(frozen=True)
class NearBound:
    """One aggregate whose result sits at its declared bound (spec 261026 D6)."""

    column: str
    kind: str  # "single_unit" | "margin"
    detail: str


def _finite_number(value) -> float | None:
    """`value` as a finite float, or None (missing, None, bool, str, NaN, inf = unevaluated)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def near_bound(sidecar: Sidecar, results: dict) -> list[NearBound]:
    """Aggregates whose result is near the declared `bound` (spec 261026 D6). Pure.

    For each expanded `[breakdown]` aggregate with a `bound`:
    - **single_unit** (parameter-free): `__n_over == 1` with `__n_units >= 2`. With one unit,
      "one unit over" carries no distributional information.
    - **margin**: `|value - bound| <= margin`, the band symmetric (just under is as fragile as
      just over). The default margin when `bound != 0` is `0.10 * |bound|` -- **an arbitrary
      10 %**, chosen so the check is never off; a false positive costs one fork record, never a
      block. `bound = 0` with no explicit margin is a validation error and never fires here.
    A missing, None, NaN or non-numeric value is "unevaluated", never near-bound.
    """
    hits: list[NearBound] = []
    expanded, _ = expand_breakdown_aggregates(sidecar)
    for col, agg in expanded.items():
        if agg.bound is None:
            continue
        n_over = _finite_number(results.get(f"{col}__n_over"))
        n_units = _finite_number(results.get(f"{col}__n_units"))
        if n_over == 1 and n_units is not None and n_units >= 2:
            hits.append(
                NearBound(col, "single_unit", f"1 of {int(n_units)} units is over {agg.bound:g}")
            )
        value = _finite_number(results.get(col))
        margin = agg.margin if agg.margin is not None else 0.10 * abs(agg.bound)
        if value is not None and margin > 0 and abs(value - agg.bound) <= margin:
            hits.append(
                NearBound(
                    col, "margin", f"{value:g} is within {margin:g} of the bound {agg.bound:g}"
                )
            )
    return hits


PARITY_DECLARATION_SUFFIX = ".parity.bth.toml"
DISCREPANCY_REGISTER_SUFFIX = ".discrepancies.bth.toml"


def is_parity_or_discrepancy_toml(path: Path | str) -> bool:
    """Return True for parity record declarations or discrepancy registers ending in `.bth.toml`."""
    name = path.name if isinstance(path, Path) else Path(path).name
    return name.endswith(PARITY_DECLARATION_SUFFIX) or name.endswith(DISCREPANCY_REGISTER_SUFFIX)


def find_sidecar(script_path: Path) -> Path | None:
    """Return the .bth.toml adjacent to script_path, or None if absent.

    Excludes ``*.parity.bth.toml`` and ``*.discrepancies.bth.toml`` (WP03a).
    """
    candidate = script_path.parent / f"{script_path.stem}.bth.toml"
    if is_parity_or_discrepancy_toml(candidate):
        return None
    return candidate if candidate.exists() else None


def _safe_snapshot_key(value: str) -> str:
    """Validate an identifier (sha256 or run_id) used as a snapshot filename stem."""
    if not value or "/" in value or "\\" in value or ".." in value or value in (".", ".."):
        raise ValueError(f"Unsafe sidecar snapshot key: {value!r}")
    return value


def sidecar_snapshot_dir(catalog_dir: Path) -> Path:
    """Catalog directory holding frozen sidecar snapshots (`<catalog>/sidecars/snapshots/`)."""
    return Path(catalog_dir) / "sidecars" / "snapshots"


def sidecar_snapshot_path(catalog_dir: Path, sha256: str) -> Path:
    """Content-addressed frozen TOML path for a sidecar sha256."""
    return sidecar_snapshot_dir(catalog_dir) / f"{_safe_snapshot_key(sha256)}.bth.toml"


def run_sidecar_snapshot_path(catalog_dir: Path, run_id: str) -> Path:
    """Per-run frozen sidecar declaration JSON path (fallback when sha256 is absent)."""
    return sidecar_snapshot_dir(catalog_dir) / "by_run" / f"{_safe_snapshot_key(run_id)}.json"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def snapshot_sidecar_file(
    sidecar_path: Path,
    catalog_dir: Path,
    *,
    sha256: str = "",
    run_id: str = "",
) -> Path | None:
    """Freeze a sidecar TOML file into `<catalog>/sidecars/snapshots/` (best-effort).

    Writes `<sha256>.bth.toml` (content-addressed) and, when `run_id` is given and
    `sha256` was empty, also records a per-run declaration snapshot so a disappearing
    `/tmp` worktree never loses the sidecar even for runs lacking `sidecar_sha256`.
    """
    try:
        raw = Path(sidecar_path).read_bytes()
    except OSError as e:
        logger.debug("Could not read sidecar for snapshot %s: %s", sidecar_path, e)
        return None
    actual_sha = hashlib.sha256(raw).hexdigest()
    target_sha = actual_sha
    if sha256 and sha256 != actual_sha:
        # Preserve the exact bytes we read under their actual hash rather than mislabeling.
        logger.debug(
            "Sidecar %s sha256 %s differs from expected %s; snapshotting under actual hash",
            sidecar_path,
            actual_sha,
            sha256,
        )
    dest: Path | None = None
    try:
        dest = sidecar_snapshot_path(catalog_dir, target_sha)
        if not dest.is_file():
            _atomic_write_bytes(dest, raw)
    except (OSError, ValueError) as e:
        logger.warning("Failed to snapshot sidecar %s into %s: %s", sidecar_path, catalog_dir, e)
        dest = None

    if run_id:
        try:
            parsed = parse_sidecar(Path(sidecar_path))
            snapshot_sidecar_declaration(parsed, catalog_dir, run_id=run_id, sha256=target_sha)
        except Exception as e:  # noqa: BLE001 -- best-effort supplementary per-run pointer
            logger.debug("Could not write per-run sidecar snapshot for %s: %s", run_id, e)
    return dest


def snapshot_sidecar_declaration(
    sidecar: Sidecar,
    catalog_dir: Path,
    *,
    run_id: str,
    sha256: str = "",
) -> Path | None:
    """Freeze a parsed Sidecar's declaration payload under `<catalog>/sidecars/snapshots/by_run/`."""
    if not run_id:
        return None
    try:
        dest = run_sidecar_snapshot_path(catalog_dir, run_id)
        if dest.is_file():
            return dest
        payload = {
            "run_id": run_id,
            "sidecar_sha256": sha256,
            "declaration": sidecar.to_declaration(),
        }
        _atomic_write_bytes(dest, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode())
        return dest
    except (OSError, ValueError, TypeError) as e:
        logger.warning("Failed to snapshot sidecar declaration for %s: %s", run_id, e)
        return None


def _event_sidecar_declaration(db, run_id: str) -> dict | None:
    """Look up a frozen `sidecar` declaration from the run's events (`run.started`/`run.imported`)."""
    if db is None or not run_id:
        return None
    try:
        from bathos.runlog.fold_campaigns import member_sidecar_declaration

        rows = db.execute(
            "SELECT kind, ts, eid, data FROM events WHERE entity_key = ?",
            [json.dumps([run_id])],
        ).fetchall()
    except Exception:  # noqa: BLE001 -- legacy DBs have no events table
        return None
    if not rows:
        return None
    events = []
    for kind, ts, eid, raw_data in rows:
        try:
            data = json.loads(raw_data) if isinstance(raw_data, str) else (raw_data or {})
        except (json.JSONDecodeError, TypeError):
            data = {}
        events.append({"kind": kind, "ts": ts or "", "eid": eid or "", "data": data})
    return member_sidecar_declaration(events)


def load_frozen_sidecar(
    catalog_dir: Path | None,
    *,
    sidecar_sha256: str = "",
    run_id: str = "",
    db=None,
) -> Sidecar | None:
    """Load a frozen Sidecar from catalog snapshots, the run's events or the sidecar cache.

    A copy stored under a recorded sha256 is used only if its bytes still hash to it.
    """
    if catalog_dir is not None and sidecar_sha256:
        try:
            found = _parse_if_sha(sidecar_snapshot_path(catalog_dir, sidecar_sha256), sidecar_sha256)
            if found is not None:
                return found
        except (OSError, ValueError, SidecarError) as e:
            logger.debug("Frozen sha256 snapshot unreadable for %s: %s", sidecar_sha256, e)

    if catalog_dir is not None and run_id:
        try:
            run_snap = run_sidecar_snapshot_path(catalog_dir, run_id)
            if run_snap.is_file():
                payload = json.loads(run_snap.read_text())
                snap_sha = payload.get("sidecar_sha256") or ""
                # A record for other bytes than the run's own is not the run's declaration.
                if not sidecar_sha256 or snap_sha == sidecar_sha256:
                    if snap_sha:
                        toml_snap = sidecar_snapshot_path(catalog_dir, snap_sha)
                        found = _parse_if_sha(toml_snap, snap_sha)
                        if found is not None:
                            return found
                    decl = payload.get("declaration")
                    if isinstance(decl, dict) and decl:
                        return Sidecar.from_declaration(decl)
        except (OSError, ValueError, json.JSONDecodeError, SidecarError) as e:
            logger.debug("Frozen per-run snapshot unreadable for %s: %s", run_id, e)

    decl = _event_sidecar_declaration(db, run_id)
    if decl:
        try:
            return Sidecar.from_declaration(decl)
        except SidecarError as e:
            logger.debug("Frozen event declaration unreadable for %s: %s", run_id, e)

    if sidecar_sha256:
        # ``bth run`` caches the bytes it ran with here.
        cache = Path.home() / ".bth" / "sidecar-cache"
        for cached in (cache / sidecar_sha256[:2], cache):
            try:
                found = _parse_if_sha(cached / f"{sidecar_sha256}.bth.toml", sidecar_sha256)
            except (OSError, SidecarError) as e:
                logger.debug("Cached sidecar unreadable for %s: %s", sidecar_sha256, e)
                continue
            if found is not None:
                return found
    return None


# Parsed sidecars by file identity: a big campaign reads and hashes one file once, not per run.
_PARSED_BY_FILE: dict[tuple, Sidecar] = {}


def _file_key(path: Path) -> tuple:
    st = path.stat()
    return (str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _parse_once(path: Path) -> Sidecar:
    key = _file_key(path)
    found = _PARSED_BY_FILE.get(key)
    if found is None:
        found = _PARSED_BY_FILE[key] = parse_sidecar(path)
    return found


_DIGEST_BY_FILE: dict[tuple, str] = {}


def _parse_if_sha(path: Path, sha256: str) -> Sidecar | None:
    """Parse ``path`` only if its bytes hash to ``sha256``; each file version is hashed once."""
    if not path.is_file():
        return None
    key = _file_key(path)
    digest = _DIGEST_BY_FILE.get(key)
    if digest is None:
        digest = _DIGEST_BY_FILE[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != sha256:
        return None
    found = _parse_once(path)
    return found if found.source_sha256 == sha256 else None


def changed_file_refuses(path: str | Path, label: str) -> bool:
    """Whether a sidecar changed since a run marks ``label`` as not supporting.

    For a run whose own declaration is lost. It can only make the verdict stricter: the label
    rules know nothing of ``is_residual`` or ``negative_outcome``. Never a reason to support.
    """
    try:
        current = _parse_once(Path(path))
    except (OSError, SidecarError):
        return False
    spec = current.outcomes.get(label)
    controls = current.controls
    return bool(spec is not None and spec.is_residual) or (
        controls is not None and label in (controls.negative_outcome or ())
    )


_WARNED_UNAVAILABLE: set[tuple[str, str]] = set()


def warn_declaration_unavailable(run_id: str, catalog_dir: Path | None = None) -> None:
    """Say, once per run, that the run cannot be judged by the declaration it ran with."""
    key = (str(catalog_dir or ""), run_id)
    if run_id and key not in _WARNED_UNAVAILABLE:
        _WARNED_UNAVAILABLE.add(key)
        print(
            f"warning: run {run_id[:8]}: the sidecar declaration recorded for it is not available",
            file=sys.stderr,
        )


def resolve_sidecar_for_run(
    sidecar_path: str | Path | None,
    *,
    catalog_dir: Path | None = None,
    sidecar_sha256: str = "",
    run_id: str = "",
    db=None,
    warn: bool = True,
) -> Sidecar | None:
    """The sidecar a stored run ran with.

    The file at ``sidecar_path`` is used only while its sha256 is the recorded one; otherwise a
    frozen copy is used. With no frozen copy the result is None, never the changed file. A run
    that recorded no sha256 is read from the file as it is now, with a warning. Raises
    `SidecarError` for a malformed file of such a run only.
    """
    path_obj = Path(sidecar_path) if sidecar_path else None
    live = path_obj is not None and path_obj.is_file()
    if not sidecar_sha256:
        if warn and sidecar_path:
            warn_declaration_unavailable(run_id, catalog_dir)
        if path_obj is not None and live:
            sidecar = parse_sidecar(path_obj)
            if catalog_dir is not None:
                snapshot_sidecar_file(path_obj, catalog_dir, run_id=run_id)
            return sidecar
        return load_frozen_sidecar(catalog_dir, run_id=run_id, db=db)

    if path_obj is not None and live:
        try:
            sidecar = _parse_if_sha(path_obj, sidecar_sha256)
        except (OSError, SidecarError) as e:
            logger.debug("Sidecar %s unreadable since run %s: %s", path_obj, run_id, e)
            sidecar = None
        if sidecar is not None:
            if catalog_dir is not None:
                if sidecar_snapshot_path(catalog_dir, sidecar_sha256).is_file():
                    snapshot_sidecar_declaration(
                        sidecar, catalog_dir, run_id=run_id, sha256=sidecar_sha256
                    )
                else:
                    snapshot_sidecar_file(
                        path_obj, catalog_dir, sha256=sidecar_sha256, run_id=run_id
                    )
            return sidecar
    frozen = load_frozen_sidecar(
        catalog_dir, sidecar_sha256=sidecar_sha256, run_id=run_id, db=db
    )
    if frozen is None and warn:
        warn_declaration_unavailable(run_id, catalog_dir)
    return frozen


def is_in_enforced_dir(script_path: Path) -> bool:
    """Return True if script is inside an enforced directory.

    Enforced = a directory name in the built-in ``ENFORCED_DIRS`` (checked first, so a broken project config never
    affects those), or one the project adds in ``.bth.toml``::

        [enforcement]
        dirs = ["scripts/method", "release"]

    An entry without ``/`` is a directory NAME matched at any depth below the project root; an entry with ``/`` is a
    project-root-relative PREFIX (``scripts/method`` does not match ``scripts/methodology``). Additive only. Raises
    :class:`bathos.config.EnforcementConfigError` if the project's ``[enforcement]`` block is invalid -- a typo must not
    silently leave the gate off (protamer debt #1960 / bathos #2210: the gate is fail-open for any directory not named).
    """
    if any(part in ENFORCED_DIRS for part in script_path.parts):
        return True
    from bathos.config import load_enforcement

    names, prefixes, root = load_enforcement(script_path)
    if root is None or not (names or prefixes):
        return False
    # `root` is an ancestor of the script by construction (the config is found by walking up from its path).
    rel = Path(os.path.abspath(script_path)).relative_to(root)
    directories = rel.parts[:-1]  # the file name itself is never a directory match
    if any(part in names for part in directories):
        return True
    return any(directories[: len(p)] == p for p in prefixes)


def evaluate_adversarial_check(sidecar: Sidecar, outcome_label: str, result: dict) -> str | None:
    """Evaluate the selected branch's `adversarial_check`. Returns "passed" | "fired" | None.

    **Polarity — the check is a stricter bar, so it FIRES when it evaluates FALSE.**

    `adversarial_check` is an *additional* condition the outcome must also clear, not the
    negation of `condition`. The ADR (`260526_adversarial-check-policy.md`) defines it as a
    condition that "would flip the outcome if the hypothesis were wrong", and the spec's own
    example is a strengthened conjunct — `condition = "temp_std < 5"` paired with
    `adversarial_check = "temp_std < 5 AND n_steps >= 10000 AND dt_fs <= 0.5"`. A wrong
    hypothesis fails the stricter bar; that failure is the check *catching* something, which
    is what "fired" means here.

    The problem it exists to solve (ADR Context) is an agent pre-registering "a weak
    confirmatory test that never genuinely stresses the claim". The remedy for a weak test is
    a stronger one, so a check that merely negates `condition` is a contradiction that would
    fire on every single run of that branch — `linter.check_adversarial_checks` flags that
    shape via the distinct-column heuristic.

    Returns None (not "passed") when there is nothing to evaluate — no branch selected, no
    check declared, or no result data. Absent must stay distinguishable from cleared.

    A malformed check returns None rather than raising: it is an advisory signal, and a bad
    SQL fragment must not fail a run whose outcome already evaluated successfully. It is not
    silent, though: use evaluate_adversarial_check_detailed to get the error text.
    """
    status, _error = evaluate_adversarial_check_detailed(sidecar, outcome_label, result)
    return status


def evaluate_adversarial_check_detailed(
    sidecar: Sidecar, outcome_label: str, result: dict
) -> tuple[str | None, str]:
    """Same as evaluate_adversarial_check, but also returns why evaluation failed.

    Returns (status, error): status is "passed" | "fired" | None, and error is the SQL error text
    when a declared check could not be evaluated (status None), or "" otherwise. The error lets
    the runner record the failure in outcome_error_reason instead of dropping it silently.
    """
    if (
        not outcome_label
        or outcome_label in ("error", "unknown", "invalid_measurement", "invariant_fail")
        or not result
    ):
        return None, ""
    spec = sidecar.outcomes.get(outcome_label)
    check = getattr(spec, "adversarial_check", None) if spec else None
    if not check:
        return None, ""

    try:
        value = _condition_value(check, result, result_schema=sidecar.result_schema)
    except Exception as e:
        return None, str(e)
    if value is None:
        return None, ""
    return ("passed" if value else "fired"), ""


def evaluate_stage_outcomes(sidecar: Sidecar, result: dict) -> tuple[dict[str, str], str | None]:
    """Evaluate `[stages.<name>.outcomes.*]` before top-level `[outcomes.*]` (#7096 P2).

    Returns ``(stage_outcomes, blocking_failed_stage)`` where ``blocking_failed_stage`` is the
    first stage whose outcome evaluated to ``"fail"`` (unless stage recovery is permitted).
    """
    if not sidecar.stages or not result:
        return {}, None
    stage_outcomes: dict[str, str] = {}
    first_failed_stage: str | None = None
    blocking_failed_stage: str | None = None
    stages_payload = result.get("stages") if isinstance(result.get("stages"), dict) else {}
    con = duckdb.connect(":memory:")
    try:
        for st_name, st_spec in sidecar.stages.items():
            if not st_spec.outcomes:
                continue
            st_sub = stages_payload.get(st_name) if isinstance(stages_payload, dict) else None
            st_data = {**result, **st_sub} if isinstance(st_sub, dict) else result
            st_schema = st_spec.result_schema or sidecar.result_schema
            matched = "unknown"
            for label, spec in st_spec.outcomes.items():
                try:
                    value = _condition_value(
                        spec.condition, st_data, con=con, result_schema=st_schema
                    )
                    if value:
                        matched = label
                        break
                except Exception as e:
                    raise SidecarError(
                        f"Failed to evaluate stage {st_name!r} outcome '{label}': {e}"
                    ) from e
            stage_outcomes[st_name] = matched
            if matched == "fail":
                if first_failed_stage is None:
                    first_failed_stage = st_name
                if (
                    not st_spec.allow_stage_fail
                    and not sidecar.allow_stage_fail
                    and blocking_failed_stage is None
                ):
                    blocking_failed_stage = st_name
    finally:
        con.close()
    return stage_outcomes, (
        blocking_failed_stage if blocking_failed_stage is not None else first_failed_stage
    )


def evaluate_outcome(sidecar: Sidecar, result: dict) -> str:
    """Evaluate `[stages.<name>.outcomes]` then top-level `[outcomes]`; return matching label or 'unknown'.

    Nested dict fields are addressable with dotted struct access (`a.b`); see _condition_value.

    Raises SidecarError if a SQL condition is malformed.
    """
    if sidecar.stages and result:
        stage_outcomes, failed_stage = evaluate_stage_outcomes(sidecar, result)
        if (
            failed_stage is not None
            and not sidecar.allow_stage_fail
            and not sidecar.stages[failed_stage].allow_stage_fail
        ):
            return "fail"
        if not sidecar.outcomes and stage_outcomes:
            return "fail" if failed_stage is not None else "pass"

    if not sidecar.outcomes or not result:
        return "unknown"

    con = duckdb.connect(":memory:")
    try:
        for label, spec in sidecar.outcomes.items():
            try:
                value = _condition_value(
                    spec.condition, result, con=con, result_schema=sidecar.result_schema
                )
                if value:
                    return label
            except Exception as e:
                raise SidecarError(f"Failed to evaluate outcome '{label}': {e}") from e
        return "unknown"
    finally:
        con.close()


def _evaluate_assertion_map(
    assertions: dict[str, InvariantSpec],
    result: dict,
    *,
    result_schema: dict[str, Any] | None = None,
) -> list[str]:
    """Return names of all assertions whose condition evaluated False, NULL, or raised."""
    if not assertions:
        return []
    if not result:
        return list(assertions.keys())

    violations: list[str] = []
    con = duckdb.connect(":memory:")
    try:
        for name, spec in assertions.items():
            try:
                value = _condition_value(
                    spec.condition, result, con=con, result_schema=result_schema
                )
                if not value:
                    violations.append(name)
            except Exception as e:
                logger.debug(f"Assertion {name!r} ({spec.condition!r}) failed to evaluate: {e}")
                violations.append(name)
    finally:
        con.close()
    return violations


def evaluate_invariants(sidecar: Sidecar, result: dict) -> list[str]:
    """Return the list of `[invariants.*]` names whose condition evaluated False (or raised).

    Empty list means all declared invariants held (or none were declared).
    """
    return _evaluate_assertion_map(sidecar.invariants, result, result_schema=sidecar.result_schema)


def evaluate_sanity_assertions(sanity: SanityBlock, result: dict) -> list[str]:
    """Return the list of `[sanity.assertions.*]` names whose condition evaluated False (or raised)."""
    return _evaluate_assertion_map(sanity.assertions, result)
