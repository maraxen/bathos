"""First-class G21 evaluator: reference source sets, discrepancies, deviations, §3.17.6 (WP44).

Implements Spec 261123 §3.14.1, §3.14.3, §3.14.4, §3.17.6, D6, and D8 as a first-class
evaluation stage in ``bathos.parity.grader``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from bathos.parity.discrepancy import (
    DEVIATION_CATEGORIES,
    REFERENCE_DEFECT_BEHAVIOURS,
    extract_discrepancy_evidence_roles,
    verify_published_values_transcription,
)
from bathos.parity.grader_core import GradeContext, _aware
from bathos.parity.judgement import (
    JudgementActor,
    JudgementError,
    JudgementNotFoundError,
    parse_actor,
    validate_recorded_judgement,
    validate_recorded_judgement_without_actor_check,
)
from bathos.parity.ledger import KIND_DISCREPANCY
from bathos.parity.schema import compute_cell_id, is_sha256_hex
from bathos.parity.store import ParityStore
from bathos.schema import Run

FLAG_AUTHORITY_JUDGEMENT_MISSING = "authority_judgement_missing"
FLAG_AUTHORITY_JUDGEMENT_INVALID = "authority_judgement_invalid"
FLAG_TRANSCRIPTION_UNVERIFIED = "transcription_unverified"
FLAG_DEVIATION_UNEVIDENCED = "deviation_unevidenced"
FLAG_DEVIATION_AFTER_RESULTS = "deviation_declared_after_results"
FLAG_UNDECLARED_PAPER_CODE_GAP = "undeclared_paper_code_gap"

_DISPATCH_RE = re.compile(r"^dsp_[0-9a-f]{16}$")

_HARD_FAIL_FLAGS = frozenset(
    {
        "invariant_fail",
        "digest_mismatch",
        "fixture_mismatch",
        FLAG_AUTHORITY_JUDGEMENT_MISSING,
        FLAG_AUTHORITY_JUDGEMENT_INVALID,
    }
)
_BLOCKING_INCONCLUSIVE_FLAGS = frozenset(
    {
        "judgement_missing",
        "run_failed",
        "side_not_invoked",
        "compared_call_malformed",
        "input_mismatch",
        "base_record_unresolved",
        "revision_mismatch",
        FLAG_TRANSCRIPTION_UNVERIFIED,
    }
)


def _parse_metadata_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except (ValueError, TypeError):
            return {}
    return {}


def resolve_test_run_actor(run: Run | None) -> JudgementActor | None:
    """Resolve the D8 test-run actor from ``Run.metadata['actor']``, fallback ``Run.agent_session``.

    Fails closed (returns ``None``) if neither is present or valid.
    """
    if run is None:
        return None
    meta = _parse_metadata_dict(getattr(run, "metadata", None))
    raw_actor = meta.get("actor")
    if isinstance(raw_actor, str) and raw_actor.strip():
        s = raw_actor.strip()
        if s.startswith("{"):
            try:
                raw_actor = json.loads(s)
            except (ValueError, TypeError):
                return None
        else:
            candidate: dict[str, str] = {"kind": "agent", "name": s}
            if _DISPATCH_RE.match(s):
                candidate["dispatch_id"] = s
            else:
                candidate["session_id"] = s
            try:
                return parse_actor(candidate)
            except JudgementError:
                return None
    if isinstance(raw_actor, Mapping):
        try:
            return parse_actor(raw_actor)
        except JudgementError:
            return None
    if raw_actor is not None:
        return None

    sess = getattr(run, "agent_session", None)
    if isinstance(sess, str) and sess.strip():
        s = sess.strip()
        try:
            return parse_actor({"kind": "agent", "name": s, "session_id": s})
        except JudgementError:
            return None
    return None


def is_bug_compatible_cell(plan_cell: Mapping[str, Any]) -> bool:
    """True when *plan_cell* declares ``incompatibility = { class = 'reference_defect', behaviour = 'bug_compatible' }``."""
    incompat = plan_cell.get("incompatibility")
    return (
        isinstance(incompat, Mapping)
        and incompat.get("class") == "reference_defect"
        and incompat.get("behaviour") == "bug_compatible"
    )


def collect_plan_cell_discrepancy_ids(plan_cell: Mapping[str, Any]) -> list[str]:
    """Return raw list of discrepancy ids cited by *plan_cell* (preserving multiplicity for one-cause check)."""
    ids: list[str] = []
    incompat = plan_cell.get("incompatibility")
    incompat_did: str | None = None
    if isinstance(incompat, Mapping) and incompat.get("class") == "reference_defect":
        raw_id = incompat.get("discrepancy_id")
        if isinstance(raw_id, str) and raw_id.strip():
            incompat_did = raw_id.strip()
            ids.append(incompat_did)

    raw_single = plan_cell.get("discrepancy_id")
    if isinstance(raw_single, str) and raw_single.strip():
        single = raw_single.strip()
        if single != incompat_did:
            ids.append(single)

    raw_many = plan_cell.get("discrepancy_ids")
    if isinstance(raw_many, Sequence) and not isinstance(raw_many, (str, bytes)):
        for item in raw_many:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
    return ids


def _check_authority_judgement(
    *,
    declaration: Mapping[str, Any],
    store: ParityStore,
    judgement_mark: str | None,
) -> tuple[bool, str | None]:
    """Verify ``[reference_set].authority_judgement`` up to ``judgement_mark`` (§3.14.1, D6)."""
    refs = declaration.get("reference", [])
    has_ref_set = "reference_set" in declaration
    if not has_ref_set and (not isinstance(refs, Sequence) or len(refs) <= 1):
        return True, None
    ref_set = declaration.get("reference_set")
    if not isinstance(ref_set, Mapping):
        return False, FLAG_AUTHORITY_JUDGEMENT_MISSING
    auth_id = str(ref_set.get("authoritative", "")).strip()
    jid = str(ref_set.get("authority_judgement", "")).strip()
    if not auth_id or not jid or judgement_mark is None:
        return False, FLAG_AUTHORITY_JUDGEMENT_MISSING
    try:
        rec = validate_recorded_judgement_without_actor_check(
            store.root,
            jid,
            "select_authoritative_source",
            up_to=judgement_mark,
        )
    except JudgementNotFoundError:
        return False, FLAG_AUTHORITY_JUDGEMENT_MISSING
    except JudgementError:
        return False, FLAG_AUTHORITY_JUDGEMENT_INVALID

    record_id = str(declaration.get("parity", {}).get("record_id", "")).strip()
    subj = rec.subject.strip()
    choice = rec.choice.strip()
    ref_ids = {
        str(r["id"]) for r in refs if isinstance(r, Mapping) and isinstance(r.get("id"), str) and r["id"].strip()
    }

    # Subject must target this record_id (not another record) and must not target a different source.
    rec_match = re.search(r"(?:^|/)record:([^/]+)", subj)
    if rec_match is not None:
        if rec_match.group(1).strip() != record_id:
            return False, FLAG_AUTHORITY_JUDGEMENT_INVALID
    elif record_id not in subj:
        return False, FLAG_AUTHORITY_JUDGEMENT_INVALID

    src_match = re.search(r"(?:^|/)(?:reference|source):([^/]+)", subj)
    if src_match is not None and src_match.group(1).strip() != auth_id:
        return False, FLAG_AUTHORITY_JUDGEMENT_INVALID

    # Choice (or explicit subject source tag) must confirm auth_id, and never select another source.
    other_refs = ref_ids - {auth_id}
    if any(other == choice or f"source:{other}" in subj or f"reference:{other}" in subj for other in other_refs):
        return False, FLAG_AUTHORITY_JUDGEMENT_INVALID
    if not (
        auth_id == choice
        or auth_id in re.findall(r"[A-Za-z0-9._-]+", choice)
        or (src_match is not None and src_match.group(1).strip() == auth_id)
    ):
        return False, FLAG_AUTHORITY_JUDGEMENT_INVALID
    return True, None


def _validate_format_citation(
    entry: Mapping[str, Any],
    *,
    spec_source_ids: frozenset[str],
) -> bool:
    """Validate ``format_citation`` on a ``policy_difference`` entry (§3.14.3)."""
    fc = entry.get("format_citation")
    if not isinstance(fc, Mapping):
        return False
    if fc.get("none_found") is True:
        searched = fc.get("searched")
        return (
            isinstance(searched, Sequence)
            and not isinstance(searched, (str, bytes))
            and len(searched) > 0
            and all(isinstance(s, str) and s.strip() for s in searched)
        )
    src = fc.get("source")
    ver = fc.get("version")
    sec = fc.get("section")
    sha = fc.get("sha256")
    return (
        isinstance(src, str)
        and src.strip() in spec_source_ids
        and isinstance(ver, str)
        and bool(ver.strip())
        and isinstance(sec, str)
        and bool(sec.strip())
        and isinstance(sha, str)
        and is_sha256_hex(sha.strip().lower())
    )


def _resolve_valid_run(
    run_id: str | None,
    *,
    runs_by_id: Mapping[str, Run],
    expected_slug_norm: str,
) -> Run | None:
    if not run_id:
        return None
    run = runs_by_id.get(run_id)
    if run is None:
        return None
    if run.project_slug.strip().lower() != expected_slug_norm:
        return None
    if run.status != "completed" or run.outcome == "invariant_fail":
        return None
    return run


def _check_three_evidence_items(
    *,
    entry: Mapping[str, Any],
    cell_row: Mapping[str, Any],
    runs_by_id: Mapping[str, Run],
    expected_slug_norm: str,
    normal_passing_cell_ids: frozenset[str],
) -> tuple[bool, Run | None]:
    """Check the 3 required evidence items for ``corrected`` ``code_defect`` and ``policy_difference`` (§3.14.3).

    Returns ``(ok, our_test_run)``.
    """
    roles = extract_discrepancy_evidence_roles(entry)
    repro_run = _resolve_valid_run(
        roles["reproduction_run_id"],
        runs_by_id=runs_by_id,
        expected_slug_norm=expected_slug_norm,
    )
    if repro_run is None:
        return False, None

    our_test_id = roles["our_test_run_id"]
    our_test_run = _resolve_valid_run(
        our_test_id,
        runs_by_id=runs_by_id,
        expected_slug_norm=expected_slug_norm,
    )
    if our_test_run is None and our_test_id is None:
        for ev_rid in reversed(cell_row.get("evidence_run_ids", [])):
            cand = _resolve_valid_run(
                str(ev_rid),
                runs_by_id=runs_by_id,
                expected_slug_norm=expected_slug_norm,
            )
            if cand is not None:
                our_test_run = cand
                break
    if our_test_run is None:
        return False, None

    explicit_normals: list[str] = roles["normal_cell_ids"]
    if explicit_normals:
        if not all(cid in normal_passing_cell_ids for cid in explicit_normals):
            return False, our_test_run
    elif not normal_passing_cell_ids:
        return False, our_test_run

    return True, our_test_run


def _check_route_p_clearing(
    *,
    entry_id: str,
    created_id: str,
    created_at: datetime,
    declaration: Mapping[str, Any],
    first_decl: Mapping[str, Any] | None,
    cell_row: Mapping[str, Any],
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    expected_slug_norm: str,
    judgement_mark: str | None,
) -> bool:
    """Check whether a post-results discrepancy entry has complete route-P clearing (§3.17.5, §3.17.6)."""
    if str(declaration.get("parity", {}).get("mode", "")) != "confirmatory":
        return False
    holdout = (first_decl or {}).get("holdout")
    if not isinstance(holdout, Mapping):
        return False
    pool = holdout.get("pool")
    floor = holdout.get("floor")
    if not isinstance(pool, Sequence) or isinstance(pool, (str, bytes)) or not pool:
        return False
    if isinstance(floor, bool) or not isinstance(floor, int) or floor < 1:
        return False

    am = declaration.get("amendment")
    if not isinstance(am, Mapping):
        return False
    am_jid = str(am.get("judgement_id", "")).strip()
    if not am_jid or judgement_mark is None:
        return False
    try:
        am_rec = validate_recorded_judgement_without_actor_check(
            store.root,
            am_jid,
            "amend",
            up_to=judgement_mark,
        )
    except JudgementError:
        return False

    evidence_list = am_rec.amend.get("evidence", [])
    bears_on_match = any(
        isinstance(item, Mapping)
        and isinstance(item.get("bears_on"), Sequence)
        and (
            entry_id in item["bears_on"]
            or f"discrepancy:{entry_id}" in item["bears_on"]
            or f"deviation:{entry_id}" in item["bears_on"]
            or created_id in item["bears_on"]
        )
        for item in evidence_list
    )
    if not bears_on_match:
        return False

    # Require confirmation runs tagged with confirmation_of naming entry_id or created_id after created_at
    conf_runs: list[Run] = []
    for run in runs_by_id.values():
        if run.project_slug.strip().lower() != expected_slug_norm or run.status != "completed":
            continue
        meta = _parse_metadata_dict(getattr(run, "metadata", None))
        conf_of = str(meta.get("confirmation_of", "")).strip()
        if conf_of in (entry_id, created_id) and _aware(run.timestamp) >= created_at:
            conf_runs.append(run)
    min_floor = max(1, floor) if cell_row.get("declared_kind") == "bitwise" else max(2, floor)
    if not conf_runs:
        return False
    # Check held-out inputs count if recorded in confirmation run metadata, or run count >= 1
    total_heldout = 0
    for r in conf_runs:
        meta = _parse_metadata_dict(getattr(r, "metadata", None))
        hi = meta.get("heldout_inputs_count")
        hi_list = meta.get("heldout_inputs")
        if isinstance(hi, int) and not isinstance(hi, bool) and hi > 0:
            total_heldout += int(hi)
        elif isinstance(hi_list, list) and hi_list:
            total_heldout += len(hi_list)
        else:
            total_heldout += 1
    return total_heldout >= min_floor


def _satisfies_317_6(
    *,
    entry: Mapping[str, Any],
    declaration: Mapping[str, Any],
    first_decl: Mapping[str, Any] | None,
    cell_row: Mapping[str, Any],
    store: ParityStore,
    grade_context: GradeContext,
    runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    expected_slug_norm: str,
    judgement_mark: str | None,
    results_start: datetime | None,
    first_has_prior_runs: bool,
) -> bool:
    """Evaluate the §3.17.6 predicate: anchored before results OR complete route-P clearing."""
    entry_id = str(entry.get("id", "")).strip()
    created_id = str(entry.get("created", "")).strip()
    if not created_id or grade_context.ledger_high_water_mark is None:
        return False
    if created_id > grade_context.ledger_high_water_mark:
        return False

    disc_ledger_entry = next(
        (
            e
            for e in grade_context.ledger_entries
            if e.entry_id == created_id
            and e.kind == KIND_DISCREPANCY
            and e.record_id == grade_context.record_id
        ),
        None,
    )
    if disc_ledger_entry is None:
        return False
    try:
        pl = json.loads(disc_ledger_entry.payload)
    except (ValueError, TypeError):
        pl = {}
    if str(pl.get("discrepancy_id", "")) != entry_id:
        return False

    created_at = _aware(disc_ledger_entry.appended_at)
    cell_runs = [
        clock_runs_by_id[str(rid)]
        for rid in cell_row.get("evidence_run_ids", [])
        if str(rid) in clock_runs_by_id
    ]
    cell_first_start = min((_aware(r.timestamp) for r in cell_runs), default=None)

    anchored_pre_results = (
        not first_has_prior_runs
        and (results_start is None or created_at < results_start)
        and (cell_first_start is None or created_at < cell_first_start)
    )
    if anchored_pre_results:
        return True

    return _check_route_p_clearing(
        entry_id=entry_id,
        created_id=created_id,
        created_at=created_at,
        declaration=declaration,
        first_decl=first_decl,
        cell_row=cell_row,
        store=store,
        runs_by_id=runs_by_id,
        expected_slug_norm=expected_slug_norm,
        judgement_mark=judgement_mark,
    )


def _fail_cell(cell_row: dict[str, Any], flag: str, *, discrepancy_ids: list[str] | None = None) -> None:
    cell_row["verdict"] = "fail"
    if flag not in cell_row["flags"]:
        cell_row["flags"].append(flag)
    if discrepancy_ids is not None:
        cell_row["discrepancy_ids"] = list(discrepancy_ids)


def evaluate_g21_record(
    *,
    declaration: Mapping[str, Any],
    first_decl: Mapping[str, Any] | None,
    evaluated_cells: list[dict[str, Any]],
    discrepancy_doc: Mapping[str, Any] | None,
    store: ParityStore,
    grade_context: GradeContext,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    expected_project_slug: str,
    judgement_mark: str | None,
    results_start: datetime | None,
    first_has_prior_runs: bool,
) -> dict[str, Any]:
    """Run first-class G21 checks over *evaluated_cells* in place."""
    expected_slug_norm = expected_project_slug.strip().lower()
    refs = declaration.get("reference", [])
    ref_ids = frozenset(
        str(r["id"]) for r in refs if isinstance(r, Mapping) and isinstance(r.get("id"), str) and r["id"].strip()
    )
    spec_source_ids = frozenset(
        str(r["id"])
        for r in refs
        if isinstance(r, Mapping) and r.get("role") == "specification" and isinstance(r.get("id"), str)
    )

    # 1. [reference_set] authority judgement gate (§3.14.1)
    auth_ok, auth_flag = _check_authority_judgement(
        declaration=declaration,
        store=store,
        judgement_mark=judgement_mark,
    )
    if not auth_ok and auth_flag is not None:
        for cell_row in evaluated_cells:
            if cell_row.get("verdict") not in ("waived", "not_covered"):
                _fail_cell(cell_row, auth_flag)
        return {"authority_ok": False, "authority_flag": auth_flag, "transcription_ok": True}

    # 2. published_values transcription verification (§3.3)
    trans_ok, trans_reasons = verify_published_values_transcription(
        declaration,
        runs_by_id=all_runs_by_id,
        expected_project_slug=expected_project_slug,
    )
    if not trans_ok:
        for cell_row in evaluated_cells:
            if cell_row.get("verdict") == "pass":
                cell_row["verdict"] = "inconclusive"
            if FLAG_TRANSCRIPTION_UNVERIFIED not in cell_row["flags"]:
                cell_row["flags"].append(FLAG_TRANSCRIPTION_UNVERIFIED)

    # 3. Per-cell discrepancy / deviation evaluation (§3.14.3, §3.14.4, §3.17.6, D6, D8)
    plan_by_cell_id: dict[str, Mapping[str, Any]] = {}
    for pc in declaration.get("cell_plan", []):
        cid = compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        plan_by_cell_id[cid] = pc

    entries_by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(discrepancy_doc, Mapping):
        for entry in discrepancy_doc.get("discrepancy", []):
            if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and entry["id"].strip():
                entries_by_id[entry["id"].strip()] = entry

    normal_passing_cell_ids = frozenset(
        str(c["cell_id"])
        for c in evaluated_cells
        if c.get("verdict") == "pass"
        and not collect_plan_cell_discrepancy_ids(plan_by_cell_id.get(str(c["cell_id"]), {}))
        and not (
            isinstance(plan_by_cell_id.get(str(c["cell_id"]), {}).get("incompatibility"), Mapping)
            and plan_by_cell_id[str(c["cell_id"])]["incompatibility"].get("class") == "reference_defect"
        )
    )

    is_black_box = str(declaration.get("parity", {}).get("instrumentation", "")) == "black_box"

    for cell_row in evaluated_cells:
        cid = str(cell_row["cell_id"])
        plan_cell = plan_by_cell_id.get(cid, {})
        incompat = plan_cell.get("incompatibility")
        is_ref_defect = isinstance(incompat, Mapping) and incompat.get("class") == "reference_defect"
        cited_ids = collect_plan_cell_discrepancy_ids(plan_cell)

        if not is_ref_defect and not cited_ids:
            continue

        existing_flags = set(cell_row.get("flags", []))
        if existing_flags & _HARD_FAIL_FLAGS:
            continue

        if len(cited_ids) != 1:
            _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=cited_ids)
            continue

        did = cited_ids[0]
        entry = entries_by_id.get(did)
        if entry is None:
            flag = FLAG_UNDECLARED_PAPER_CODE_GAP if is_black_box else FLAG_DEVIATION_UNEVIDENCED
            _fail_cell(cell_row, flag, discrepancy_ids=[did])
            continue

        kind = str(entry.get("kind", "")).strip()
        we_follow = str(entry.get("we_follow", "")).strip()

        if is_ref_defect:
            behaviour = str(incompat.get("behaviour", "")).strip()
            if behaviour not in REFERENCE_DEFECT_BEHAVIOURS:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            if kind != "code_defect" or not we_follow or we_follow == "neither" or (ref_ids and we_follow not in ref_ids):
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            if behaviour == "bug_compatible":
                cell_row["reproduces_defect"] = did
                cell_row["discrepancy_ids"] = [did]
                continue

            # corrected
            ev_ok, _our_run = _check_three_evidence_items(
                entry=entry,
                cell_row=cell_row,
                runs_by_id=all_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                normal_passing_cell_ids=normal_passing_cell_ids,
            )
            if not ev_ok:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue

            if not _satisfies_317_6(
                entry=entry,
                declaration=declaration,
                first_decl=first_decl,
                cell_row=cell_row,
                store=store,
                grade_context=grade_context,
                runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                judgement_mark=judgement_mark,
                results_start=results_start,
                first_has_prior_runs=first_has_prior_runs,
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_AFTER_RESULTS, discrepancy_ids=[did])
                continue

            if not (existing_flags & _BLOCKING_INCONCLUSIVE_FLAGS) and cell_row.get("verdict") not in ("inconclusive", "contested", "waived", "not_covered"):
                cell_row["verdict"] = "declared_deviation"
                if "kind_shortfall" in cell_row["flags"]:
                    cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES["code_defect"]
            cell_row["discrepancy_ids"] = [did]
            continue

        # Non-incompatibility discrepancy citation
        if kind == "policy_difference":
            reason_txt = str(entry.get("reason", "")).strip()
            if we_follow != "neither" or not reason_txt:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            if not _validate_format_citation(entry, spec_source_ids=spec_source_ids):
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            ev_ok, our_run = _check_three_evidence_items(
                entry=entry,
                cell_row=cell_row,
                runs_by_id=all_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                normal_passing_cell_ids=normal_passing_cell_ids,
            )
            if not ev_ok or our_run is None:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue

            test_actor = resolve_test_run_actor(our_run)
            jid = str(entry.get("judgement_id", "")).strip()
            if test_actor is None or not jid or judgement_mark is None:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            try:
                validate_recorded_judgement(
                    store.root,
                    jid,
                    "resolve_discrepancy",
                    not_actor=test_actor,
                    up_to=judgement_mark,
                )
            except JudgementError:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue

            if not _satisfies_317_6(
                entry=entry,
                declaration=declaration,
                first_decl=first_decl,
                cell_row=cell_row,
                store=store,
                grade_context=grade_context,
                runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                judgement_mark=judgement_mark,
                results_start=results_start,
                first_has_prior_runs=first_has_prior_runs,
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_AFTER_RESULTS, discrepancy_ids=[did])
                continue

            if not (existing_flags & _BLOCKING_INCONCLUSIVE_FLAGS) and cell_row.get("verdict") not in ("inconclusive", "contested", "waived", "not_covered"):
                cell_row["verdict"] = "declared_deviation"
                if "kind_shortfall" in cell_row["flags"]:
                    cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES["policy_difference"]
            cell_row["discrepancy_ids"] = [did]
            continue

        # Black-box paper-followed failure (§3.14.4)
        if is_black_box and we_follow in spec_source_ids and cell_row.get("verdict") == "fail":
            ev_ok, _our_run = _check_three_evidence_items(
                entry=entry,
                cell_row=cell_row,
                runs_by_id=all_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                normal_passing_cell_ids=normal_passing_cell_ids,
            )
            if not ev_ok:
                _fail_cell(cell_row, FLAG_UNDECLARED_PAPER_CODE_GAP, discrepancy_ids=[did])
                continue
            if not _satisfies_317_6(
                entry=entry,
                declaration=declaration,
                first_decl=first_decl,
                cell_row=cell_row,
                store=store,
                grade_context=grade_context,
                runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                expected_slug_norm=expected_slug_norm,
                judgement_mark=judgement_mark,
                results_start=results_start,
                first_has_prior_runs=first_has_prior_runs,
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_AFTER_RESULTS, discrepancy_ids=[did])
                continue
            cell_row["verdict"] = "declared_deviation"
            if "kind_shortfall" in cell_row["flags"]:
                cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES.get(kind, "defect")
            cell_row["discrepancy_ids"] = [did]
            continue

        # Any other entry kind (contradiction / omission / ambiguity / un-incompat code_defect) on a deviation cell
        _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])

    return {
        "authority_ok": True,
        "authority_flag": None,
        "transcription_ok": trans_ok,
        "transcription_reasons": trans_reasons,
    }
