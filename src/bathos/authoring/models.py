"""Structured payloads for authored bathos documents.

These models are the *authoring* surface: what an agent supplies over MCP or the CLI
instead of hand-writing TOML. They are deliberately NOT a second copy of the reader's
dataclasses -- ``bathos.claim.ClaimFile`` and ``bathos.sidecar.Sidecar`` remain the
read path. A payload is rendered to canonical TOML, re-parsed by those same readers,
and validated by the existing validators before anything is written.

Two configuration choices are load-bearing and pinned by ``tests/test_authoring_probe.py``:

* ``extra="allow"`` rather than ``extra="forbid"``. Under FastMCP, ``forbid`` raises
  inside the transport's own coercion -- before the wrapped function -- so bathos's
  ``@traced_tool`` never sees it and the ``ok``/``error_code``/``error``/
  ``resolution_hint`` envelope is bypassed. With ``allow``, unknown keys survive into
  ``model_extra`` and :func:`unknown_keys` reports them, so a typo is refused through
  the ordinary envelope with the offending key named. (``TypedDict`` was rejected
  outright: it drops unknown keys silently, which is the exact failure this layer
  exists to eliminate.)

* Sub-blocks are FLATTENED with prefixed keys -- ``reference_parity_paper`` rather than
  a nested ``reference_parity`` object. Deeply nested tool schemas are a known failure
  mode for tool-calling models; flattening holds the published schema at depth 2. The
  renderer restores the real TOML nesting, so the agent never sees it.

This module must not import from ``bathos`` -- it is written to be liftable into
cisternal later, following the ``bathos.git_pin`` precedent. Enforced by
``tests/test_authoring_isolation.py``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# Stage names bathos recognises. A value outside this set is currently coerced to
# "exploration" with only a log warning on the read path; on the write path it is a
# hard error, which is the whole point of authoring through a model.
CANONICAL_STAGES = ("exploration", "calibration", "validation", "ablation", "production")

StageName = Literal["exploration", "calibration", "validation", "ablation", "production"]

# Closed vocabularies enforced by literal string comparison downstream: obligation
# triggering keys on the exact token "supports", so a plausible synonym is a real error.
LiteratureDisposition = Literal["supports", "contradicts", "scope-differs"]
ImplementationDisposition = Literal["matches", "diverges", "not-applicable"]


class _Payload(BaseModel):
    """Base: permissive coercion, with unknown keys retained for explicit refusal."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)


def unknown_keys(payload: BaseModel, _path: str = "") -> list[str]:
    """Every unknown key in *payload*, recursively, as dotted paths.

    ``extra="allow"`` keeps typos rather than dropping them; this is what turns that
    retention into a refusal the caller can act on. Returns dotted paths such as
    ``hypotheses[0].labl`` so the error names exactly what to fix.
    """
    found: list[str] = []
    prefix = f"{_path}." if _path else ""

    for key in payload.model_extra or {}:
        found.append(f"{prefix}{key}")

    for name, _field in type(payload).model_fields.items():
        value = getattr(payload, name, None)
        if isinstance(value, BaseModel):
            found.extend(unknown_keys(value, f"{prefix}{name}"))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, BaseModel):
                    found.extend(unknown_keys(item, f"{prefix}{name}[{i}]"))

    return found


# ---------------------------------------------------------------------------
# Claim payloads
# ---------------------------------------------------------------------------


class HypothesisPayload(_Payload):
    """One entry of the top-level ``[[hypotheses]]`` array."""

    id: Annotated[str, Field(min_length=1, description="Stable id, e.g. H_information_symmetry")]
    label: Annotated[str, Field(min_length=1, description="What this hypothesis asserts")]
    predicted_signature: str | None = Field(
        default=None, description="The observable pattern this hypothesis predicts"
    )


class AssumptionPayload(_Payload):
    """One entry of the top-level ``[[assumptions]]`` array."""

    id: Annotated[str, Field(min_length=1, description="Stable id, e.g. A_stationarity")]
    label: Annotated[str, Field(min_length=1, description="What is being assumed")]


class ConfoundPayload(_Payload):
    """One entry of the top-level ``[[confounds]]`` array.

    ``[confounds.reference_parity]`` and ``[confounds.synthetic_recovery]`` are flattened
    into prefixed fields here and re-nested by the renderer.

    ``parity_run_id`` is deliberately absent: it is not author-supplied, it is bound
    later by ``bth campaign attest-parity`` once a literature-parity run exists. Keeping it
    off the authoring surface removes a whole class of "already set or TOML format
    mismatch" errors at source.
    """

    id: Annotated[str, Field(min_length=1, description="Stable id, e.g. C_topology_coupling")]
    label: Annotated[str, Field(min_length=1, description="What this confound would explain")]

    reference_parity_paper: str | None = Field(
        default=None, description="Published work this baseline reproduces"
    )
    reference_parity_metric: str | None = Field(
        default=None, description="Metric key compared against the published value"
    )
    reference_parity_value: float | None = Field(
        default=None, description="The published value being matched"
    )
    reference_parity_equivalence_bound: float | None = Field(
        default=None, description="Tolerance within which the reimplementation counts as parity"
    )
    reference_parity_regime: dict[str, bool | str | int | float | list[str]] | None = Field(
        default=None,
        description=(
            "Optional regime requirements for [confounds.reference_parity.regime] "
            "(e.g. multichain, scored_scope, decoding_order, device)"
        ),
    )

    synthetic_recovery_gate_name: str | None = Field(
        default=None, description="Name of the known-answer invariant test proving soundness"
    )
    synthetic_recovery_guards: list[str] = Field(
        default_factory=list,
        description="Source paths whose change invalidates a recorded green stamp",
    )

    @property
    def has_reference_parity(self) -> bool:
        return any(
            v is not None
            for v in (
                self.reference_parity_paper,
                self.reference_parity_metric,
                self.reference_parity_value,
                self.reference_parity_equivalence_bound,
                self.reference_parity_regime,
            )
        )

    @property
    def has_synthetic_recovery(self) -> bool:
        return bool(self.synthetic_recovery_gate_name or self.synthetic_recovery_guards)


class DiscriminabilityPayload(_Payload):
    """One row of ``[[claim.discriminability]]``: a hypothesis pair and its planned run."""

    hypothesis_a: Annotated[str, Field(min_length=1)]
    hypothesis_b: Annotated[str, Field(min_length=1)]
    planned_run_label: Annotated[str, Field(min_length=1)]
    predicted_outcome: Annotated[
        str,
        Field(min_length=1, description='Outcome label this pair predicts, or "??" if unassigned'),
    ]


class UnionGateClausePayload(_Payload):
    """One clause of ``[[claim.union_gate.clauses]]``."""

    id: Annotated[str, Field(min_length=1, description="Clause id, e.g. C_main")]
    description: Annotated[str, Field(min_length=1, description="What this clause discriminates")]
    hypothesis_ids: list[str] = Field(
        default_factory=list, description="Hypothesis ids this clause adjudicates"
    )
    positive_control: bool | None = Field(
        default=None,
        description=(
            "True when this clause is proven by a [differential] pre-flight run. Required "
            "somewhere in the gate when kill_condition_satisfiable_by_null is true (AC-23)."
        ),
    )


class ClaimPayload(_Payload):
    """A complete claim document, as an agent supplies it.

    Mirrors ``bathos.claim.ClaimFile``. Note the nesting asymmetry it must reproduce:
    ``hypotheses``/``assumptions``/``confounds`` are TOP-level arrays, while
    ``discriminability`` and ``union_gate.clauses`` live under ``[claim]``.
    """

    headline: Annotated[str, Field(min_length=1, description="The claim in one sentence")]
    kill_condition: Annotated[
        str, Field(min_length=1, description="The observation that would falsify the claim")
    ]
    kill_condition_satisfiable_by_null: bool = Field(
        description=(
            "Whether a null/misspecified model could satisfy the kill condition. Required "
            "(AC-23): if true, the union gate must carry a positive_control clause."
        )
    )
    regime: str | None = Field(default=None, description="Regime this claim is scoped to")

    hypotheses: list[HypothesisPayload] = Field(default_factory=list)
    assumptions: list[AssumptionPayload] = Field(default_factory=list)
    confounds: list[ConfoundPayload] = Field(default_factory=list)
    discriminability: list[DiscriminabilityPayload] = Field(default_factory=list)
    union_gate_clauses: list[UnionGateClausePayload] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Verdict & Addendum payloads (#3352, #3354)
# ---------------------------------------------------------------------------

ClosureStrength = Literal["mechanism", "testbed", "instrument-caveated"]
SyntheticOrReal = Literal["synthetic", "real", "both"]
VerdictKind = Literal["positive", "negative", "neutral", "inconclusive"]
FailureClass = Literal[
    "objective_limited",
    "support_or_constraint_limited",
    "gradient_absent",
    "landscape_limited",
    "instrument_or_fitter",
    "undetermined",
]


class VerdictPayload(_Payload):
    """A structured verdict document (`# Schema: bathos-verdict-v1.0`).

    ``[scope]`` axes are flattened with ``scope_`` prefixes to keep JSON schema depth <= 2.
    """

    schema_version: str = Field(default="1.0", description="Structured verdict schema version ('1.0')")
    id: str | None = Field(default=None, description="Stable verdict id")
    title: str | None = Field(default=None, description="One-line summary of the verdict")
    outcome: Annotated[str, Field(min_length=1, description="Explicit verdict outcome label")]
    verdict_kind: VerdictKind | None = Field(
        default=None, description="Optional explicit polarity ('positive'|'negative'|'neutral'|'inconclusive')"
    )
    locked: bool = Field(default=False, description="True once verdict is locked as a citable record")

    scope_n: int | str | list[int | str] | None = Field(
        default=None, description="[scope] sample size / entity count (int, str, or list; never bool)"
    )
    scope_L: int | str | list[int | str] | None = Field(
        default=None, description="[scope] sequence/horizon length (int, str, or list; never bool)"
    )
    scope_model: str | None = Field(default=None, description="[scope] model or family covered")
    scope_regime: str | None = Field(default=None, description="[scope] parameter or data regime")
    scope_synthetic_or_real: SyntheticOrReal | None = Field(
        default=None, description="[scope] data origin: 'synthetic', 'real', or 'both'"
    )

    mechanism: str | None = Field(
        default=None, description="Mechanistic/bottleneck explanation (required for closure_strength='mechanism')"
    )
    closure_strength: ClosureStrength | None = Field(
        default=None, description="Closure scope tier ('mechanism'|'testbed'|'instrument-caveated')"
    )
    reopen_condition: str | None = Field(
        default=None, description="Falsifiable condition under which this verdict should be reopened"
    )
    variables_never_varied: list[str] = Field(
        default_factory=list,
        description="Axes held constant across the verdict scope (use 'none — <reason>' if none)",
    )
    failure_class: FailureClass | None = Field(
        default=None,
        description="6-value negative-outcome failure taxonomy (#3354)",
    )
    establishing_control: str | None = Field(
        default=None,
        description="Control arm / diagnostic run ref establishing failure_class (optional if undetermined)",
    )
    run_ids: list[str] = Field(default_factory=list, description="Linked catalog run IDs")
    campaign_ids: list[str] = Field(default_factory=list, description="Linked campaign IDs")
    avenue_ids: list[str] = Field(default_factory=list, description="Linked closure-register avenue IDs")


class AddendumPayload(_Payload):
    """An addendum document (`[addendum]`) amending or retracting claims in a parent verdict/doc."""

    amends: Annotated[
        str, Field(min_length=1, description="Target parent verdict path, verdict_id, finding_id, or slug")
    ]
    supersedes: bool = Field(
        default=False, description="True if the addendum retracts the parent verdict as a whole"
    )
    supersedes_claim: str | list[str] = Field(
        default_factory=list,
        description="Specific claim(s) in the parent verdict retracted by this addendum",
    )
    reason: Annotated[
        str, Field(min_length=1, description="Evidence-backed reason for the amendment or retraction")
    ]
    addendum_date: str | None = Field(default=None, description="ISO date YYYY-MM-DD")
    sprint_id: str | None = Field(default=None, description="Sprint or campaign identifier")
    evidence_runs: list[str] = Field(
        default_factory=list, description="Run IDs supporting this addendum"
    )


# ---------------------------------------------------------------------------
# Escalation Packet payload (#3097)
# ---------------------------------------------------------------------------


class EscalationOptionPayload(_Payload):
    """One decision option in ``[[options]]`` of a structured escalation packet."""

    id: Annotated[str, Field(min_length=1, description="Stable option identifier (e.g. opt_pivot)")]
    label: Annotated[str, Field(min_length=1, description="Short human-readable option label")]
    description: Annotated[str, Field(min_length=1, description="Concrete action this option takes")]


class EscalationPacketPayload(_Payload):
    """Structured human/chair escalation packet (`# Schema: bathos-escalation-packet-v1.0`).

    ``[blocked_scope]`` fields are flattened with ``blocked_scope_`` prefixes so the
    JSON schema stays at depth <= 2.
    """

    schema_version: str = Field(
        default="1.0", description="Escalation packet schema version ('1.0')"
    )
    id: Annotated[
        str,
        Field(min_length=1, description="Packet slug matching ^[a-z0-9][a-z0-9_-]{1,79}$"),
    ]
    campaign_id: str = Field(default="", description="Associated campaign ID (optional)")
    run_ids: list[str] = Field(default_factory=list, description="Linked run IDs")
    stepback_escalation_id: str = Field(
        default="", description="Optional linked step-back EscalationRecord ID"
    )
    decision_question: Annotated[
        str, Field(min_length=1, description="Concrete decision requiring human/chair ruling")
    ]
    what_was_tried: list[str] = Field(
        default_factory=list, description="Concrete diagnostic/experimental steps already attempted"
    )
    evidence_paths: list[str] = Field(
        default_factory=list, description="Paths/references to evidence supporting escalation"
    )
    options: list[EscalationOptionPayload] = Field(
        default_factory=list, description="At least 2 concrete decision options"
    )
    cost_per_option: dict[str, str] = Field(
        default_factory=dict,
        description="Quantified cost estimate per option id (e.g. '4 GPU-hours')",
    )
    recommendation: Annotated[
        str, Field(min_length=1, description="Recommended option id from options")
    ]
    recommendation_basis: Annotated[
        str, Field(min_length=1, description="Evidence-backed justification for recommendation")
    ]
    blocked_scope_description: Annotated[
        str, Field(min_length=1, description="Summary of what work is blocked pending resolution")
    ]
    blocked_scope_independent_work_note: str | None = Field(
        default=None, description="Why unrelated work outside blocked_scope remains safe to proceed"
    )
    blocked_scope_campaigns: list[str] = Field(
        default_factory=list, description="Blocked campaign IDs"
    )
    blocked_scope_stems: list[str] = Field(
        default_factory=list, description="Blocked script/sidecar stems"
    )
    blocked_scope_claims: list[str] = Field(
        default_factory=list, description="Blocked claim paths or IDs"
    )
    blocked_scope_hypotheses: list[str] = Field(
        default_factory=list, description="Blocked hypothesis IDs or statements"
    )
    blocked_scope_run_ids: list[str] = Field(
        default_factory=list, description="Blocked parent/lineage run IDs"
    )
    blocked_scope_paths: list[str] = Field(
        default_factory=list, description="Blocked script/file paths or globs"
    )
    created_by: str = Field(default="", description="Author or agent identifier")


# ---------------------------------------------------------------------------
# Parity declaration payload (#4147). Vocabularies are COPIED literals so this
# module stays free of bathos.parity.schema (tests/test_authoring_isolation.py).
# ---------------------------------------------------------------------------

ParityProng = Literal["reimplementation", "optimisation", "approximation"]
ParityLayerUnderTest = Literal["kernel", "module", "model", "pipeline", "api", "cli"]
ParityInstrumentation = Literal["instrumented", "black_box"]
ParityMode = Literal["confirmatory", "exploratory"]
ParityStrictness = Literal["inconclusive_blocks", "inconclusive_allowed"]
ParityDataTier = Literal["smoke", "toy", "production_shape"]
ParityPairing = Literal["fixture", "live"]
ParityPoolingRule = Literal["all_runs", "per_input"]
ParityKind = Literal[
    "bitwise",
    "within_tolerance",
    "distributional",
    "behavioural",
    "association",
    "approximate",
]
ParityToleranceBasis = Literal[
    "decomposition_floor",
    "published_precision",
    "analytic_bound",
    "owner_stated",
    "static_error_bound",
]
ParityReferenceRole = Literal["comparator", "specification"]
ParityReferenceKind = Literal[
    "upstream_live",
    "sealed_dump",
    "published_values",
    "experimental_data",
    "own_prior_version",
    "reference_implementation",
    "chained_record",
    "paper",
    "supplement",
    "documentation",
    "functional_spec",
]
ParityComponentKind = Literal[
    "system", "model", "module", "layer", "kernel", "stage", "function"
]
ParityRngStrategy = Literal[
    "deterministic", "injected_stream", "teacher_forced", "distributional_fallback"
]
ParityAssumptionStatus = Literal["probed", "unprobed"]
ParityAmendmentPhase = Literal["pre_results", "post_results"]
ParityInputClass = Literal["random", "bounded_random", "exemplar", "representative"]
ParityMultiplicity = Literal["holm", "none"]
ParityDistributionalProcedure = Literal["ci_within_margin", "tost"]
ParityCheckStatus = Literal["required", "supplementary"]
ParityCheckKind = Literal[
    "probe", "invariant", "adversarial_input", "component_split", "metric"
]
ParityMetricSource = Literal["builtin", "entry_point", "file_pinned"]
ParityMetricPoolingLayout = Literal["stack_axis0", "concat_axis0"]
ParityNcExpectCellsMode = Literal["exact", "subset"]
ParityNcDomainScope = Literal["agreeing_only", "all_planned"]


class ParityNegativeControlPayload(_Payload):
    """One negative-control row on a ``[[use]]`` (WP59 list form)."""

    id: str | None = Field(default=None, description="Optional control id")
    kind: str = Field(default="", description="Control kind, e.g. mutant")
    impl: str = Field(default="", description="Control implementation locator")
    expect: str = Field(default="", description="Expected outcome, e.g. fail")
    expect_cells: list[Any] = Field(default_factory=list)
    expect_cells_mode: ParityNcExpectCellsMode | None = Field(default=None)
    domain_scope: ParityNcDomainScope | None = Field(default=None)


class ParityReferencePayload(_Payload):
    """One ``[[reference]]`` row. ``identity`` stays a flat mapping of pin fields."""

    id: str = Field(default="", description="Reference id")
    role: ParityReferenceRole = Field(default="comparator")
    kind: ParityReferenceKind = Field(default="sealed_dump")
    identity: dict[str, Any] = Field(default_factory=dict)
    licence: str = Field(default="")
    in_house: bool | None = Field(default=None)
    use_restriction: str | None = Field(default=None)
    permitted_use_basis: str | None = Field(default=None)


class ParityUsePayload(_Payload):
    """One ``[[use]]`` row with metric and negative-control fields flattened."""

    id: str = Field(default="")
    purpose: str = Field(default="")
    output_type: str = Field(default="")
    quantity: str = Field(default="")
    parity_kind: ParityKind = Field(default="within_tolerance")
    metric_id: str = Field(default="")
    metric_impl: str = Field(default="")
    metric_sha256: str | None = Field(default=None)
    metric_source: ParityMetricSource | None = Field(default=None)
    metric_package: str | None = Field(default=None)
    metric_version: str | None = Field(default=None)
    metric_file: str | None = Field(default=None)
    metric_attr: str | None = Field(default=None)
    metric_entry_point: str | None = Field(default=None)
    metric_wheel_sha256: str | None = Field(default=None)
    metric_requires_scipy: bool | None = Field(default=None)
    metric_stochastic: bool | None = Field(default=None)
    metric_pooling_layout: ParityMetricPoolingLayout | None = Field(default=None)
    metric_kwargs: dict[str, Any] | None = Field(default=None)
    judgement_id: str = Field(default="")
    precedent_followed: list[str] = Field(default_factory=list)
    precedent_departure_reason: str = Field(default="")
    negative_control_id: str | None = Field(default=None)
    negative_control_kind: str | None = Field(default=None)
    negative_control_impl: str | None = Field(default=None)
    negative_control_expect: str | None = Field(default=None)
    negative_control_expect_cells: list[Any] = Field(default_factory=list)
    negative_control_expect_cells_mode: ParityNcExpectCellsMode | None = Field(default=None)
    negative_control_domain_scope: ParityNcDomainScope | None = Field(default=None)
    negative_controls: list[ParityNegativeControlPayload] = Field(default_factory=list)
    tolerance_id: str | None = Field(default=None)
    pairing_unit: str | None = Field(default=None)
    min_n: int | None = Field(default=None)
    interval: str | int | float | dict[str, Any] | None = Field(default=None)
    threshold: float | dict[str, Any] | None = Field(default=None)
    multiplicity: ParityMultiplicity | None = Field(default=None)
    delta: float | None = Field(default=None)
    independent_unit: str | None = Field(default=None)
    procedure: ParityDistributionalProcedure | None = Field(default=None)
    alpha: float | None = Field(default=None)
    decision_function: str | None = Field(default=None)
    quality_metric: str | None = Field(default=None)
    quality_budget: float | dict[str, Any] | None = Field(default=None)
    gained_quantity: str | None = Field(default=None)
    gained_measurement: str | None = Field(default=None)
    floor_multiple: float | None = Field(default=None)
    rejects_with: list[str | int] = Field(default_factory=list)
    precision_amplification: dict[str, Any] | None = Field(default=None)
    report_in_scope_refused: bool | None = Field(default=None)
    compare_refusal_codes: bool | None = Field(default=None)
    stochastic: bool | None = Field(default=None)
    tensor_dtypes: dict[str, Any] | None = Field(default=None)
    allow_higher_precision_cast: bool | None = Field(default=None)
    strict_tensor_keys: bool | None = Field(default=None)
    shape_exceptions: list[dict[str, Any]] = Field(default_factory=list)


class ParityTolerancePayload(_Payload):
    """One ``[[tolerance]]`` row."""

    id: str = Field(default="")
    dtype: str = Field(default="float32")
    applies_to: list[str] = Field(default_factory=list)
    atol: float | None = Field(default=None)
    rtol: float | None = Field(default=None)
    basis: ParityToleranceBasis = Field(default="owner_stated")
    judgement_id: str | None = Field(default=None)
    floor_multiple: float | None = Field(default=None)
    basis_evidence: dict[str, Any] | None = Field(default=None)


class ParityIncompatibilityPayload(_Payload):
    """Flattened ``[[cell_plan]].incompatibility`` block."""

    class_: str = Field(default="", alias="class")
    evidence: str = Field(default="")
    fallback_use: dict[str, Any] | str | None = Field(default=None)
    discrepancy_id: str | None = Field(default=None)
    behaviour: str | None = Field(default=None)
    known_from: dict[str, Any] | None = Field(default=None)

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True, populate_by_name=True)


class ParityCellPlanPayload(_Payload):
    """One ``[[cell_plan]]`` row."""

    use_id: str = Field(default="")
    component_id: str = Field(default="")
    knob_setting: dict[str, Any] = Field(default_factory=dict)
    axis_value: dict[str, Any] = Field(default_factory=dict)
    data_tier: ParityDataTier = Field(default="toy")
    pairing: ParityPairing = Field(default="fixture")
    pooling_rule: ParityPoolingRule = Field(default="all_runs")
    tolerance_id: str | None = Field(default=None)
    corpus_sha256: str | None = Field(default=None)
    exploratory: bool | None = Field(default=None)
    incompatibility: ParityIncompatibilityPayload | None = Field(default=None)
    input_class: ParityInputClass | None = Field(default=None)
    input_assertion: dict[str, Any] | None = Field(default=None)
    reference_members: dict[str, str] | None = Field(default=None)
    discrepancy_id: str | None = Field(default=None)
    discrepancy_ids: list[str] = Field(default_factory=list)
    report_in_scope_refused: bool | None = Field(default=None)
    compare_refusal_codes: bool | None = Field(default=None)


class ParityComponentPayload(_Payload):
    """One ``[[component]]`` row."""

    id: str = Field(default="")
    parent: str = Field(default="")
    kind: ParityComponentKind = Field(default="model")
    order: int = Field(default=0)
    seam: dict[str, Any] | str = Field(default="")
    reference_seam: dict[str, Any] | str | None = Field(default=None)
    track_node_graph: bool | None = Field(default=None)
    precision_partition: dict[str, Any] | None = Field(default=None)
    precision_qualification: dict[str, Any] | None = Field(default=None)


class ParityAssumptionPayload(_Payload):
    """One ``[[assumption]]`` row."""

    id: str = Field(default="")
    text: str = Field(default="")
    load_bearing: bool = Field(default=False)
    status: ParityAssumptionStatus = Field(default="unprobed")
    probe: str | None = Field(default=None)
    evidence: str | None = Field(default=None)


class ParityWaiverPayload(_Payload):
    """One ``[[waiver]]`` row."""

    cell_selector: str = Field(default="")
    reason_code: str = Field(default="")
    reason_text: str = Field(default="")
    judgement_id: str = Field(default="")
    alias_map_sha256: str | None = Field(default=None)
    alias_ref: str | None = Field(default=None)


class ParitySharedStagePayload(_Payload):
    """One ``[[shared_stage]]`` row."""

    id: str = Field(default="")
    name: str = Field(default="")
    library: str = Field(default="")
    version: str = Field(default="")
    produces: str = Field(default="")


class ParityCheckPayload(_Payload):
    """One ``[[check]]`` row."""

    id: str = Field(default="")
    status: ParityCheckStatus = Field(default="required")
    kind: ParityCheckKind = Field(default="probe")
    impl: str = Field(default="")
    targets: list[str] = Field(default_factory=list)
    positive_control: dict[str, Any] | None = Field(default=None)
    negative_control: dict[str, Any] | None = Field(default=None)
    proposed_by: str | None = Field(default=None)


class ParityDeclarationPayload(_Payload):
    """A complete parity declaration as an agent supplies it.

    Top-level tables are flattened with ``parity_``, ``implementation_``,
    ``registry_``, ``environment_``, ``rng_``, and ``provenance_`` prefixes so the
    published schema stays at depth <= 2. Nested list rows stay one level deep.
    """

    parity_schema_version: str = Field(default="1.0.0")
    parity_record_id: str = Field(default="")
    parity_prong: ParityProng = Field(default="reimplementation")
    parity_layer_under_test: ParityLayerUnderTest = Field(default="model")
    parity_instrumentation: ParityInstrumentation = Field(default="instrumented")
    parity_mode: ParityMode = Field(default="confirmatory")
    parity_strictness: ParityStrictness = Field(default="inconclusive_blocks")
    parity_prior_runs: list[str] = Field(default_factory=list)
    parity_control: bool = Field(default=False)
    parity_badge_min_tier: ParityDataTier = Field(default="toy")
    parity_supersedes: str | None = Field(default=None)
    parity_store: str | None = Field(default=None)
    top_level_parity_store: str | None = Field(default=None)

    implementation_name: str = Field(default="")
    implementation_repo: str = Field(default="")
    implementation_licence: str = Field(default="")
    implementation_paths: list[str] = Field(default_factory=list)
    implementation_third_party: bool = Field(default=False)
    implementation_loads_trained_parameters: bool | None = Field(default=None)
    implementation_weights: dict[str, Any] | None = Field(default=None)

    registry_id: str = Field(default="")
    registry_drift_status_max_age_days: int = Field(default=30)
    registry_alias_map_sha256: str | None = Field(default=None)

    environment_pool_critical: list[str] = Field(default_factory=list)
    environment_frameworks_ours: list[str] = Field(default_factory=list)
    environment_frameworks_reference: list[str] = Field(default_factory=list)

    references: list[ParityReferencePayload] = Field(default_factory=list)
    uses: list[ParityUsePayload] = Field(default_factory=list)
    tolerances: list[ParityTolerancePayload] = Field(default_factory=list)
    cell_plan: list[ParityCellPlanPayload] = Field(default_factory=list)
    components: list[ParityComponentPayload] = Field(default_factory=list)
    assumptions: list[ParityAssumptionPayload] = Field(default_factory=list)
    waivers: list[ParityWaiverPayload] = Field(default_factory=list)
    shared_stages: list[ParitySharedStagePayload] = Field(default_factory=list)
    checks: list[ParityCheckPayload] = Field(default_factory=list)

    reference_set_authoritative: str | None = Field(default=None)
    reference_set_authority_judgement: str | None = Field(default=None)
    reference_settings: dict[str, Any] | None = Field(default=None)

    amendment_phase: ParityAmendmentPhase | None = Field(default=None)
    amendment_reason: str | None = Field(default=None)
    amendment_judgement_id: str | None = Field(default=None)
    amendment_derived_from_observation: str | None = Field(default=None)

    holdout_pool: str | list[str] | None = Field(default=None)
    holdout_permutation: str | int | None = Field(default=None)
    holdout_floor: float | int | None = Field(default=None)

    rng_strategy: ParityRngStrategy | None = Field(default=None)
    rng_transform: str | None = Field(default=None)
    rng_uses: dict[str, Any] | list[str] = Field(default_factory=dict)
    rng_draw_sites: list[dict[str, Any]] = Field(default_factory=list)
    rng_scheme_mapping: list[dict[str, Any]] = Field(default_factory=list)
    rng_stream_bundle_sha256: str | None = Field(default=None)
    rng_judgement_id: str | None = Field(default=None)
    rng_per_use: dict[str, Any] = Field(default_factory=dict)

    provenance_level_claimed: str | None = Field(default=None)
    provenance_spec_sha256: str | list[str] | None = Field(default=None)
    provenance_spec_author: str | None = Field(default=None)
    provenance_implementer_sessions: list[str] = Field(default_factory=list)
    provenance_deny_policy_sha256: str | None = Field(default=None)
    provenance_verifier_only_toml_path: str | None = Field(default=None)
    provenance_verifier_only_toml_sha256: str | None = Field(default=None)
    provenance_modules: dict[str, Any] | list[dict[str, Any]] | None = Field(default=None)
    provenance_judgement_id: str | None = Field(default=None)
    provenance_verifier_sessions: list[str] = Field(default_factory=list)
    provenance_live_reference: dict[str, Any] | None = Field(default=None)

    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    alias_map: list[dict[str, Any]] | dict[str, Any] | None = Field(default=None)
