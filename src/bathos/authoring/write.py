"""The authoring write path: render, verify, then write -- or write nothing at all.

The ordering here is the whole point, so it is spelled out rather than left implicit:

    1. reject unknown keys        -- a typo names itself instead of vanishing
    2. render                     -- payload to canonical TOML
    3. RE-PARSE the rendered bytes with the same reader the read path uses
    4. validate                   -- with the existing validator, unchanged
    5. GATE: any error and nothing is written
    6. write atomically           -- tmp in the target dir, fsync, os.replace
    7. emit telemetry

Step 3 re-parses the *rendered artifact* rather than trusting the in-memory payload.
That is what makes a renderer bug structurally unable to reach disk: if the renderer
emitted something unparseable -- as the old hand-written claim template did for two and
a half months -- step 3 raises and step 5 refuses. Validating the payload directly would
let a broken renderer straight through.

The gate is also what makes validation unskippable. Today an agent can scaffold, hand-
edit, and simply never call validate; here the validator runs before the bytes exist.

Step 7 is an append-only ledger line (see :mod:`bathos.authoring.ledger`), written
through ``cisternal.provenance.durable.append_manifest`` -- flock'd, append-mode, with no
update or delete API anywhere below it.

The ledger append is ordered AFTER the write and is allowed to undo it. If the append
fails inside a repository, the document is restored to its previous bytes (or removed, if
this call created it) and the whole operation is reported as a refusal. The alternative --
leaving a document on disk with no record of how it got there -- is exactly the state the
ledger exists to make impossible. Outside a repository there is no tracked manifest to
append to, which is legitimate; that case reports ``ledger_recorded=False`` rather than
failing.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from bathos.authoring.models import ClaimPayload, ParityDeclarationPayload, unknown_keys
from bathos.authoring.render import render_claim, render_parity_declaration
from bathos.errors import RESOLUTION_HINTS, BathosErrorCode


@dataclass
class AuthorResult:
    """Outcome of an authoring attempt.

    ``ok=False`` always means the target file is untouched -- there is no partial-write
    state to reason about.
    """

    ok: bool
    path: Path | None = None
    sha256: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)
    unknown_keys: list[str] = field(default_factory=list)
    error_code: str | None = None
    ledger_recorded: bool = False
    ledger_note: str = ""

    @property
    def resolution_hint(self) -> str:
        if self.error_code is None:
            return ""
        try:
            return RESOLUTION_HINTS[BathosErrorCode(self.error_code)]
        except ValueError:
            return ""

    def as_envelope(self) -> dict:
        """The MCP error-envelope shape: ok/error_code/error/resolution_hint plus data."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "error": self.errors[0] if self.errors else None,
            "resolution_hint": self.resolution_hint or None,
            "path": str(self.path) if self.path else None,
            "sha256": self.sha256,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "infos": list(self.infos),
            "unknown_keys": list(self.unknown_keys),
            "ledger_recorded": self.ledger_recorded,
            "ledger_note": self.ledger_note or None,
        }


def _refusal(code: BathosErrorCode, errors: list[str], **extra) -> AuthorResult:
    return AuthorResult(ok=False, error_code=code.value, errors=errors, **extra)


def _atomic_write(path: Path, content: str) -> str:
    """Write *content* to *path* atomically; return its sha256.

    Temp file lives in the target directory so ``os.replace`` stays within one
    filesystem and is therefore atomic.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8"
    ) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())

    try:
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _default_workspace_root(target: Path) -> Path:
    """Where the ledger lives for *target*: its repository, else its own directory."""
    from cisternal.provenance.durable import repo_root

    parent = Path(target).parent
    return repo_root(parent) or parent


def _rollback(target: Path, before_content: bytes | None) -> None:
    """Undo a write: restore the prior bytes, or remove a file this call created."""
    if before_content is None:
        target.unlink(missing_ok=True)
    else:
        target.write_bytes(before_content)


def _record_mutation(
    *,
    doc_kind: str,
    path: Path,
    workspace_root: Path,
    before_sha256: str | None,
    after_sha256: str,
    before_blob_sha: str | None,
    op: str,
    actor: str,
    reason: str,
    campaign_id: str | None = None,
):
    """Append the ledger line and emit telemetry.

    Raises:
        LedgerAppendError: inside a repository, when the append did not land. The caller
            rolls the document write back rather than leaving it unrecorded.
    """
    from bathos.authoring.ledger import append_authoring_entry, build_entry
    from bathos.telemetry import event

    entry = build_entry(
        doc_kind=doc_kind,
        path=path,
        workspace_root=workspace_root,
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        before_blob_sha=before_blob_sha,
        op=op,
        actor=actor,
        reason=reason,
        campaign_id=campaign_id,
    )

    ledger = append_authoring_entry(entry, workspace_root)

    event(
        f"authoring.{op}",
        doc_kind=doc_kind,
        path=str(path),
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        actor=actor,
        reason=reason,
        ledger_recorded=ledger.recorded,
    )
    return ledger


def author_claim(
    payload: ClaimPayload | dict,
    target: Path,
    *,
    force: bool = False,
    actor: str = "cli",
    reason: str = "",
    catalog_db=None,
    workspace_root: Path | None = None,
    campaign_id: str | None = None,
) -> AuthorResult:
    """Author a claim document from a structured payload.

    Args:
        payload:    a :class:`ClaimPayload`, or a dict to coerce into one.
        target:     where to write. Refused if it exists and *force* is False.
        force:      overwrite an existing document.
        actor:      ``"cli"`` or ``"mcp"``, recorded with the mutation.
        reason:     free text recorded with the mutation.
        catalog_db: optional DuckDB connection. When given, ``validate_claim`` can run
                    its catalog-aware checks (baseline parity against real runs, gate
                    state); without it those checks are skipped exactly as they are on
                    the existing validate path.

    Returns:
        An :class:`AuthorResult`. On refusal, *target* is untouched.
    """
    from bathos.claim import parse_claim, validate_claim

    # 1. Coerce, and refuse typos by name rather than dropping them.
    if not isinstance(payload, BaseModel):
        try:
            payload = ClaimPayload.model_validate(payload)
        except Exception as e:
            return _refusal(BathosErrorCode.DOCUMENT_INVALID, [f"payload does not validate: {e}"])

    stray = unknown_keys(payload)
    if stray:
        return _refusal(
            BathosErrorCode.DOCUMENT_INVALID,
            [f"unrecognised field(s): {', '.join(stray)}"],
            unknown_keys=stray,
        )

    # 2. Conflict check before doing any work.
    target = Path(target)
    before_sha256: str | None = None
    before_content: bytes | None = None
    if target.exists():
        if not force:
            return _refusal(
                BathosErrorCode.DOCUMENT_CONFLICT,
                [f"a document already exists at {target}"],
            )
        before_content = target.read_bytes()
        before_sha256 = hashlib.sha256(before_content).hexdigest()

    # 3. Render.
    rendered = render_claim(payload, guidance=False)

    root = Path(workspace_root) if workspace_root else _default_workspace_root(target)

    # 4. Re-parse the RENDERED BYTES with the real reader, in a scratch location so a
    #    failure cannot leave anything behind at the target.
    with tempfile.TemporaryDirectory() as scratch:
        probe = Path(scratch) / target.name
        probe.write_text(rendered)
        try:
            parsed = parse_claim(probe)
        except (ValueError, FileNotFoundError) as e:
            return _refusal(
                BathosErrorCode.DOCUMENT_INVALID,
                [f"rendered document did not parse: {e}"],
            )

        # 5. Validate, and gate on it.
        result = validate_claim(
            parsed,
            db=catalog_db,
            workspace_root=root,
            campaign_id=campaign_id,
        )

    if not result.ok:
        return AuthorResult(
            ok=False,
            error_code=BathosErrorCode.DOCUMENT_INVALID.value,
            errors=[e.message for e in result.errors],
            warnings=list(result.warnings),
            infos=list(result.infos),
        )

    # 6. Write atomically.

    # Stash the superseded bytes in the git object store BEFORE overwriting them, so the
    # ledger's before_blob_sha refers to content that is actually recoverable.
    before_blob_sha = None
    if before_content is not None:
        from bathos.authoring.ledger import stash_blob

        before_blob_sha = stash_blob(before_content, root)

    sha256 = _atomic_write(target, rendered)

    # 7. Record. A ledger failure inside a repository undoes the write -- a document with
    #    no record of its provenance is worse than no document.
    from bathos.authoring.ledger import LedgerAppendError

    try:
        ledger = _record_mutation(
            doc_kind="claim",
            path=target,
            workspace_root=root,
            before_sha256=before_sha256,
            after_sha256=sha256,
            before_blob_sha=before_blob_sha,
            op="amend" if before_sha256 else "create",
            actor=actor,
            reason=reason,
            campaign_id=campaign_id,
        )
    except LedgerAppendError as e:
        _rollback(target, before_content)
        return _refusal(BathosErrorCode.DOCUMENT_INVALID, [str(e)])

    return AuthorResult(
        ok=True,
        path=target,
        sha256=sha256,
        warnings=list(result.warnings),
        infos=list(result.infos),
        ledger_recorded=ledger.recorded,
        ledger_note=ledger.reason,
    )


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _use_payload_dict(use: dict[str, Any]) -> dict[str, Any]:
    raw_metric = use.get("metric")
    metric: dict[str, Any] = raw_metric if isinstance(raw_metric, dict) else {}
    raw_nc = use.get("negative_control")
    nc: dict[str, Any] = raw_nc if isinstance(raw_nc, dict) else {}
    raw_ncs = use.get("negative_controls")
    ncs = [row for row in raw_ncs if isinstance(row, dict)] if isinstance(raw_ncs, list) else []
    raw_precedent = use.get("precedent")
    precedent: dict[str, Any] = raw_precedent if isinstance(raw_precedent, dict) else {}
    raw_followed = precedent.get("followed")
    followed = list(raw_followed) if isinstance(raw_followed, list) else []
    raw_expect_cells = nc.get("expect_cells")
    expect_cells = list(raw_expect_cells) if isinstance(raw_expect_cells, list) else []
    payload: dict[str, Any] = {
        "id": use.get("id", ""),
        "purpose": use.get("purpose", ""),
        "output_type": use.get("output_type", ""),
        "quantity": use.get("quantity", ""),
        "parity_kind": use.get("parity_kind", "within_tolerance"),
        "metric_id": metric.get("id", ""),
        "metric_impl": metric.get("impl", ""),
        "metric_sha256": metric.get("sha256"),
        "judgement_id": use.get("judgement_id", ""),
        "precedent_followed": followed,
        "precedent_departure_reason": precedent.get("departure_reason", ""),
        "negative_control_id": nc.get("id"),
        "negative_control_kind": nc.get("kind"),
        "negative_control_impl": nc.get("impl"),
        "negative_control_expect": nc.get("expect"),
        "negative_control_expect_cells": expect_cells,
        "negative_control_expect_cells_mode": nc.get("expect_cells_mode"),
        "negative_control_domain_scope": nc.get("domain_scope"),
        "negative_controls": ncs,
        "tolerance_id": use.get("tolerance_id"),
    }
    for src_key, dest_key in (
        ("source", "metric_source"),
        ("package", "metric_package"),
        ("version", "metric_version"),
        ("file", "metric_file"),
        ("attr", "metric_attr"),
        ("entry_point", "metric_entry_point"),
        ("wheel_sha256", "metric_wheel_sha256"),
        ("requires_scipy", "metric_requires_scipy"),
        ("stochastic", "metric_stochastic"),
        ("pooling_layout", "metric_pooling_layout"),
    ):
        if src_key in metric:
            payload[dest_key] = metric[src_key]
    raw_kwargs = metric.get("kwargs")
    if isinstance(raw_kwargs, dict):
        payload["metric_kwargs"] = raw_kwargs
    for key in (
        "pairing_unit",
        "min_n",
        "interval",
        "threshold",
        "multiplicity",
        "delta",
        "independent_unit",
        "procedure",
        "alpha",
        "decision_function",
        "quality_metric",
        "quality_budget",
        "gained_quantity",
        "gained_measurement",
        "floor_multiple",
        "rejects_with",
        "precision_amplification",
        "report_in_scope_refused",
        "compare_refusal_codes",
        "stochastic",
        "tensor_dtypes",
        "allow_higher_precision_cast",
        "strict_tensor_keys",
    ):
        if key in use:
            payload[key] = use[key]
    return payload


def payload_from_declaration_dict(data: dict[str, Any]) -> ParityDeclarationPayload:
    """Build a :class:`ParityDeclarationPayload` from a parsed declaration mapping."""
    raw_parity = data.get("parity")
    parity: dict[str, Any] = raw_parity if isinstance(raw_parity, dict) else {}
    raw_impl = data.get("implementation")
    impl: dict[str, Any] = raw_impl if isinstance(raw_impl, dict) else {}
    raw_weights = impl.get("weights")
    weights: dict[str, Any] | None = raw_weights if isinstance(raw_weights, dict) else None
    raw_registry = data.get("registry")
    registry: dict[str, Any] = raw_registry if isinstance(raw_registry, dict) else {}
    raw_env = data.get("environment")
    env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    raw_frameworks = env.get("frameworks")
    frameworks: dict[str, Any] = raw_frameworks if isinstance(raw_frameworks, dict) else {}
    raw_rng = data.get("rng")
    rng: dict[str, Any] = raw_rng if isinstance(raw_rng, dict) else {}
    raw_prov = data.get("provenance")
    prov: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
    raw_ref_set = data.get("reference_set")
    ref_set: dict[str, Any] = raw_ref_set if isinstance(raw_ref_set, dict) else {}
    raw_amendment = data.get("amendment")
    amendment: dict[str, Any] = raw_amendment if isinstance(raw_amendment, dict) else {}
    raw_holdout = data.get("holdout")
    holdout: dict[str, Any] = raw_holdout if isinstance(raw_holdout, dict) else {}
    raw_ref_settings = data.get("reference_settings")
    ref_settings: dict[str, Any] | None = (
        raw_ref_settings if isinstance(raw_ref_settings, dict) else None
    )

    references = []
    for ref in _as_list(data.get("reference")):
        if not isinstance(ref, dict):
            continue
        raw_ident = ref.get("identity")
        ident: dict[str, Any] = raw_ident if isinstance(raw_ident, dict) else {}
        references.append(
            {
                "id": ref.get("id", ""),
                "role": ref.get("role", "comparator"),
                "kind": ref.get("kind", "sealed_dump"),
                "identity": ident,
                "licence": ref.get("licence", ""),
                "in_house": ref.get("in_house"),
                "use_restriction": ref.get("use_restriction"),
                "permitted_use_basis": ref.get("permitted_use_basis"),
            }
        )

    uses = [_use_payload_dict(use) for use in _as_list(data.get("use")) if isinstance(use, dict)]

    tolerances = []
    for tol in _as_list(data.get("tolerance")):
        if not isinstance(tol, dict):
            continue
        raw_be = tol.get("basis_evidence")
        raw_applies = tol.get("applies_to")
        tolerances.append(
            {
                "id": tol.get("id", ""),
                "dtype": tol.get("dtype", "float32"),
                "applies_to": list(raw_applies) if isinstance(raw_applies, list) else [],
                "atol": tol.get("atol"),
                "rtol": tol.get("rtol"),
                "basis": tol.get("basis", "owner_stated"),
                "judgement_id": tol.get("judgement_id"),
                "floor_multiple": tol.get("floor_multiple"),
                "basis_evidence": raw_be if isinstance(raw_be, dict) else None,
            }
        )

    cells = []
    for cell in _as_list(data.get("cell_plan")):
        if not isinstance(cell, dict):
            continue
        raw_inc = cell.get("incompatibility")
        inc_payload = None
        if isinstance(raw_inc, dict):
            raw_fb = raw_inc.get("fallback_use")
            fallback_use: dict[str, Any] | str | None = (
                raw_fb if isinstance(raw_fb, (dict, str)) else None
            )
            inc_payload = {
                "class": raw_inc.get("class", ""),
                "evidence": raw_inc.get("evidence", ""),
                "fallback_use": fallback_use,
                "discrepancy_id": raw_inc.get("discrepancy_id"),
                "behaviour": raw_inc.get("behaviour"),
                "known_from": raw_inc.get("known_from")
                if isinstance(raw_inc.get("known_from"), dict)
                else None,
            }
        raw_knob = cell.get("knob_setting")
        raw_axis = cell.get("axis_value")
        raw_members = cell.get("reference_members")
        raw_assertion = cell.get("input_assertion")
        raw_disc_ids = cell.get("discrepancy_ids")
        cells.append(
            {
                "use_id": cell.get("use_id", ""),
                "component_id": cell.get("component_id", ""),
                "knob_setting": raw_knob if isinstance(raw_knob, dict) else {},
                "axis_value": raw_axis if isinstance(raw_axis, dict) else {},
                "data_tier": cell.get("data_tier", "toy"),
                "pairing": cell.get("pairing", "fixture"),
                "pooling_rule": cell.get("pooling_rule", "all_runs"),
                "tolerance_id": cell.get("tolerance_id"),
                "corpus_sha256": cell.get("corpus_sha256"),
                "exploratory": cell.get("exploratory"),
                "incompatibility": inc_payload,
                "input_class": cell.get("input_class"),
                "input_assertion": raw_assertion if isinstance(raw_assertion, dict) else None,
                "reference_members": raw_members if isinstance(raw_members, dict) else None,
                "discrepancy_id": cell.get("discrepancy_id"),
                "discrepancy_ids": list(raw_disc_ids) if isinstance(raw_disc_ids, list) else [],
                "report_in_scope_refused": cell.get("report_in_scope_refused"),
                "compare_refusal_codes": cell.get("compare_refusal_codes"),
            }
        )

    components = []
    for comp in _as_list(data.get("component")):
        if not isinstance(comp, dict):
            continue
        raw_seam = comp.get("seam")
        raw_ref_seam = comp.get("reference_seam")
        seam: dict[str, Any] | str = raw_seam if isinstance(raw_seam, (dict, str)) else ""
        reference_seam: dict[str, Any] | str | None = (
            raw_ref_seam if isinstance(raw_ref_seam, (dict, str)) else None
        )
        components.append(
            {
                "id": comp.get("id", ""),
                "parent": comp.get("parent", ""),
                "kind": comp.get("kind", "model"),
                "order": comp.get("order", 0),
                "seam": seam,
                "reference_seam": reference_seam,
                "track_node_graph": comp.get("track_node_graph"),
                "precision_partition": comp.get("precision_partition")
                if isinstance(comp.get("precision_partition"), dict)
                else None,
                "precision_qualification": comp.get("precision_qualification")
                if isinstance(comp.get("precision_qualification"), dict)
                else None,
            }
        )

    assumptions = [a for a in _as_list(data.get("assumption")) if isinstance(a, dict)]
    waivers = [w for w in _as_list(data.get("waiver")) if isinstance(w, dict)]
    shared_stages = [s for s in _as_list(data.get("shared_stage")) if isinstance(s, dict)]
    checks = [c for c in _as_list(data.get("check")) if isinstance(c, dict)]
    discrepancies = [
        d
        for d in _as_list(data.get("discrepancy") or data.get("discrepancies"))
        if isinstance(d, dict)
    ]

    raw_rng_uses = rng.get("uses")
    if isinstance(raw_rng_uses, dict):
        rng_uses: dict[str, Any] | list[str] = raw_rng_uses
    elif isinstance(raw_rng_uses, list):
        rng_uses = [str(x) for x in raw_rng_uses]
    else:
        rng_uses = {}
    rng_reserved = {
        "strategy",
        "transform",
        "uses",
        "draw_sites",
        "scheme_mapping",
        "stream_bundle_sha256",
        "judgement_id",
    }
    rng_per_use = {
        str(k): v for k, v in rng.items() if k not in rng_reserved and isinstance(v, dict)
    }
    raw_draw_sites = rng.get("draw_sites")
    raw_scheme = rng.get("scheme_mapping")

    raw_modules = prov.get("modules")
    modules: dict[str, Any] | list[dict[str, Any]] | None
    if isinstance(raw_modules, dict):
        modules = dict(raw_modules)
    elif isinstance(raw_modules, list):
        modules = [m for m in raw_modules if isinstance(m, dict)]
    else:
        modules = None
    prov_top = {
        "modules",
        "spec_sha256",
        "spec_author",
        "implementer_sessions",
        "deny_policy_sha256",
        "level_claimed",
        "verifier_only_toml_sha256",
        "verifier_only_toml_path",
        "verifier_sessions",
        "live_reference",
        "judgement_id",
    }
    sibling_modules = {
        str(k): v for k, v in prov.items() if k not in prov_top and isinstance(v, dict)
    }
    if sibling_modules:
        if isinstance(modules, dict):
            modules = {**sibling_modules, **modules}
        elif modules is None:
            modules = sibling_modules
    raw_vsess = prov.get("verifier_sessions")
    raw_live = prov.get("live_reference")

    raw_alias = data.get("alias_map")
    alias_map: list[dict[str, Any]] | dict[str, Any] | None
    if isinstance(raw_alias, dict):
        alias_map = raw_alias
    elif isinstance(raw_alias, list):
        alias_map = [r for r in raw_alias if isinstance(r, dict)]
    else:
        alias_map = None

    raw_paths = impl.get("paths")
    raw_pool = env.get("pool_critical")
    raw_ours = frameworks.get("ours")
    raw_ref_fw = frameworks.get("reference")
    raw_prior = parity.get("prior_runs")
    raw_sessions = prov.get("implementer_sessions")

    return ParityDeclarationPayload.model_validate(
        {
            "parity_schema_version": parity.get("schema_version", "1.0.0"),
            "parity_record_id": parity.get("record_id", ""),
            "parity_prong": parity.get("prong", "reimplementation"),
            "parity_layer_under_test": parity.get("layer_under_test", "model"),
            "parity_instrumentation": parity.get("instrumentation", "instrumented"),
            "parity_mode": parity.get("mode", "confirmatory"),
            "parity_strictness": parity.get("strictness", "inconclusive_blocks"),
            "parity_prior_runs": list(raw_prior) if isinstance(raw_prior, list) else [],
            "parity_control": bool(parity.get("control", False)),
            "parity_badge_min_tier": parity.get("badge_min_tier", "toy"),
            "parity_supersedes": parity.get("supersedes"),
            "parity_store": parity.get("parity_store"),
            "top_level_parity_store": data.get("parity_store")
            if isinstance(data.get("parity_store"), str)
            else None,
            "implementation_name": impl.get("name", ""),
            "implementation_repo": impl.get("repo", ""),
            "implementation_licence": impl.get("licence", ""),
            "implementation_paths": list(raw_paths) if isinstance(raw_paths, list) else [],
            "implementation_third_party": bool(impl.get("third_party", False)),
            "implementation_loads_trained_parameters": impl.get("loads_trained_parameters"),
            "implementation_weights": weights,
            "registry_id": registry.get("registry_id", ""),
            "registry_drift_status_max_age_days": int(
                registry.get("drift_status_max_age_days", 30)
            ),
            "registry_alias_map_sha256": registry.get("alias_map_sha256"),
            "environment_pool_critical": list(raw_pool) if isinstance(raw_pool, list) else [],
            "environment_frameworks_ours": list(raw_ours) if isinstance(raw_ours, list) else [],
            "environment_frameworks_reference": list(raw_ref_fw)
            if isinstance(raw_ref_fw, list)
            else [],
            "references": references,
            "uses": uses,
            "tolerances": tolerances,
            "cell_plan": cells,
            "components": components,
            "assumptions": assumptions,
            "waivers": waivers,
            "shared_stages": shared_stages,
            "checks": checks,
            "reference_set_authoritative": ref_set.get("authoritative"),
            "reference_set_authority_judgement": ref_set.get("authority_judgement"),
            "reference_settings": ref_settings,
            "amendment_phase": amendment.get("phase"),
            "amendment_reason": amendment.get("reason"),
            "amendment_judgement_id": amendment.get("judgement_id"),
            "amendment_derived_from_observation": amendment.get("derived_from_observation"),
            "holdout_pool": holdout.get("pool"),
            "holdout_permutation": holdout.get("permutation"),
            "holdout_floor": holdout.get("floor"),
            "rng_strategy": rng.get("strategy"),
            "rng_transform": rng.get("transform"),
            "rng_uses": rng_uses,
            "rng_draw_sites": [s for s in raw_draw_sites if isinstance(s, dict)]
            if isinstance(raw_draw_sites, list)
            else [],
            "rng_scheme_mapping": [s for s in raw_scheme if isinstance(s, dict)]
            if isinstance(raw_scheme, list)
            else [],
            "rng_stream_bundle_sha256": rng.get("stream_bundle_sha256"),
            "rng_judgement_id": rng.get("judgement_id"),
            "rng_per_use": rng_per_use,
            "provenance_level_claimed": prov.get("level_claimed"),
            "provenance_spec_sha256": prov.get("spec_sha256"),
            "provenance_spec_author": prov.get("spec_author"),
            "provenance_implementer_sessions": list(raw_sessions)
            if isinstance(raw_sessions, list)
            else [],
            "provenance_deny_policy_sha256": prov.get("deny_policy_sha256"),
            "provenance_verifier_only_toml_path": prov.get("verifier_only_toml_path"),
            "provenance_verifier_only_toml_sha256": prov.get("verifier_only_toml_sha256"),
            "provenance_modules": modules,
            "provenance_judgement_id": prov.get("judgement_id"),
            "provenance_verifier_sessions": list(raw_vsess) if isinstance(raw_vsess, list) else [],
            "provenance_live_reference": raw_live if isinstance(raw_live, dict) else None,
            "discrepancies": discrepancies,
            "alias_map": alias_map,
        }
    )


def author_parity_declaration(
    payload: ParityDeclarationPayload | dict,
    target: Path,
    *,
    force: bool = False,
    actor: str = "cli",
    reason: str = "",
    workspace_root: Path | None = None,
    draft: bool = False,
) -> AuthorResult:
    """Author a parity declaration from a structured payload.

    Follows the claim authoring invariant: unknown-key refusal, render, re-parse via
    ``load_parsed_declaration``, ``validate_declaration``, atomic write, ledger append
    with rollback on :class:`LedgerAppendError`.
    """
    from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
    from bathos.parity.schema import validate_declaration

    if isinstance(payload, dict) and "parity" in payload and "parity_record_id" not in payload:
        try:
            payload = payload_from_declaration_dict(payload)
        except Exception as e:
            return _refusal(
                BathosErrorCode.DOCUMENT_INVALID, [f"payload does not validate: {e}"]
            )

    if not isinstance(payload, ParityDeclarationPayload):
        try:
            payload = ParityDeclarationPayload.model_validate(payload)
        except Exception as e:
            return _refusal(
                BathosErrorCode.DOCUMENT_INVALID, [f"payload does not validate: {e}"]
            )

    stray = unknown_keys(payload)
    if stray:
        return _refusal(
            BathosErrorCode.DOCUMENT_INVALID,
            [f"unrecognised field(s): {', '.join(stray)}"],
            unknown_keys=stray,
        )

    target = Path(target)
    before_sha256: str | None = None
    before_content: bytes | None = None
    if target.exists():
        if not force:
            return _refusal(
                BathosErrorCode.DOCUMENT_CONFLICT,
                [f"a document already exists at {target}"],
            )
        before_content = target.read_bytes()
        before_sha256 = hashlib.sha256(before_content).hexdigest()

    rendered = render_parity_declaration(payload, guidance=False)
    root = Path(workspace_root) if workspace_root else _default_workspace_root(target)

    with tempfile.TemporaryDirectory() as scratch:
        probe = Path(scratch) / (target.name or "declaration.parity.bth.toml")
        probe.write_text(rendered, encoding="utf-8")
        try:
            _raw, parsed = load_parsed_declaration(probe)
        except (ParityDeclareError, ValueError, FileNotFoundError) as e:
            return _refusal(
                BathosErrorCode.DOCUMENT_INVALID,
                [f"rendered document did not parse: {e}"],
            )
        issues = validate_declaration(parsed, allow_draft=draft)

    if issues:
        return AuthorResult(
            ok=False,
            error_code=BathosErrorCode.DOCUMENT_INVALID.value,
            errors=[str(i) for i in issues],
        )

    before_blob_sha = None
    if before_content is not None:
        from bathos.authoring.ledger import stash_blob

        before_blob_sha = stash_blob(before_content, root)

    sha256 = _atomic_write(target, rendered)

    from bathos.authoring.ledger import LedgerAppendError

    try:
        ledger = _record_mutation(
            doc_kind="parity_declaration",
            path=target,
            workspace_root=root,
            before_sha256=before_sha256,
            after_sha256=sha256,
            before_blob_sha=before_blob_sha,
            op="amend" if before_sha256 else "create",
            actor=actor,
            reason=reason,
        )
    except LedgerAppendError as e:
        _rollback(target, before_content)
        return _refusal(BathosErrorCode.DOCUMENT_INVALID, [str(e)])

    return AuthorResult(
        ok=True,
        path=target,
        sha256=sha256,
        ledger_recorded=ledger.recorded,
        ledger_note=ledger.reason,
    )
