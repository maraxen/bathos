"""Render authored payloads to canonical TOML.

Every value goes through ``tomlkit`` rather than an f-string, so quoting and escaping
are the library's problem rather than the template author's. The section *order* and
the guidance comments are assembled here deliberately: a scaffold is a document a human
edits, and tomlkit's container model cannot interleave a table's sub-tables with
unrelated top-level arrays the way the readable layout requires.

The specific bug this design forecloses: the previous claim template was a hand-written
f-string that opened ``[claim.discriminability]`` and then ``[[claim.discriminability]]``.
TOML forbids redefining a table as an array of tables, so every scaffolded claim was
unparseable. Structure is now emitted by code with a round-trip test behind it.

This module must not import from ``bathos`` -- see :mod:`bathos.authoring.models`.
"""

from __future__ import annotations

import json

import tomlkit

from bathos.authoring.models import (
    ClaimPayload,
    ConfoundPayload,
    EscalationPacketPayload,
    ParityDeclarationPayload,
    ParityUsePayload,
)

# The scaffold's guidance prose. Kept as named constants rather than inline strings so
# the "scaffold still explains itself" test can assert on them by name, and so editing
# the wording cannot accidentally change the document's structure.
KILL_CONDITION_NULL_GUIDANCE = (
    "REQUIRED (debt #1071): is a null result a live possibility this kill_condition needs to\n"
    "rule out? If true, at least one [[claim.union_gate.clauses]] entry below must set\n"
    "positive_control = true, proving (via a [differential] pre-flight) that the instrument\n"
    "can actually detect a known-real effect -- otherwise a null result is unfalsifiable-by-\n"
    "instrument-failure."
)
SYNTHETIC_RECOVERY_GUIDANCE = (
    "Prove the invariant test passes yourself, then: bth gate stamp <gate_name> --result pass"
)
DISCRIMINABILITY_GUIDANCE = (
    "Matrix indexed by hypothesis-pair \u00d7 outcome-label\n"
    'predicted_outcome: any outcome label from the runs, or "??" for unspecified'
)
POSITIVE_CONTROL_GUIDANCE = (
    "positive_control = true  # set true (+ kill_condition_satisfiable_by_null=true above) if\n"
    "this clause is proven by a [differential] pre-flight run"
)

# An unbound parity confound always starts empty; `bth claim attest-parity` binds it
# later by locating this exact literal. It is not author-supplied, which is why
# ConfoundPayload has no parity_run_id field.
EMPTY_PARITY_RUN_ID = 'parity_run_id = ""'


def _fmt(value: object) -> str:
    """TOML representation of *value*, with quoting and escaping handled by tomlkit."""
    return tomlkit.item(value).as_string()


def _toml_key(key: str) -> str:
    """Format a TOML key, quoting only when non-bare characters are present."""
    if key and all(c.isalnum() or c in "_-" for c in key):
        return key
    return json.dumps(key)


def _kv(key: str, value: object) -> str:
    return f"{_toml_key(key)} = {_fmt(value)}"


def _fmt_value(value: object) -> str:
    """TOML representation that preserves nested tables and arrays of tables."""
    if isinstance(value, dict):
        bits = [f"{_toml_key(str(k))} = {_fmt_value(v)}" for k, v in value.items()]
        return "{ " + ", ".join(bits) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_fmt_value(v) for v in value) + "]"
    if isinstance(value, tuple):
        return "[" + ", ".join(_fmt_value(v) for v in value) + "]"
    return _fmt(value)


def _kv_any(key: str, value: object) -> str:
    return f"{_toml_key(key)} = {_fmt_value(value)}"


def _emit_mapping_fields(
    lines: list[str], mapping: dict, *, skip: frozenset[str] = frozenset()
) -> None:
    for key, value in mapping.items():
        if key in skip or value is None:
            continue
        lines.append(_kv_any(str(key), value))


def _comment(text: str) -> list[str]:
    """Render possibly-multi-line guidance as TOML comment lines."""
    return [f"# {line}" if line else "#" for line in text.split("\n")]


def _confound_lines(confound: ConfoundPayload, *, guidance: bool) -> list[str]:
    out = ["[[confounds]]", _kv("id", confound.id), _kv("label", confound.label)]

    if confound.has_reference_parity:
        out.append("[confounds.reference_parity]")
        for field, key in (
            ("reference_parity_paper", "reference_paper"),
            ("reference_parity_metric", "reference_metric"),
            ("reference_parity_value", "reference_value"),
            ("reference_parity_equivalence_bound", "equivalence_bound"),
        ):
            value = getattr(confound, field)
            if value is not None:
                out.append(_kv(key, value))
        out.append(EMPTY_PARITY_RUN_ID)
        if confound.reference_parity_regime is not None:
            out.append("[confounds.reference_parity.regime]")
            for r_key, r_val in sorted(confound.reference_parity_regime.items()):
                out.append(_kv(r_key, list(r_val) if isinstance(r_val, tuple) else r_val))

    if confound.has_synthetic_recovery:
        out.append("[confounds.synthetic_recovery]")
        if confound.synthetic_recovery_gate_name is not None:
            out.append(_kv("gate_name", confound.synthetic_recovery_gate_name))
        out.append(_kv("guards", list(confound.synthetic_recovery_guards)))
        if guidance:
            out.extend(_comment(SYNTHETIC_RECOVERY_GUIDANCE))

    return out


def render_claim(
    payload: ClaimPayload, *, header: str | None = None, guidance: bool = False
) -> str:
    """Render *payload* as a claim TOML document.

    Args:
        payload:  the claim to render.
        header:   optional comment block for the top of the file.
        guidance: when True, interleave the explanatory comments a freshly scaffolded
                  claim carries. Authored documents built from a filled payload set
                  this False -- the prose is scaffolding, not content.

    Section order reproduces the layout the scaffold has always used, which is the order
    a human fills the document in: claim scalars, hypotheses, assumptions, confounds,
    the discriminability matrix, then the union gate.
    """
    lines: list[str] = []

    if header:
        lines.extend(_comment(header))
        lines.append("")

    lines.append("[claim]")
    lines.append(_kv("headline", payload.headline))
    lines.append(_kv("kill_condition", payload.kill_condition))
    if guidance:
        lines.extend(_comment(KILL_CONDITION_NULL_GUIDANCE))
    lines.append(
        _kv("kill_condition_satisfiable_by_null", payload.kill_condition_satisfiable_by_null)
    )
    if payload.regime is not None:
        lines.append(_kv("regime", payload.regime))

    for hypothesis in payload.hypotheses:
        lines.append("")
        lines.append("[[hypotheses]]")
        lines.append(_kv("id", hypothesis.id))
        lines.append(_kv("label", hypothesis.label))
        if hypothesis.predicted_signature is not None:
            lines.append(_kv("predicted_signature", hypothesis.predicted_signature))

    for assumption in payload.assumptions:
        lines.append("")
        lines.append("[[assumptions]]")
        lines.append(_kv("id", assumption.id))
        lines.append(_kv("label", assumption.label))

    for confound in payload.confounds:
        lines.append("")
        lines.extend(_confound_lines(confound, guidance=guidance))

    if payload.discriminability:
        lines.append("")
        if guidance:
            lines.extend(_comment(DISCRIMINABILITY_GUIDANCE))
        for row in payload.discriminability:
            lines.append("[[claim.discriminability]]")
            lines.append(_kv("hypothesis_a", row.hypothesis_a))
            lines.append(_kv("hypothesis_b", row.hypothesis_b))
            lines.append(_kv("planned_run_label", row.planned_run_label))
            lines.append(_kv("predicted_outcome", row.predicted_outcome))

    if payload.union_gate_clauses:
        lines.append("")
        lines.append("[claim.union_gate]")
        for clause in payload.union_gate_clauses:
            lines.append("[[claim.union_gate.clauses]]")
            lines.append(_kv("id", clause.id))
            lines.append(_kv("description", clause.description))
            lines.append(_kv("hypothesis_ids", list(clause.hypothesis_ids)))
            if clause.positive_control is not None:
                lines.append(_kv("positive_control", clause.positive_control))
            elif guidance:
                lines.extend(_comment(POSITIVE_CONTROL_GUIDANCE))

    return "\n".join(lines) + "\n"


def render_escalation_packet(
    payload: EscalationPacketPayload,
    *,
    status: str = "open",
    created_at: str = "",
) -> str:
    """Render *payload* as a canonical `# Schema: bathos-escalation-packet-v1.0` TOML document."""
    lines: list[str] = [
        "# Schema: bathos-escalation-packet-v1.0",
        _kv("schema_version", payload.schema_version),
        _kv("id", payload.id),
        _kv("status", status),
        _kv("created_at", created_at),
        _kv("created_by", payload.created_by),
        _kv("campaign_id", payload.campaign_id),
        _kv("run_ids", list(payload.run_ids)),
        _kv("stepback_escalation_id", payload.stepback_escalation_id),
        _kv("decision_question", payload.decision_question),
        _kv("what_was_tried", list(payload.what_was_tried)),
        _kv("evidence_paths", list(payload.evidence_paths)),
        _kv("recommendation", payload.recommendation),
        _kv("recommendation_basis", payload.recommendation_basis),
    ]
    for opt in payload.options:
        lines.append("")
        lines.append("[[options]]")
        lines.append(_kv("id", opt.id))
        lines.append(_kv("label", opt.label))
        lines.append(_kv("description", opt.description))

    lines.append("")
    lines.append("[cost_per_option]")
    for opt_id, cost_val in payload.cost_per_option.items():
        lines.append(_kv(opt_id, cost_val))

    lines.append("")
    lines.append("[blocked_scope]")
    lines.append(_kv("description", payload.blocked_scope_description))
    if payload.blocked_scope_independent_work_note:
        lines.append(
            _kv("independent_work_note", payload.blocked_scope_independent_work_note)
        )
    for key, attr in (
        ("campaigns", "blocked_scope_campaigns"),
        ("stems", "blocked_scope_stems"),
        ("claims", "blocked_scope_claims"),
        ("hypotheses", "blocked_scope_hypotheses"),
        ("run_ids", "blocked_scope_run_ids"),
        ("paths", "blocked_scope_paths"),
    ):
        vals = list(getattr(payload, attr, []) or [])
        if vals:
            lines.append(_kv(key, vals))

    return "\n".join(lines) + "\n"


PARITY_DECLARATION_GUIDANCE = (
    "Authored parity declaration. Fill every required [[use]], [[cell_plan]], and "
    "[[reference]] row before `bth parity declare`."
)


def render_parity_declaration(
    payload: ParityDeclarationPayload, *, guidance: bool = False
) -> str:
    """Render *payload* as a canonical ``*.parity.bth.toml`` declaration."""
    lines: list[str] = []
    if guidance:
        lines.extend(_comment(PARITY_DECLARATION_GUIDANCE))
        lines.append("")

    if payload.top_level_parity_store:
        lines.append(_kv("parity_store", payload.top_level_parity_store))
        lines.append("")

    lines.append("[parity]")
    lines.append(_kv("schema_version", payload.parity_schema_version))
    lines.append(_kv("record_id", payload.parity_record_id))
    lines.append(_kv("prong", payload.parity_prong))
    lines.append(_kv("layer_under_test", payload.parity_layer_under_test))
    lines.append(_kv("instrumentation", payload.parity_instrumentation))
    lines.append(_kv("mode", payload.parity_mode))
    lines.append(_kv("strictness", payload.parity_strictness))
    lines.append(_kv("prior_runs", list(payload.parity_prior_runs)))
    lines.append(_kv("control", payload.parity_control))
    lines.append(_kv("badge_min_tier", payload.parity_badge_min_tier))
    if payload.parity_supersedes:
        lines.append(_kv("supersedes", payload.parity_supersedes))
    if payload.parity_store:
        lines.append(_kv("parity_store", payload.parity_store))

    lines.append("")
    lines.append("[implementation]")
    lines.append(_kv("name", payload.implementation_name))
    lines.append(_kv("repo", payload.implementation_repo))
    lines.append(_kv("licence", payload.implementation_licence))
    if payload.implementation_paths:
        lines.append(_kv("paths", list(payload.implementation_paths)))
    lines.append(_kv("third_party", payload.implementation_third_party))
    if payload.implementation_loads_trained_parameters is not None:
        lines.append(
            _kv(
                "loads_trained_parameters",
                payload.implementation_loads_trained_parameters,
            )
        )
    if payload.implementation_weights:
        lines.append("")
        lines.append("[implementation.weights]")
        _emit_mapping_fields(lines, payload.implementation_weights)

    if payload.reference_set_authoritative or payload.reference_set_authority_judgement:
        lines.append("")
        lines.append("[reference_set]")
        if payload.reference_set_authoritative:
            lines.append(_kv("authoritative", payload.reference_set_authoritative))
        if payload.reference_set_authority_judgement:
            lines.append(_kv("authority_judgement", payload.reference_set_authority_judgement))

    if payload.reference_settings:
        for setting_id, row in payload.reference_settings.items():
            lines.append("")
            lines.append(f"[reference_settings.{_toml_key(str(setting_id))}]")
            if isinstance(row, dict):
                _emit_mapping_fields(lines, row)

    for ref in payload.references:
        lines.append("")
        lines.append("[[reference]]")
        lines.append(_kv("id", ref.id))
        lines.append(_kv("role", ref.role))
        lines.append(_kv("kind", ref.kind))
        if ref.identity:
            lines.append(_kv_any("identity", dict(ref.identity)))
        lines.append(_kv("licence", ref.licence))
        if ref.in_house is not None:
            lines.append(_kv("in_house", ref.in_house))
        if ref.use_restriction:
            lines.append(_kv("use_restriction", ref.use_restriction))
        if ref.permitted_use_basis:
            lines.append(_kv("permitted_use_basis", ref.permitted_use_basis))

    lines.append("")
    lines.append("[registry]")
    lines.append(_kv("registry_id", payload.registry_id))
    lines.append(_kv("drift_status_max_age_days", payload.registry_drift_status_max_age_days))
    if payload.registry_alias_map_sha256:
        lines.append(_kv("alias_map_sha256", payload.registry_alias_map_sha256))

    for stage in payload.shared_stages:
        lines.append("")
        lines.append("[[shared_stage]]")
        lines.append(_kv("id", stage.id))
        lines.append(_kv("name", stage.name))
        lines.append(_kv("library", stage.library))
        lines.append(_kv("version", stage.version))
        lines.append(_kv("produces", stage.produces))

    for use in payload.uses:
        lines.extend(_render_use_lines(use))

    for tol in payload.tolerances:
        lines.append("")
        lines.append("[[tolerance]]")
        lines.append(_kv("id", tol.id))
        lines.append(_kv("dtype", tol.dtype))
        lines.append(_kv("applies_to", list(tol.applies_to)))
        if tol.atol is not None:
            lines.append(_kv("atol", tol.atol))
        if tol.rtol is not None:
            lines.append(_kv("rtol", tol.rtol))
        lines.append(_kv("basis", tol.basis))
        if tol.judgement_id:
            lines.append(_kv("judgement_id", tol.judgement_id))
        if tol.floor_multiple is not None:
            lines.append(_kv("floor_multiple", tol.floor_multiple))
        if tol.basis_evidence:
            lines.append(_kv_any("basis_evidence", dict(tol.basis_evidence)))

    for cell in payload.cell_plan:
        lines.append("")
        lines.append("[[cell_plan]]")
        lines.append(_kv("use_id", cell.use_id))
        lines.append(_kv("component_id", cell.component_id))
        lines.append(_kv_any("knob_setting", dict(cell.knob_setting)))
        lines.append(_kv_any("axis_value", dict(cell.axis_value)))
        lines.append(_kv("data_tier", cell.data_tier))
        lines.append(_kv("pairing", cell.pairing))
        lines.append(_kv("pooling_rule", cell.pooling_rule))
        if cell.tolerance_id:
            lines.append(_kv("tolerance_id", cell.tolerance_id))
        if cell.corpus_sha256:
            lines.append(_kv("corpus_sha256", cell.corpus_sha256))
        if cell.exploratory is not None:
            lines.append(_kv("exploratory", cell.exploratory))
        if cell.input_class:
            lines.append(_kv("input_class", cell.input_class))
        if cell.input_assertion:
            lines.append(_kv_any("input_assertion", dict(cell.input_assertion)))
        if cell.reference_members:
            lines.append(_kv_any("reference_members", dict(cell.reference_members)))
        if cell.discrepancy_id:
            lines.append(_kv("discrepancy_id", cell.discrepancy_id))
        if cell.discrepancy_ids:
            lines.append(_kv("discrepancy_ids", list(cell.discrepancy_ids)))
        if cell.report_in_scope_refused is not None:
            lines.append(_kv("report_in_scope_refused", cell.report_in_scope_refused))
        if cell.compare_refusal_codes is not None:
            lines.append(_kv("compare_refusal_codes", cell.compare_refusal_codes))
        if cell.incompatibility is not None:
            inc = cell.incompatibility
            inc_map: dict[str, object] = {"class": inc.class_}
            if inc.evidence:
                inc_map["evidence"] = inc.evidence
            if inc.fallback_use not in (None, ""):
                inc_map["fallback_use"] = inc.fallback_use
            if inc.discrepancy_id:
                inc_map["discrepancy_id"] = inc.discrepancy_id
            if inc.behaviour:
                inc_map["behaviour"] = inc.behaviour
            if inc.known_from:
                inc_map["known_from"] = dict(inc.known_from)
            lines.append(_kv_any("incompatibility", inc_map))

    for comp in payload.components:
        lines.append("")
        lines.append("[[component]]")
        lines.append(_kv("id", comp.id))
        lines.append(_kv("parent", comp.parent))
        lines.append(_kv("kind", comp.kind))
        lines.append(_kv("order", comp.order))
        if isinstance(comp.seam, dict):
            lines.append(_kv_any("seam", dict(comp.seam)))
        elif comp.seam:
            lines.append(_kv("seam", comp.seam))
        if isinstance(comp.reference_seam, dict):
            lines.append(_kv_any("reference_seam", dict(comp.reference_seam)))
        elif comp.reference_seam:
            lines.append(_kv("reference_seam", comp.reference_seam))
        if comp.track_node_graph is not None:
            lines.append(_kv("track_node_graph", comp.track_node_graph))
        if comp.precision_partition:
            lines.append(_kv_any("precision_partition", dict(comp.precision_partition)))
        if comp.precision_qualification:
            lines.append(_kv_any("precision_qualification", dict(comp.precision_qualification)))

    for assumption in payload.assumptions:
        lines.append("")
        lines.append("[[assumption]]")
        lines.append(_kv("id", assumption.id))
        lines.append(_kv("text", assumption.text))
        lines.append(_kv("load_bearing", assumption.load_bearing))
        lines.append(_kv("status", assumption.status))
        if assumption.probe:
            lines.append(_kv("probe", assumption.probe))
        if assumption.evidence:
            lines.append(_kv("evidence", assumption.evidence))

    for waiver in payload.waivers:
        lines.append("")
        lines.append("[[waiver]]")
        lines.append(_kv("cell_selector", waiver.cell_selector))
        lines.append(_kv("reason_code", waiver.reason_code))
        lines.append(_kv("reason_text", waiver.reason_text))
        lines.append(_kv("judgement_id", waiver.judgement_id))
        if waiver.alias_map_sha256:
            lines.append(_kv("alias_map_sha256", waiver.alias_map_sha256))
        if waiver.alias_ref:
            lines.append(_kv("alias_ref", waiver.alias_ref))

    for chk in payload.checks:
        lines.append("")
        lines.append("[[check]]")
        lines.append(_kv("id", chk.id))
        lines.append(_kv("status", chk.status))
        lines.append(_kv("kind", chk.kind))
        lines.append(_kv("impl", chk.impl))
        lines.append(_kv("targets", list(chk.targets)))
        if chk.positive_control:
            lines.append(_kv_any("positive_control", dict(chk.positive_control)))
        if chk.negative_control:
            lines.append(_kv_any("negative_control", dict(chk.negative_control)))
        if chk.proposed_by:
            lines.append(_kv("proposed_by", chk.proposed_by))

    if (
        payload.rng_strategy
        or payload.rng_uses
        or payload.rng_draw_sites
        or payload.rng_scheme_mapping
        or payload.rng_stream_bundle_sha256
        or payload.rng_per_use
        or payload.rng_judgement_id
    ):
        lines.append("")
        lines.append("[rng]")
        if payload.rng_strategy:
            lines.append(_kv("strategy", payload.rng_strategy))
        if payload.rng_transform:
            lines.append(_kv("transform", payload.rng_transform))
        if payload.rng_draw_sites:
            lines.append(_kv_any("draw_sites", list(payload.rng_draw_sites)))
        if payload.rng_scheme_mapping:
            lines.append(_kv_any("scheme_mapping", list(payload.rng_scheme_mapping)))
        if payload.rng_stream_bundle_sha256:
            lines.append(_kv("stream_bundle_sha256", payload.rng_stream_bundle_sha256))
        if payload.rng_judgement_id:
            lines.append(_kv("judgement_id", payload.rng_judgement_id))
        if isinstance(payload.rng_uses, dict) and payload.rng_uses:
            lines.append(_kv_any("uses", dict(payload.rng_uses)))
        elif isinstance(payload.rng_uses, list) and payload.rng_uses:
            lines.append(_kv("uses", list(payload.rng_uses)))
        for use_id, entry in payload.rng_per_use.items():
            if isinstance(entry, dict):
                lines.append("")
                lines.append(f"[rng.{_toml_key(str(use_id))}]")
                _emit_mapping_fields(lines, entry)

    if any(
        (
            payload.provenance_level_claimed,
            payload.provenance_spec_sha256,
            payload.provenance_spec_author,
            payload.provenance_implementer_sessions,
            payload.provenance_deny_policy_sha256,
            payload.provenance_verifier_only_toml_path,
            payload.provenance_verifier_only_toml_sha256,
            payload.provenance_modules,
            payload.provenance_judgement_id,
            payload.provenance_verifier_sessions,
            payload.provenance_live_reference,
        )
    ):
        lines.append("")
        lines.append("[provenance]")
        if payload.provenance_level_claimed:
            lines.append(_kv("level_claimed", payload.provenance_level_claimed))
        if payload.provenance_spec_sha256:
            spec = payload.provenance_spec_sha256
            lines.append(_kv_any("spec_sha256", list(spec) if isinstance(spec, list) else spec))
        if payload.provenance_spec_author:
            lines.append(_kv("spec_author", payload.provenance_spec_author))
        if payload.provenance_implementer_sessions:
            lines.append(
                _kv("implementer_sessions", list(payload.provenance_implementer_sessions))
            )
        if payload.provenance_deny_policy_sha256:
            lines.append(_kv("deny_policy_sha256", payload.provenance_deny_policy_sha256))
        if payload.provenance_verifier_only_toml_path:
            lines.append(
                _kv("verifier_only_toml_path", payload.provenance_verifier_only_toml_path)
            )
        if payload.provenance_verifier_only_toml_sha256:
            lines.append(
                _kv(
                    "verifier_only_toml_sha256",
                    payload.provenance_verifier_only_toml_sha256,
                )
            )
        if payload.provenance_judgement_id:
            lines.append(_kv("judgement_id", payload.provenance_judgement_id))
        if payload.provenance_verifier_sessions:
            lines.append(_kv("verifier_sessions", list(payload.provenance_verifier_sessions)))
        if payload.provenance_live_reference:
            lines.append(_kv_any("live_reference", dict(payload.provenance_live_reference)))
        modules = payload.provenance_modules
        if isinstance(modules, dict):
            for mod_key, entry in modules.items():
                lines.append("")
                lines.append(f"[provenance.modules.{_toml_key(str(mod_key))}]")
                if isinstance(entry, dict):
                    _emit_mapping_fields(lines, entry)
        elif isinstance(modules, list):
            for entry in modules:
                lines.append("")
                lines.append("[[provenance.modules]]")
                if isinstance(entry, dict):
                    _emit_mapping_fields(lines, entry)

    if (
        payload.amendment_phase
        or payload.amendment_reason
        or payload.amendment_judgement_id
        or payload.amendment_derived_from_observation
    ):
        lines.append("")
        lines.append("[amendment]")
        if payload.amendment_phase:
            lines.append(_kv("phase", payload.amendment_phase))
        if payload.amendment_reason:
            lines.append(_kv("reason", payload.amendment_reason))
        if payload.amendment_judgement_id:
            lines.append(_kv("judgement_id", payload.amendment_judgement_id))
        if payload.amendment_derived_from_observation:
            lines.append(
                _kv("derived_from_observation", payload.amendment_derived_from_observation)
            )

    if (
        payload.holdout_pool is not None
        or payload.holdout_permutation is not None
        or payload.holdout_floor is not None
    ):
        lines.append("")
        lines.append("[holdout]")
        if payload.holdout_pool is not None:
            pool = payload.holdout_pool
            lines.append(_kv_any("pool", list(pool) if isinstance(pool, list) else pool))
        if payload.holdout_permutation is not None:
            lines.append(_kv("permutation", payload.holdout_permutation))
        if payload.holdout_floor is not None:
            lines.append(_kv("floor", payload.holdout_floor))

    for disc in payload.discrepancies:
        lines.append("")
        lines.append("[[discrepancy]]")
        if isinstance(disc, dict):
            _emit_mapping_fields(lines, disc)

    if payload.alias_map is not None:
        if isinstance(payload.alias_map, list):
            for row in payload.alias_map:
                lines.append("")
                lines.append("[[alias_map]]")
                if isinstance(row, dict):
                    _emit_mapping_fields(lines, row)
        elif isinstance(payload.alias_map, dict):
            lines.append("")
            lines.append("[alias_map]")
            _emit_mapping_fields(lines, payload.alias_map)

    lines.append("")
    lines.append("[environment]")
    lines.append(_kv("pool_critical", list(payload.environment_pool_critical)))
    ours = ", ".join(_fmt(x) for x in payload.environment_frameworks_ours)
    reference = ", ".join(_fmt(x) for x in payload.environment_frameworks_reference)
    lines.append(f"frameworks = {{ ours = [{ours}], reference = [{reference}] }}")

    return "\n".join(lines) + "\n"


def _render_use_lines(use: ParityUsePayload) -> list[str]:
    lines = [
        "",
        "[[use]]",
        _kv("id", use.id),
        _kv("purpose", use.purpose),
        _kv("output_type", use.output_type),
        _kv("quantity", use.quantity),
        _kv("parity_kind", use.parity_kind),
    ]
    metric_bits = [
        f"id = {_fmt(use.metric_id)}",
        f"impl = {_fmt(use.metric_impl)}",
    ]
    if use.metric_sha256:
        metric_bits.append(f"sha256 = {_fmt(use.metric_sha256)}")
    for key, value in (
        ("source", use.metric_source),
        ("package", use.metric_package),
        ("version", use.metric_version),
        ("file", use.metric_file),
        ("attr", use.metric_attr),
        ("entry_point", use.metric_entry_point),
        ("wheel_sha256", use.metric_wheel_sha256),
        ("requires_scipy", use.metric_requires_scipy),
        ("stochastic", use.metric_stochastic),
        ("pooling_layout", use.metric_pooling_layout),
    ):
        if value is not None:
            metric_bits.append(f"{key} = {_fmt(value)}")
    if use.metric_kwargs:
        metric_bits.append(f"kwargs = {_fmt_value(dict(use.metric_kwargs))}")
    lines.append(f"metric = {{ {', '.join(metric_bits)} }}")
    if use.negative_controls:
        lines.append("negative_controls = [")
        for nc in use.negative_controls:
            nc_bits = []
            if nc.id:
                nc_bits.append(f"id = {_fmt(nc.id)}")
            nc_bits.extend(
                [
                    f"kind = {_fmt(nc.kind)}",
                    f"impl = {_fmt(nc.impl)}",
                    f"expect = {_fmt(nc.expect)}",
                ]
            )
            if nc.expect_cells:
                nc_bits.append(f"expect_cells = {_fmt_value(list(nc.expect_cells))}")
            if nc.expect_cells_mode:
                nc_bits.append(f"expect_cells_mode = {_fmt(nc.expect_cells_mode)}")
            if nc.domain_scope:
                nc_bits.append(f"domain_scope = {_fmt(nc.domain_scope)}")
            lines.append(f"  {{ {', '.join(nc_bits)} }},")
        lines.append("]")
    elif use.negative_control_kind:
        nc_bits = []
        if use.negative_control_id:
            nc_bits.append(f"id = {_fmt(use.negative_control_id)}")
        nc_bits.extend(
            [
                f"kind = {_fmt(use.negative_control_kind)}",
                f"impl = {_fmt(use.negative_control_impl or '')}",
                f"expect = {_fmt(use.negative_control_expect or '')}",
            ]
        )
        if use.negative_control_expect_cells:
            nc_bits.append(
                f"expect_cells = {_fmt_value(list(use.negative_control_expect_cells))}"
            )
        if use.negative_control_expect_cells_mode:
            nc_bits.append(
                "expect_cells_mode = "
                f"{_fmt(use.negative_control_expect_cells_mode)}"
            )
        if use.negative_control_domain_scope:
            nc_bits.append(
                f"domain_scope = {_fmt(use.negative_control_domain_scope)}"
            )
        lines.append(f"negative_control = {{ {', '.join(nc_bits)} }}")
    lines.append(_kv("judgement_id", use.judgement_id))
    followed = ", ".join(_fmt(x) for x in use.precedent_followed)
    lines.append(
        "precedent = { followed = ["
        + followed
        + f"], departure_reason = {_fmt(use.precedent_departure_reason)} }}"
    )
    if use.tolerance_id:
        lines.append(_kv("tolerance_id", use.tolerance_id))
    for key, value in (
        ("pairing_unit", use.pairing_unit),
        ("min_n", use.min_n),
        ("interval", use.interval),
        ("threshold", use.threshold),
        ("multiplicity", use.multiplicity),
        ("delta", use.delta),
        ("independent_unit", use.independent_unit),
        ("procedure", use.procedure),
        ("alpha", use.alpha),
        ("decision_function", use.decision_function),
        ("quality_metric", use.quality_metric),
        ("quality_budget", use.quality_budget),
        ("gained_quantity", use.gained_quantity),
        ("gained_measurement", use.gained_measurement),
        ("floor_multiple", use.floor_multiple),
        ("report_in_scope_refused", use.report_in_scope_refused),
        ("compare_refusal_codes", use.compare_refusal_codes),
        ("stochastic", use.stochastic),
        ("allow_higher_precision_cast", use.allow_higher_precision_cast),
        ("strict_tensor_keys", use.strict_tensor_keys),
    ):
        if value is not None:
            lines.append(_kv_any(key, value))
    if use.tensor_dtypes:
        lines.append(_kv_any("tensor_dtypes", dict(use.tensor_dtypes)))
    if use.rejects_with:
        lines.append(_kv_any("rejects_with", list(use.rejects_with)))
    if use.precision_amplification:
        lines.append(_kv_any("precision_amplification", dict(use.precision_amplification)))
    return lines
