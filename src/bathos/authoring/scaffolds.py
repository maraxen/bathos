"""Placeholder payloads for freshly scaffolded documents.

This is bathos policy -- which fields a new claim prompts for, and the wording of those
prompts -- expressed as a payload rather than as a template string. It imports only
:mod:`bathos.authoring.models`, so the generic render/model layer stays liftable.

The ``REQUIRED:`` / ``Optional:`` prefixes are load-bearing: ``_PLACEHOLDER_LABEL_RE`` in
``bathos.claim`` matches on ``REQUIRED:`` to tell an unfilled scaffold apart from a real
label, and the scaffold round-trip test treats them as the expected validation gaps.
"""

from __future__ import annotations

from bathos.authoring.models import (
    AddendumPayload,
    AssumptionPayload,
    ClaimPayload,
    ConfoundPayload,
    DiscriminabilityPayload,
    EscalationOptionPayload,
    EscalationPacketPayload,
    HypothesisPayload,
    UnionGateClausePayload,
    VerdictPayload,
)

PRIMARY_HYPOTHESIS_ID = "H_information_symmetry"
NULL_HYPOTHESIS_ID = "H_null_misspec"


def scaffold_claim_payload() -> ClaimPayload:
    """The placeholder claim a fresh ``bth claim scaffold`` writes.

    Two hypotheses (a primary and a null/misspecification alternative) because
    ``validate_claim`` requires at least two, and requires one whose id names ``null``
    or ``misspec``. Two confounds because the two confound sub-blocks --
    ``reference_parity`` and ``synthetic_recovery`` -- are independent concerns and a
    single example carrying both would misrepresent how they are used.
    """
    return ClaimPayload(
        headline="REQUIRED: One-sentence summary of what this campaign tests",
        kill_condition=(
            "REQUIRED: Under what conditions would the result contradict the hypothesis?"
        ),
        kill_condition_satisfiable_by_null=False,
        regime="Optional: Parameter ranges or conditions claimed to be covered",
        hypotheses=[
            HypothesisPayload(
                id=PRIMARY_HYPOTHESIS_ID,
                label="REQUIRED: Descriptive label for primary hypothesis",
                predicted_signature="Optional: Expected metric fingerprint",
            ),
            HypothesisPayload(
                id=NULL_HYPOTHESIS_ID,
                label="REQUIRED: Null or misspecification hypothesis",
                predicted_signature=(
                    "Optional: Expected metric fingerprint if null hypothesis is true"
                ),
            ),
        ],
        assumptions=[
            AssumptionPayload(
                id="A_measurement_valid",
                label="REQUIRED: Descriptive assumption label",
            )
        ],
        confounds=[
            ConfoundPayload(
                id="C_topology_coupling",
                label="REQUIRED: Confound label",
                reference_parity_paper="Optional: Citation if baseline from literature",
                reference_parity_metric="Optional: metric key in baseline run",
                reference_parity_value=1.0,
                reference_parity_equivalence_bound=0.05,
            ),
            ConfoundPayload(
                id="C_pipeline_soundness",
                label=("REQUIRED: which pipeline component this campaign's runs depend on"),
                synthetic_recovery_gate_name=(
                    "REQUIRED: a name for the known-answer invariant test that proves "
                    "this component sound"
                ),
                synthetic_recovery_guards=[
                    "REQUIRED: source paths whose change invalidates a recorded green stamp"
                ],
            ),
        ],
        discriminability=[
            DiscriminabilityPayload(
                hypothesis_a=PRIMARY_HYPOTHESIS_ID,
                hypothesis_b=NULL_HYPOTHESIS_ID,
                planned_run_label="outcome_1",
                predicted_outcome="??  # EDIT: assign expected outcome if run exists",
            )
        ],
        union_gate_clauses=[
            UnionGateClausePayload(
                id="C_main",
                description="REQUIRED: What does this clause discriminate?",
                hypothesis_ids=[PRIMARY_HYPOTHESIS_ID, NULL_HYPOTHESIS_ID],
            )
        ],
    )


def scaffold_verdict_payload() -> VerdictPayload:
    """Placeholder payload for a structured v1.0 verdict (`# Schema: bathos-verdict-v1.0`)."""
    return VerdictPayload(
        schema_version="1.0",
        id="REQUIRED: verdict_id_slug",
        title="REQUIRED: One-sentence verdict summary",
        outcome="REQUIRED: outcome label (e.g. pass, fail, objective_misspecified)",
        verdict_kind="negative",
        locked=False,
        scope_n="REQUIRED: sample size / n",
        scope_model="REQUIRED: model or baseline family",
        scope_regime="REQUIRED: regime bounds",
        scope_synthetic_or_real="synthetic",
        mechanism="Optional (required if closure_strength='mechanism'): causal bottleneck",
        closure_strength="testbed",
        reopen_condition="REQUIRED: Falsifiable condition to revisit this verdict",
        variables_never_varied=["REQUIRED: axis held fixed (or 'none — <reason>')"],
        failure_class="undetermined",
        establishing_control="Optional if failure_class='undetermined'; required otherwise (e.g. run:<id>)",
        run_ids=[],
        campaign_ids=[],
        avenue_ids=[],
    )


def scaffold_addendum_payload() -> AddendumPayload:
    """Placeholder payload for a verdict addendum (`[addendum]`)."""
    return AddendumPayload(
        amends="REQUIRED: path or ID of parent verdict/finding/doc",
        supersedes=False,
        supersedes_claim=["REQUIRED: retracted claim string"],
        reason="REQUIRED: Diagnostic evidence explaining what is retracted and why",
        addendum_date="YYYY-MM-DD",
        sprint_id="Optional: sprint or campaign ID",
        evidence_runs=[],
    )


def scaffold_escalation_packet_payload() -> EscalationPacketPayload:
    """Placeholder payload for a structured escalation packet (`# Schema: bathos-escalation-packet-v1.0`)."""
    return EscalationPacketPayload(
        schema_version="1.0",
        id="esc-sample-decision",
        campaign_id="Optional: campaign_id",
        run_ids=[],
        stepback_escalation_id="",
        decision_question="REQUIRED: Concrete decision requiring human chair ruling",
        what_was_tried=["REQUIRED: Specific diagnostic or check already run"],
        evidence_paths=["REQUIRED: path/to/evidence_or_report.md"],
        options=[
            EscalationOptionPayload(
                id="opt_a",
                label="REQUIRED: First concrete option",
                description="REQUIRED: Action to take if option A is selected",
            ),
            EscalationOptionPayload(
                id="opt_b",
                label="REQUIRED: Second concrete option",
                description="REQUIRED: Action to take if option B is selected",
            ),
        ],
        cost_per_option={
            "opt_a": "REQUIRED: quantified cost (e.g. 4 GPU-hours)",
            "opt_b": "REQUIRED: quantified cost (e.g. 0 GPU-hours)",
        },
        recommendation="opt_a",
        recommendation_basis="REQUIRED: Concrete evidence supporting the recommendation",
        blocked_scope_description="REQUIRED: Exact scope blocked while escalation is open",
        blocked_scope_independent_work_note="Optional: Unrelated scripts/campaigns unaffected",
        blocked_scope_stems=["REQUIRED: blocked_script_stem"],
    )


def scaffold_escalation_packet() -> EscalationPacketPayload:
    """Alias for :func:`scaffold_escalation_packet_payload`."""
    return scaffold_escalation_packet_payload()
