"""Parity declaration amendment command (``bth parity amend``, WP04).

Implements Spec 261123 §3.17.1-§3.17.4, §10.2, and §12.2 WP04:
- Derives ``results_seen`` from ``prior_runs``, stored cell-evidence manifests,
  and existing result files; refuses any declared ``results_seen`` field.
- In ``confirmatory`` mode after results exist, refuses any amendment without
  a valid, non-superseded WP14 ``amend`` judgement record in the verified
  judgement chain (``bathos.parity.judgement``) whose ``rationale`` is
  non-empty; also refuses any referenced ``amend`` judgement that is broken,
  superseded, wrong step, or missing required fields.
- Writes the new declaration version with ``parity.supersedes`` and
  ``[amendment]``, stores its content-addressed blob and version metadata in
  the parity store, and appends a hash-chained declaration entry in
  ``bathos.parity.ledger`` superseding the previous entry.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tomlkit

from bathos.catalog import read_runs
from bathos.config import default_catalog_dir
from bathos.errors import AuditUsageError, ParityAmendError
from bathos.parity.amendments_g26 import classify_declaration_diff
from bathos.parity.declare import (
    ParityDeclareError,
    _capture_git_head,
    _check_use_precedents,
    load_declaration_baseline,
    load_parsed_declaration,
)
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.grader import _default_result_path
from bathos.parity.judgement import (
    AMEND_STEP,
    JUDGEMENT_DIRNAME,
    JudgementActor,
    JudgementError,
    JudgementNotFoundError,
    JudgementRecord,
    independence_problem,
    judgement_root,
    load_judgement,
    parse_actor,
    same_agent_rule_scope,
    superseded_by,
    unrecorded_rule,
    verify_judgement_chain,
)
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    ParityLedgerError,
    append_declaration_once,
    latest_per_record,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
)
from bathos.parity.provenance import check_spec_sha256_append_only, extract_spec_sha256_chain
from bathos.parity.schema import AMENDMENT_PHASES, ParityValidationError, validate_declaration
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    atomic_write_json,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.query import list_runs
from bathos.run_clock import watching

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AmendResult:
    """Result of ``bth parity amend``."""

    record_id: str
    declaration_sha256: str
    previous_declaration_sha256: str
    supersedes: str
    head_commit: str
    decl_path: Path
    blob_path: Path
    ledger_entry: ParityLedgerEntry
    results_seen: bool
    judgement_id: str
    reason: str
    derived_from_observation: str
    phase: str = "post_results"
    classified_changes: tuple[dict[str, Any], ...] = ()
    prior_evidence_run_ids: tuple[str, ...] = ()
    evidence_warning: str | None = None


def _resolve_catalog_dir(catalog_dir: Path | str | None) -> Path:
    if catalog_dir is not None:
        return Path(catalog_dir).resolve()
    env_cat = os.environ.get("BTH_CATALOG_DIR", "").strip()
    if env_cat:
        return Path(env_cat).resolve()
    return default_catalog_dir().resolve()


def _resolve_judgement_store_root(
    store: ParityStore,
    judgement_store: Path | str | None,
) -> Path:
    """Resolve the parity store root hosting the WP14 ``judgements/`` chain."""
    if judgement_store is None:
        return store.root
    cand = Path(judgement_store).resolve()
    if (
        cand.name == JUDGEMENT_DIRNAME
        and (cand / "ledger").is_dir()
        and not (judgement_root(cand) / "ledger").is_dir()
    ):
        return cand.parent
    return cand


def _extract_amend_judgement_fields(rec: JudgementRecord) -> tuple[str, str]:
    """Validate a WP14 ``amend`` judgement record and return ``(reason, derived_obs)``."""
    if rec.step != AMEND_STEP:
        raise ParityAmendError(
            f"Judgement {rec.id!r} is not an 'amend' judgement (got step={rec.step!r})"
        )

    rationale = rec.rationale.strip()
    if not rationale:
        raise ParityAmendError(f"Amend judgement {rec.id!r} has an empty rationale/reason")

    observed = rec.amend.get("observed")
    if not isinstance(observed, list) or not observed or not all(isinstance(x, str) and x.strip() for x in observed):
        raise ParityAmendError(
            f"Amend judgement {rec.id!r} requires non-empty 'observed' observation ids"
        )

    evidence = rec.amend.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ParityAmendError(
            f"Amend judgement {rec.id!r} requires non-empty 'evidence' items"
        )
    for idx, item in enumerate(evidence):
        if not isinstance(item, Mapping) or set(item) != {"observation_id", "bears_on"}:
            raise ParityAmendError(
                f"Amend judgement {rec.id!r} evidence[{idx}] must have observation_id and bears_on"
            )
        oid = item.get("observation_id")
        if not isinstance(oid, str) or not oid.strip():
            raise ParityAmendError(
                f"Amend judgement {rec.id!r} evidence[{idx}].observation_id must be non-empty"
            )
        bears = item.get("bears_on")
        if not isinstance(bears, list) or not bears or not all(isinstance(x, str) and x.strip() for x in bears):
            raise ParityAmendError(
                f"Amend judgement {rec.id!r} evidence[{idx}].bears_on must name at least one entry"
            )

    why = rec.amend.get("why_original_wrong")
    if not isinstance(why, str) or not why.strip():
        raise ParityAmendError(f"Amend judgement {rec.id!r} requires non-empty 'why_original_wrong'")

    if not rec.alternatives:
        raise ParityAmendError(f"Amend judgement {rec.id!r} requires at least one alternative")
    for idx, alt in enumerate(rec.alternatives):
        if not alt.get("option", "").strip() or not alt.get("why_set_aside", "").strip():
            raise ParityAmendError(
                f"Amend judgement {rec.id!r} alternatives[{idx}] requires option and why_set_aside"
            )

    obs_candidate = observed[0].strip()
    if not obs_candidate:
        obs_candidate = str(evidence[0]["observation_id"]).strip()

    return rationale, obs_candidate


def _load_amend_judgement(
    j_store_root: Path,
    judgement_id: str,
    *,
    not_actor: JudgementActor | Mapping[str, Any] | None = None,
) -> JudgementRecord | None:
    """Verify the WP14 judgement chain and load/validate *judgement_id*.

    Returns ``None`` only when *judgement_id* is not recorded in a valid chain
    and *not_actor* was not supplied. Tampered chains, wrong steps, superseded
    records, or structural defects always raise :class:`ParityAmendError`.
    """
    try:
        verdict = verify_judgement_chain(j_store_root)
    except (JudgementError, ParityLedgerError, OSError, ValueError) as exc:
        raise ParityAmendError(
            f"Failed to verify judgement chain in {judgement_root(j_store_root)}: {exc}"
        ) from exc
    if not verdict.ok:
        raise ParityAmendError(
            f"Judgement chain in {judgement_root(j_store_root)} is broken at "
            f"{verdict.first_broken}: {verdict.reason}"
        )

    try:
        rec = load_judgement(j_store_root, judgement_id)
    except JudgementNotFoundError:
        return None
    except (JudgementError, ParityLedgerError, OSError, ValueError) as exc:
        raise ParityAmendError(str(exc)) from exc

    try:
        newer = superseded_by(j_store_root, judgement_id)
    except (JudgementError, ParityLedgerError, OSError, ValueError) as exc:
        raise ParityAmendError(str(exc)) from exc
    if newer is not None:
        raise ParityAmendError(
            f"Amend judgement {judgement_id!r} is superseded by {newer}"
        )

    if not rec.rationale.strip():
        raise ParityAmendError(f"Amend judgement {rec.id!r} has an empty rationale/reason")

    if not_actor is not None:
        try:
            actor_dict = not_actor.to_dict() if isinstance(not_actor, JudgementActor) else not_actor
            other = parse_actor(actor_dict)
        except (JudgementError, ValueError, TypeError) as exc:
            raise ParityAmendError(str(exc)) from exc
        why = independence_problem(rec.actor, other)
        if why:
            raise ParityAmendError(
                f"Judgement {rec.id!r} is by the same actor as the one it must differ from ({why})"
            )

    return rec


def _derive_results_seen(
    *,
    declaration: Mapping[str, Any],
    store: ParityStore,
    record_id: str,
    result_path: Path,
) -> bool:
    """Derive ``results_seen`` (§3.17.1) from prior_runs, stored cell evidence, or result JSON."""
    prior_runs = declaration.get("parity", {}).get("prior_runs", [])
    if isinstance(prior_runs, list) and len(prior_runs) > 0:
        return True
    if load_cell_evidence_for_record(store, record_id):
        return True
    if result_path.is_file():
        try:
            res_obj = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            res_obj = None
        if isinstance(res_obj, Mapping):
            if res_obj.get("results_seen") is True:
                return True
            ev_runs = res_obj.get("evidence_runs")
            if isinstance(ev_runs, list) and len(ev_runs) > 0:
                return True
    return False


def _collect_prior_evidence_runs(
    *,
    store: ParityStore,
    catalog_dir: Path,
    record_id: str,
    declaration: Mapping[str, Any],
    result_path: Path,
    new_sha: str,
    prev_decl_sha: str,
) -> tuple[str, ...]:
    """Return existing evidence run IDs tied to a prior declaration SHA (#4156).

    Those runs will grade as ``not_run`` / ``ordering_other_version`` under *new_sha*
    until re-run under the amended declaration or superseded.
    """
    if new_sha == prev_decl_sha:
        return ()

    manifest_run_ids: set[str] = set()
    for m in load_cell_evidence_for_record(store, record_id):
        rid = str(m.get("run_id") or "").strip()
        if rid:
            manifest_run_ids.add(rid)

    run_decl_shas: dict[str, str] = {}
    superseded_run_ids: set[str] = set()

    if result_path.is_file():
        try:
            res_obj = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            res_obj = None
        if isinstance(res_obj, Mapping):
            for sup_rid in res_obj.get("superseded_run_ids") or ():
                if isinstance(sup_rid, str) and sup_rid.strip():
                    superseded_run_ids.add(sup_rid.strip())
            for ev in res_obj.get("evidence_runs") or ():
                if not isinstance(ev, Mapping):
                    continue
                ev_rid = str(ev.get("run_id") or "").strip()
                if not ev_rid:
                    continue
                if ev.get("validity_state") == "superseded":
                    superseded_run_ids.add(ev_rid)
                    continue
                ev_sha = str(ev.get("declaration_blob_sha256") or "").strip()
                if ev_sha:
                    run_decl_shas[ev_rid] = ev_sha

    if catalog_dir.is_dir():
        try:
            for run in list_runs(catalog_dir, limit=10_000, include_superseded=True):
                rid = str(getattr(run, "id", "") or "").strip()
                sha = str(getattr(run, "declaration_blob_sha256", "") or "").strip()
                if rid and sha:
                    run_decl_shas[rid] = sha
        except Exception as exc:
            logger.debug("Warm list_runs scan skipped during amend for %s: %s", record_id, exc)
        try:
            for run in read_runs(catalog_dir):
                rid = str(getattr(run, "id", "") or "").strip()
                sha = str(getattr(run, "declaration_blob_sha256", "") or "").strip()
                if rid and sha:
                    run_decl_shas[rid] = sha
        except Exception as exc:
            logger.debug("Cool read_runs scan skipped during amend for %s: %s", record_id, exc)

    affected: set[str] = set()
    for rid in manifest_run_ids:
        if rid in superseded_run_ids:
            continue
        cited = run_decl_shas.get(rid)
        if cited == new_sha:
            continue
        affected.add(rid)

    for rid, cited in run_decl_shas.items():
        if rid in superseded_run_ids:
            continue
        if cited == prev_decl_sha and rid in manifest_run_ids:
            affected.add(rid)

    prior_runs = declaration.get("parity", {}).get("prior_runs", [])
    if isinstance(prior_runs, list):
        for pr in prior_runs:
            if isinstance(pr, str) and pr.strip() and pr.strip() not in superseded_run_ids:
                affected.add(pr.strip())

    return tuple(sorted(affected))


def _refuse_replaced_spec_chain(
    store: ParityStore, prev_decl_sha: str, data: Mapping[str, Any], label: str
) -> None:
    """Refuse an amendment that does not keep the declared ``spec_sha256`` chain as a prefix."""
    if not store.has(prev_decl_sha):
        return
    prior = tomllib.loads(store.get_bytes(prev_decl_sha).decode("utf-8"))
    issues = check_spec_sha256_append_only(
        extract_spec_sha256_chain(prior),
        extract_spec_sha256_chain(data),
        prior_label=f"superseded declaration {label}",
    )
    if issues:
        raise ParityValidationError(issues)


def _has_declared_results_seen(data: Mapping[str, Any]) -> bool:
    if "results_seen" in data:
        return True
    parity = data.get("parity")
    if isinstance(parity, Mapping) and "results_seen" in parity:
        return True
    amendment = data.get("amendment")
    return isinstance(amendment, Mapping) and "results_seen" in amendment


def _under_project_rule(fn: Callable[..., AmendResult]) -> Callable[..., AmendResult]:
    """Check amend independence under the rule of the declaration's project (never a looser one)."""

    @functools.wraps(fn)
    def amended(decl_path: Path | str, **kwargs: Any) -> AmendResult:
        with same_agent_rule_scope(unrecorded_rule(Path(decl_path).resolve().parent)):
            return fn(decl_path, **kwargs)

    return amended


@watching()
@_under_project_rule
def amend_parity_record(
    decl_path: Path | str,
    *,
    judgement_id: str | None = None,
    reason: str | None = None,
    derived_from_observation: str | None = None,
    phase: str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    output_path: Path | str | None = None,
    judgement_store: Path | str | None = None,
    result_path: Path | str | None = None,
    not_actor: JudgementActor | Mapping[str, Any] | None = None,
) -> AmendResult:
    """Write a new amended declaration version and append its superseding ledger entry (WP04)."""
    if catalog_dir is not None:
        raw_cat = str(catalog_dir).strip()
        if not raw_cat:
            raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
        cat_check = Path(raw_cat).resolve()
        if not cat_check.is_dir():
            raise AuditUsageError(f"Catalog directory not found: {cat_check}")
    cat_dir = _resolve_catalog_dir(catalog_dir)
    dpath = Path(decl_path).resolve()
    if result_path is not None:
        raw_rp = str(result_path).strip()
        if not raw_rp:
            raise AuditUsageError("Result path must not be empty (--result-path)")
        explicit_res_path = Path(raw_rp).resolve()
        if not explicit_res_path.is_file():
            raise AuditUsageError(f"Result path not found or not a file: {explicit_res_path}")
    try:
        raw_bytes, data = load_parsed_declaration(dpath)
    except ParityDeclareError as exc:
        raise ParityAmendError(str(exc)) from exc

    if _has_declared_results_seen(data):
        issues = validate_declaration(data, allow_draft=False)
        raise ParityValidationError(issues)

    parity_sec = data.get("parity")
    if not isinstance(parity_sec, Mapping):
        raise ParityValidationError(validate_declaration(data, allow_draft=False))

    if phase is not None:
        if not isinstance(phase, str) or not phase.strip():
            raise ParityAmendError("Amendment phase must not be empty or whitespace")
        requested_phase: str | None = phase.strip()
        if requested_phase not in AMENDMENT_PHASES:
            raise ParityAmendError(
                f"Invalid amendment phase {requested_phase!r}; expected one of {sorted(AMENDMENT_PHASES)}"
            )
    else:
        requested_phase = None

    record_id = validate_safe_store_segment(str(parity_sec.get("record_id", "")), "record_id")
    mode = str(parity_sec.get("mode", "")).strip()

    if parity_store is not None and not str(parity_store).strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    explicit_store = (
        parity_store is not None
        and bool(str(parity_store).strip())
        and str(parity_store).strip().lower() != "none"
    )
    store, _store_res = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(dpath))
    if explicit_store and not store.root.is_dir():
        raise AuditUsageError(f"Parity store directory not found: {store.root}")
    j_store_root = _resolve_judgement_store_root(store, judgement_store)
    res_path = Path(result_path).resolve() if result_path is not None else _default_result_path(dpath)

    results_seen = _derive_results_seen(
        declaration=data,
        store=store,
        record_id=record_id,
        result_path=res_path,
    )

    if mode == "confirmatory" and results_seen and requested_phase == "pre_results":
        raise ParityAmendError(
            "Cannot create a 'pre_results' amendment after results exist in confirmatory mode"
        )

    raw_am = data.get("amendment")
    existing_am: Mapping[str, Any] = raw_am if isinstance(raw_am, Mapping) else {}
    eff_judgement_id = (
        judgement_id.strip()
        if isinstance(judgement_id, str)
        else str(existing_am.get("judgement_id", "")).strip()
    )
    if reason is not None and not str(reason).strip():
        raise ParityAmendError("Amendment reason must not be empty or whitespace")

    eff_reason = (
        reason.strip()
        if reason is not None
        else (str(existing_am["reason"]).strip() if isinstance(existing_am.get("reason"), str) else "")
    )
    eff_obs = (
        derived_from_observation.strip()
        if isinstance(derived_from_observation, str)
        else str(existing_am.get("derived_from_observation", "")).strip()
    )

    has_post_results_judgement = False
    if eff_judgement_id:
        judgement_rec = _load_amend_judgement(
            j_store_root,
            eff_judgement_id,
            not_actor=not_actor,
        )
        if judgement_rec is not None:
            if not results_seen and requested_phase != "post_results":
                try:
                    j_reason, j_obs = _extract_amend_judgement_fields(judgement_rec)
                except ParityAmendError:
                    if not eff_reason:
                        eff_reason = judgement_rec.rationale.strip()
                else:
                    has_post_results_judgement = True
                    if not eff_reason:
                        eff_reason = j_reason
                    if not eff_obs and j_obs:
                        eff_obs = j_obs
            else:
                j_reason, j_obs = _extract_amend_judgement_fields(judgement_rec)
                has_post_results_judgement = True
                if not eff_reason:
                    eff_reason = j_reason
                if not eff_obs and j_obs:
                    eff_obs = j_obs
        elif (mode == "confirmatory" and results_seen) or not results_seen or not_actor is not None:
            raise ParityAmendError(
                f"Amendment requires a valid recorded judgement (judgement_id {eff_judgement_id!r} not found)"
            )
    elif mode == "confirmatory" and results_seen:
        raise ParityAmendError(
            "Amendment after results in confirmatory mode requires an 'amend' judgement (--judgement-id)"
        )

    if results_seen:
        eff_phase = requested_phase or "post_results"
    elif requested_phase is not None:
        eff_phase = requested_phase
    else:
        eff_phase = "post_results" if has_post_results_judgement else "pre_results"

    if mode == "confirmatory" and eff_phase == "post_results" and not eff_judgement_id:
        raise ParityAmendError(
            "Confirmatory declaration [amendment] with phase='post_results' requires a non-empty judgement_id"
        )

    if not eff_reason:
        raise ParityAmendError("Amendment requires a non-empty reason")

    entries = read_entries(store.root)
    latest_for_rec = latest_per_record(entries).get(record_id)
    latest_decl_entry = max(
        (e for e in entries if e.record_id == record_id and e.kind == KIND_DECLARATION),
        key=lambda e: e.entry_id,
        default=None,
    )
    first_meta, _first_decl = load_declaration_baseline(store, record_id)
    prev_decl_sha: str | None = None
    if latest_decl_entry is not None:
        prev_decl_sha = latest_decl_entry.declaration_sha256
    elif latest_for_rec is not None:
        prev_decl_sha = latest_for_rec.declaration_sha256
    elif first_meta is not None:
        prev_decl_sha = str(first_meta["declaration_sha256"])

    if not prev_decl_sha:
        raise ParityAmendError(
            f"Record {record_id!r} has no prior declaration in store {store.root}; "
            "run 'bth parity declare' first"
        )

    supersedes_ref = f"{record_id}@{prev_decl_sha[:12]}"

    _refuse_replaced_spec_chain(store, prev_decl_sha, data, supersedes_ref)

    doc = tomlkit.parse(raw_bytes.decode("utf-8"))
    parity_tbl: Any = doc["parity"]
    parity_tbl["supersedes"] = supersedes_ref

    am_table = tomlkit.table()
    am_table["phase"] = eff_phase
    am_table["reason"] = eff_reason
    if eff_judgement_id:
        am_table["judgement_id"] = eff_judgement_id
    if eff_obs:
        am_table["derived_from_observation"] = eff_obs
    doc["amendment"] = am_table

    updated_text = tomlkit.dumps(doc)
    updated_data = tomllib.loads(updated_text)
    issues = validate_declaration(updated_data, allow_draft=False)
    if issues:
        raise ParityValidationError(issues)
    _check_use_precedents(updated_data, store)

    target_path = Path(output_path).resolve() if output_path is not None else dpath
    head_dir = Path(repo_root).resolve() if repo_root is not None else target_path.parent
    try:
        head_commit = _capture_git_head(head_dir)
    except ParityDeclareError as exc:
        raise ParityAmendError(str(exc)) from exc

    updated_bytes = updated_text.encode("utf-8")
    atomic_write_bytes(target_path, updated_bytes)

    new_sha = store.put_bytes(updated_bytes)
    blob_path = store.blob_path(new_sha)

    decl_root = (store.root / "declarations").resolve()
    decl_dir = (decl_root / record_id).resolve()
    if decl_root not in decl_dir.parents:
        raise ParityAmendError(f"record_id escapes declarations directory: {record_id!r}")
    version_meta_path = decl_dir / f"{new_sha}.json"
    meta_payload = {
        "record_id": record_id,
        "declaration_sha256": new_sha,
        "head_commit": head_commit,
        "declared_at": datetime.now(UTC).isoformat(),
        "source_path": str(target_path),
        "supersedes": supersedes_ref,
        "amendment": {
            "phase": eff_phase,
            "reason": eff_reason,
            **({"judgement_id": eff_judgement_id} if eff_judgement_id else {}),
            **({"derived_from_observation": eff_obs} if eff_obs else {}),
        },
    }
    if version_meta_path.is_file():
        ledger_payload = json.loads(version_meta_path.read_text(encoding="utf-8"))
    else:
        atomic_write_json(version_meta_path, meta_payload)
        ledger_payload = meta_payload

    ledger_entry = append_declaration_once(
        store.root,
        record_id=record_id,
        declaration_sha256=new_sha,
        pair_key=pair_key_string(pair_identity_key(updated_data)),
        payload=ledger_payload,
        store=store,
    )
    if ledger_entry is None:
        refreshed = [
            e
            for e in read_entries(store.root)
            if e.kind == KIND_DECLARATION and e.record_id == record_id and e.declaration_sha256 == new_sha
        ]
        if not refreshed:
            raise ParityAmendError(
                f"Failed to locate ledger entry for {record_id!r} ({new_sha[:12]}) after amend"
            )
        ledger_entry = refreshed[-1]
    refresh_index(store.root, persist=True, store=store)

    classified: tuple[dict[str, Any], ...] = ()
    if store.has(prev_decl_sha):
        try:
            prev_data = tomllib.loads(store.get_bytes(prev_decl_sha).decode("utf-8"))
            classified = tuple(ent.to_dict() for ent in classify_declaration_diff(prev_data, updated_data))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            classified = ()

    prior_evidence_run_ids = _collect_prior_evidence_runs(
        store=store,
        catalog_dir=cat_dir,
        record_id=record_id,
        declaration=updated_data,
        result_path=res_path,
        new_sha=new_sha,
        prev_decl_sha=prev_decl_sha,
    )
    evidence_warning: str | None = None
    if prior_evidence_run_ids:
        evidence_warning = (
            f"WARNING: {len(prior_evidence_run_ids)} existing evidence run(s) "
            f"({', '.join(prior_evidence_run_ids)}) cite prior declaration {prev_decl_sha[:12]} "
            f"and will grade as not_run / ordering_other_version under amended declaration "
            f"{new_sha[:12]}; re-run under the new declaration or supersede them."
        )

    return AmendResult(
        record_id=record_id,
        declaration_sha256=new_sha,
        previous_declaration_sha256=prev_decl_sha,
        supersedes=supersedes_ref,
        head_commit=head_commit,
        decl_path=target_path,
        blob_path=blob_path,
        ledger_entry=ledger_entry,
        results_seen=results_seen,
        judgement_id=eff_judgement_id,
        reason=eff_reason,
        derived_from_observation=eff_obs,
        phase=eff_phase,
        classified_changes=classified,
        prior_evidence_run_ids=prior_evidence_run_ids,
        evidence_warning=evidence_warning,
    )
