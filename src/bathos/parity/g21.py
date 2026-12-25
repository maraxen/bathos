"""First-class G21 evaluator: reference source sets, discrepancies, deviations, §3.17.6 (WP44).

Implements Spec 261123 §3.14.1, §3.14.3, §3.14.4, §3.17.6, D6, and D8 as a first-class
evaluation stage in ``bathos.parity.grader``.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from bathos.parity.discrepancy import (
    DEVIATION_CATEGORIES,
    PREDICTION_BASES,
    REFERENCE_DEFECT_BEHAVIOURS,
    attribution_entry_sha256,
    discrepancy_entry_sha256,
    extract_discrepancy_evidence_roles,
    find_linked_attributions,
    hypothesis_sha256,
    normalize_locations,
    parse_discrepancies_toml,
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
from bathos.parity.ledger import (
    KIND_ATTRIBUTION,
    KIND_DECLARATION,
    KIND_DISCREPANCY,
    KIND_REGISTRATION,
    ParityLedgerEntry,
)
from bathos.parity.run_order import order_context, precedes_results, precedes_runs, started_after
from bathos.parity.schema import compute_cell_id, is_sha256_hex
from bathos.parity.selectors import (
    SelectorEmptyMatchError,
    SelectorSchemaError,
    resolve_cell_selector,
)
from bathos.parity.store import ParityStore, validate_safe_store_segment
from bathos.schema import Run

FLAG_AUTHORITY_JUDGEMENT_MISSING = "authority_judgement_missing"
FLAG_AUTHORITY_JUDGEMENT_INVALID = "authority_judgement_invalid"
FLAG_TRANSCRIPTION_UNVERIFIED = "transcription_unverified"
FLAG_DEVIATION_UNEVIDENCED = "deviation_unevidenced"
FLAG_DEVIATION_AFTER_RESULTS = "deviation_declared_after_results"
FLAG_UNDECLARED_PAPER_CODE_GAP = "undeclared_paper_code_gap"
FLAG_DISCREPANCY_BASIS_MISMATCH = "discrepancy_basis_mismatch"
FLAG_PREDICTION_REFUTED = "prediction_refuted"
FLAG_DISCREPANCY_CELL_LINK_MISMATCH = "discrepancy_cell_link_mismatch"
FLAG_ATTRIBUTION_UNVERIFIED = "attribution_unverified"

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
        str(r["id"])
        for r in refs
        if isinstance(r, Mapping) and isinstance(r.get("id"), str) and r["id"].strip()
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
    if any(
        other == choice or f"source:{other}" in subj or f"reference:{other}" in subj
        for other in other_refs
    ):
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
        if conf_of in (entry_id, created_id) and started_after(run, created_at):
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


def _run_script_fingerprints(run: Run | None) -> set[str]:
    """Return script path / sha256 identifiers for detecting reused prior arm runs."""
    if run is None:
        return set()
    fps: set[str] = set()
    argv = getattr(run, "argv", None) or ()
    for tok in argv:
        if (
            isinstance(tok, str)
            and tok
            and tok not in ("bth", "run", "python", "python3")
            and not tok.startswith("-")
            and ("/" in tok or tok.endswith((".py", ".sh", ".rs", ".jl")))
        ):
            fps.add(f"script:{tok}")
    if not fps:
        cmd = str(getattr(run, "command", "") or "").strip()
        if cmd:
            fps.add(f"cmd:{cmd}")
    meta = _parse_metadata_dict(getattr(run, "metadata", None))
    for k in ("script_path", "script_sha256", "evidence_script_sha256"):
        v = meta.get(k)
        if isinstance(v, str) and v.strip():
            fps.add(f"{k}:{v.strip()}")
    return fps


_KNOWN_FROM_FORBIDDEN_SRC_FLAGS = frozenset(
    {
        FLAG_DEVIATION_AFTER_RESULTS,
        FLAG_DEVIATION_UNEVIDENCED,
        FLAG_DISCREPANCY_BASIS_MISMATCH,
        FLAG_PREDICTION_REFUTED,
        FLAG_ATTRIBUTION_UNVERIFIED,
        FLAG_DISCREPANCY_CELL_LINK_MISMATCH,
        FLAG_UNDECLARED_PAPER_CODE_GAP,
    }
)


def _known_from_fail(reason: str) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": reason,
        "source_record_id": None,
        "source_discrepancy_id": None,
        "source_result_sha256": None,
        "source_created": None,
    }


def _load_source_record_result(
    *,
    store: ParityStore,
    src_rid: str,
    pinned_sha: Any,
    reg_payload: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Load and verify the source record's result JSON from CAS or ``results/<src_rid>.json``."""
    raw_bytes: bytes | None = None
    eff_sha: str | None = None
    reg_sha = (
        str(reg_payload.get("result_sha256") or "").strip().lower()
        if isinstance(reg_payload, Mapping)
        else ""
    )

    if pinned_sha is not None:
        if not isinstance(pinned_sha, str) or not is_sha256_hex(pinned_sha.strip().lower()):
            return None, None, "known_from.result_sha256 must be 64-hex sha256"
        norm_pin = pinned_sha.strip().lower()
        if reg_sha and reg_sha != norm_pin:
            return None, None, "known_from.result_sha256 mismatches registered source result"
        try:
            raw_bytes = store.get_bytes(norm_pin)
        except (FileNotFoundError, OSError, ValueError):
            return None, None, f"source result blob {norm_pin} missing or corrupt"
        if hashlib.sha256(raw_bytes).hexdigest() != norm_pin:
            return None, None, f"source result blob {norm_pin} digest mismatch"
        eff_sha = norm_pin
    elif reg_sha:
        if not is_sha256_hex(reg_sha):
            return None, None, "registered source result_sha256 is invalid"
        try:
            raw_bytes = store.get_bytes(reg_sha)
        except (FileNotFoundError, OSError, ValueError):
            return None, None, f"registered source result blob {reg_sha} missing"
        if hashlib.sha256(raw_bytes).hexdigest() != reg_sha:
            return None, None, f"registered source result blob {reg_sha} digest mismatch"
        eff_sha = reg_sha
    else:
        res_file = store.root / "results" / f"{src_rid}.json"
        if not res_file.is_file():
            return None, None, f"source record {src_rid!r} result not found in store"
        try:
            raw_bytes = res_file.read_bytes()
        except OSError as exc:
            return None, None, f"cannot read source result {res_file}: {exc}"
        eff_sha = hashlib.sha256(raw_bytes).hexdigest()

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, None, f"malformed source result JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, None, "source result JSON must be an object"
    if str(parsed.get("record_id", "")).strip() != src_rid:
        return None, None, f"source result record_id mismatches {src_rid!r}"
    return parsed, eff_sha, None


def verify_known_code_defect_from_other_record(
    *,
    entry: Mapping[str, Any],
    record_id: str,
    ledger_entries: Sequence[ParityLedgerEntry],
    store: ParityStore,
    results_start: datetime | None = None,
    ledger_high_water_mark: str | None = None,
) -> dict[str, Any]:
    """Verify a ``code_defect`` deviation credited via ``known_from`` from another record (#4133)."""
    if str(entry.get("kind", "")).strip() != "code_defect":
        return _known_from_fail("known_from is only valid for kind='code_defect'")

    kf = entry.get("known_from")
    if not isinstance(kf, Mapping):
        return _known_from_fail("known_from must be a table/object")

    raw_src_rid = kf.get("record_id")
    raw_src_did = kf.get("discrepancy_id")
    if not isinstance(raw_src_rid, str) or not raw_src_rid.strip():
        return _known_from_fail("known_from.record_id must be a non-empty string")
    if not isinstance(raw_src_did, str) or not raw_src_did.strip():
        return _known_from_fail("known_from.discrepancy_id must be a non-empty string")
    try:
        src_rid = validate_safe_store_segment(raw_src_rid, "known_from.record_id")
    except ValueError as exc:
        return _known_from_fail(str(exc))
    src_did = raw_src_did.strip()
    if src_rid == record_id:
        return _known_from_fail("known_from.record_id cannot reference the current record")

    bounded = [
        e
        for e in ledger_entries
        if ledger_high_water_mark is None or e.entry_id <= ledger_high_water_mark
    ]

    src_decl_entries = [e for e in bounded if e.kind == KIND_DECLARATION and e.record_id == src_rid]
    if not src_decl_entries:
        return _known_from_fail(f"source record {src_rid!r} has no anchored declaration")
    try:
        src_first_decl = tomllib.loads(
            store.get_bytes(src_decl_entries[0].declaration_sha256).decode("utf-8")
        )
    except (
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        ValueError,
    ) as exc:
        return _known_from_fail(f"cannot load source record {src_rid!r} first declaration: {exc}")
    src_parity = src_first_decl.get("parity") if isinstance(src_first_decl, Mapping) else None
    if not isinstance(src_parity, Mapping) or src_parity.get("prior_runs"):
        return _known_from_fail(
            f"source record {src_rid!r} must have empty prior_runs to independently establish a defect"
        )
    if str(src_parity.get("mode", "")).strip() != "confirmatory":
        return _known_from_fail(f"source record {src_rid!r} must be confirmatory")

    req_created = str(kf.get("created") or "").strip()
    src_disc_matches: list[tuple[ParityLedgerEntry, dict[str, Any]]] = []
    for e in bounded:
        if e.kind != KIND_DISCREPANCY or e.record_id != src_rid:
            continue
        if req_created and e.entry_id != req_created:
            continue
        try:
            pl = json.loads(e.payload)
        except (ValueError, TypeError):
            continue
        if isinstance(pl, dict) and str(pl.get("discrepancy_id", "")).strip() == src_did:
            src_disc_matches.append((e, pl))
    if not src_disc_matches:
        return _known_from_fail(
            f"source discrepancy {src_did!r} not found in KIND_DISCREPANCY ledger for {src_rid!r}"
        )
    src_disc_entry, src_disc_pl = src_disc_matches[-1]
    if str(src_disc_pl.get("kind", "")).strip() != "code_defect":
        return _known_from_fail(
            f"source discrepancy {src_did!r} in {src_rid!r} is not kind='code_defect'"
        )
    src_pb = str(src_disc_pl.get("prediction_basis") or "").strip()
    if src_pb == "post_hoc":
        return _known_from_fail(
            f"source discrepancy {src_did!r} in {src_rid!r} was post_hoc, not pre-registered"
        )

    src_disc_ts = _aware(src_disc_entry.appended_at)
    cur_decl_entries = [
        e for e in bounded if e.kind == KIND_DECLARATION and e.record_id == record_id
    ]
    # Both are entries of one ledger, so their append order decides, not their stamps.
    if cur_decl_entries and not (src_disc_entry.entry_id < cur_decl_entries[0].entry_id):
        return _known_from_fail(
            f"source discrepancy {src_did!r} was anchored at/after {record_id!r} first declaration"
        )
    if results_start is not None and precedes_results(src_disc_ts, results_start) is False:
        return _known_from_fail(
            f"source discrepancy {src_did!r} was anchored at/after {record_id!r} results start"
        )

    src_reg_pl: dict[str, Any] | None = None
    for e in bounded:
        if e.kind == KIND_REGISTRATION and e.record_id == src_rid:
            try:
                rpl = json.loads(e.payload)
            except (ValueError, TypeError):
                continue
            if isinstance(rpl, dict):
                src_reg_pl = rpl

    src_result, src_res_sha, load_err = _load_source_record_result(
        store=store,
        src_rid=src_rid,
        pinned_sha=kf.get("result_sha256"),
        reg_payload=src_reg_pl,
    )
    if load_err is not None or src_result is None or src_res_sha is None:
        return _known_from_fail(load_err or "source result missing")

    g21_active = any(
        isinstance(g, Mapping) and g.get("code") == "G21" and g.get("stage") != "not_active"
        for g in (src_result.get("gates") or ())
    )
    if not g21_active:
        return _known_from_fail(f"source record {src_rid!r} result did not run G21")

    src_amendments = src_result.get("amendments")
    if isinstance(src_amendments, Sequence) and not isinstance(src_amendments, (str, bytes)):
        for am in src_amendments:
            if (
                isinstance(am, Mapping)
                and str(am.get("entry_id", "")) == f"discrepancy:{src_did}"
                and str(am.get("status", "")) != "cleared"
            ):
                return _known_from_fail(
                    f"source discrepancy {src_did!r} has uncleared post-results amendment in {src_rid!r}"
                )

    established_cell = False
    for sc in src_result.get("cells") or ():
        if not isinstance(sc, Mapping):
            continue
        sc_dids = [str(x) for x in (sc.get("discrepancy_ids") or ()) if str(x)]
        if src_did not in sc_dids and sc.get("reproduces_defect") != src_did:
            continue
        if sc.get("known_from") is not None:
            return _known_from_fail(
                f"source record {src_rid!r} credited {src_did!r} via known_from rather than independent establishment"
            )
        sc_flags = {str(f) for f in (sc.get("flags") or ())}
        if sc_flags & _KNOWN_FROM_FORBIDDEN_SRC_FLAGS:
            continue
        sc_ver = sc.get("verdict")
        if (
            sc_ver == "declared_deviation" and sc.get("deviation_category") in ("defect", "mixed")
        ) or (sc.get("reproduces_defect") == src_did and sc_ver in ("pass", "fail")):
            established_cell = True
            break
    if not established_cell:
        return _known_from_fail(
            f"source record {src_rid!r} result has no clean established code_defect cell for {src_did!r}"
        )

    src_gi = src_result.get("grade_inputs")
    src_disc_sha = (
        str(src_gi.get("discrepancies_sha256") or "").strip().lower()
        if isinstance(src_gi, Mapping)
        else ""
    )
    if not is_sha256_hex(src_disc_sha):
        return _known_from_fail(f"source record {src_rid!r} result missing discrepancies_sha256")
    try:
        src_disc_doc = parse_discrepancies_toml(store.get_bytes(src_disc_sha))
    except (FileNotFoundError, OSError, ValueError) as exc:
        return _known_from_fail(f"cannot load source discrepancies {src_disc_sha}: {exc}")

    src_entry = next(
        (
            e
            for e in (src_disc_doc.get("discrepancy") or ())
            if isinstance(e, Mapping) and str(e.get("id", "")).strip() == src_did
        ),
        None,
    )
    if src_entry is None:
        return _known_from_fail(
            f"source discrepancy {src_did!r} absent from source discrepancies blob"
        )
    if str(src_entry.get("kind", "")).strip() != "code_defect":
        return _known_from_fail(f"source discrepancy {src_did!r} is not kind='code_defect'")
    if src_entry.get("known_from") is not None:
        return _known_from_fail(
            f"source discrepancy {src_did!r} itself uses known_from (chaining forbidden)"
        )

    if src_pb == "pre_ablation":
        src_linked = find_linked_attributions(src_disc_doc, src_did)
        raw_pcells = src_disc_pl.get("resolved_predicted_cell_ids") or ()
        src_pcells = (
            [str(c) for c in raw_pcells]
            if isinstance(raw_pcells, Sequence) and not isinstance(raw_pcells, (str, bytes))
            else []
        )
        cur_hyp = hypothesis_sha256(
            src_entry,
            resolved_predicted_cell_ids=src_pcells,
            linked_attributions=src_linked,
        )
        if cur_hyp != str(src_disc_pl.get("hypothesis_sha256", "")):
            return _known_from_fail(
                f"source discrepancy {src_did!r} hypothesis_sha256 mismatches ledger freeze"
            )
    else:
        src_entry_sha = discrepancy_entry_sha256(src_entry)
        frozen_sha = str(
            src_disc_pl.get("entry_sha256") or src_disc_entry.declaration_sha256 or ""
        ).strip()
        if src_entry_sha != src_disc_entry.declaration_sha256 or (
            frozen_sha and src_entry_sha != frozen_sha
        ):
            return _known_from_fail(
                f"source discrepancy {src_did!r} entry_sha256 mismatches ledger freeze"
            )

    src_ats = {
        str(loc.get("at") or "").strip()
        for loc in normalize_locations(src_entry.get("locations"))
        if str(loc.get("at") or "").strip()
    }
    cur_locs = normalize_locations(entry.get("locations"))
    cur_ats = {
        str(loc.get("at") or "").strip() for loc in cur_locs if str(loc.get("at") or "").strip()
    }
    if src_ats:
        if not (src_ats & cur_ats):
            return _known_from_fail(
                f"discrepancy locations do not match source {src_did!r} locations"
            )
    elif not cur_locs:
        return _known_from_fail("discrepancy missing locations matching source code_defect")

    return {
        "ok": True,
        "reason": None,
        "source_record_id": src_rid,
        "source_discrepancy_id": src_did,
        "source_result_sha256": src_res_sha,
        "source_created": src_disc_entry.entry_id,
    }


def _verify_discrepancy_basis(
    *,
    entry: Mapping[str, Any],
    discrepancy_doc: Mapping[str, Any] | None,
    grade_context: GradeContext,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    results_start: datetime | None,
    first_has_prior_runs: bool,
    cell_evidence_run_ids: Sequence[str] = (),
    store: ParityStore | None = None,
) -> dict[str, Any]:
    """Verify ledger freeze, prediction_basis hash integrity, and dual-clock invariants (§4.1–§4.2)."""
    entry_id = str(entry.get("id", "")).strip()
    created_id = str(entry.get("created", "")).strip()
    raw_pb = entry.get("prediction_basis")
    entry_pb = str(raw_pb).strip() if isinstance(raw_pb, str) else ""

    known_from_res: dict[str, Any] | None = None
    if "known_from" in entry and entry["known_from"] is not None:
        eff_store = store if store is not None else ParityStore(grade_context.store_root)
        known_from_res = verify_known_code_defect_from_other_record(
            entry=entry,
            record_id=grade_context.record_id,
            ledger_entries=grade_context.ledger_entries,
            store=eff_store,
            results_start=results_start,
            ledger_high_water_mark=grade_context.ledger_high_water_mark,
        )
        if not known_from_res["ok"]:
            return {
                "ok": False,
                "basis_flag": FLAG_DISCREPANCY_BASIS_MISMATCH,
                "frozen_basis": entry_pb,
                "frozen_predicted_cell_ids": [],
                "disc_ledger_entry": None,
                "created_at": None,
                "pre_results_ok": False,
                "pre_ablation_ok": False,
                "known_from_verified": None,
            }

    disc_ledger_entry = None
    if (
        created_id
        and grade_context.ledger_high_water_mark is not None
        and created_id <= grade_context.ledger_high_water_mark
    ):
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

    pl: dict[str, Any] = {}
    if disc_ledger_entry is not None:
        try:
            loaded_pl = json.loads(disc_ledger_entry.payload)
            if isinstance(loaded_pl, dict):
                pl = loaded_pl
        except (ValueError, TypeError):
            pl = {}
        if str(pl.get("discrepancy_id", "")) != entry_id:
            disc_ledger_entry = None
            pl = {}

    frozen_pb = str(pl.get("prediction_basis") or entry_pb or "").strip()
    raw_frozen_pcells = pl.get("resolved_predicted_cell_ids")
    frozen_pcells: list[str] = (
        sorted({str(c) for c in raw_frozen_pcells if str(c)})
        if isinstance(raw_frozen_pcells, Sequence)
        and not isinstance(raw_frozen_pcells, (str, bytes))
        else []
    )

    if disc_ledger_entry is None:
        basis_ok = frozen_pb not in ("pre_results", "pre_ablation")
        return {
            "ok": basis_ok,
            "basis_flag": None if basis_ok else FLAG_DISCREPANCY_BASIS_MISMATCH,
            "frozen_basis": frozen_pb,
            "frozen_predicted_cell_ids": frozen_pcells,
            "disc_ledger_entry": None,
            "created_at": None,
            "pre_results_ok": False,
            "pre_ablation_ok": False,
            "known_from_verified": None,
        }

    created_at = _aware(disc_ledger_entry.appended_at)
    cell_runs = [
        clock_runs_by_id[str(rid)] for rid in cell_evidence_run_ids if str(rid) in clock_runs_by_id
    ]
    cell_first_start = min((_aware(r.timestamp) for r in cell_runs), default=None)
    pre_results_ok = (
        (not first_has_prior_runs or bool(known_from_res and known_from_res["ok"]))
        and precedes_results(created_at, results_start) is not False
        and (cell_first_start is None or precedes_runs(created_at, cell_runs) is not False)
    )

    current_entry_sha = discrepancy_entry_sha256(entry)
    ledger_entry_sha = str(
        pl.get("entry_sha256") or disc_ledger_entry.declaration_sha256 or ""
    ).strip()

    if pl.get("prediction_basis") and entry_pb and str(pl["prediction_basis"]) != entry_pb:
        return {
            "ok": False,
            "basis_flag": FLAG_DISCREPANCY_BASIS_MISMATCH,
            "frozen_basis": frozen_pb,
            "frozen_predicted_cell_ids": frozen_pcells,
            "disc_ledger_entry": disc_ledger_entry,
            "created_at": created_at,
            "pre_results_ok": False,
            "pre_ablation_ok": False,
            "known_from_verified": None,
        }

    if frozen_pb == "pre_results":
        hash_ok = current_entry_sha == disc_ledger_entry.declaration_sha256 and (
            not ledger_entry_sha or current_entry_sha == ledger_entry_sha
        )
        ok = hash_ok and pre_results_ok
        return {
            "ok": ok,
            "basis_flag": None if ok else FLAG_DISCREPANCY_BASIS_MISMATCH,
            "frozen_basis": frozen_pb,
            "frozen_predicted_cell_ids": frozen_pcells,
            "disc_ledger_entry": disc_ledger_entry,
            "created_at": created_at,
            "pre_results_ok": ok,
            "pre_ablation_ok": False,
            "known_from_verified": known_from_res
            if (ok and known_from_res and known_from_res["ok"])
            else None,
        }

    if frozen_pb == "pre_ablation":
        linked_attrs = (
            find_linked_attributions(discrepancy_doc, entry_id)
            if isinstance(discrepancy_doc, Mapping)
            else []
        )
        frozen_hyp_sha = str(pl.get("hypothesis_sha256") or "").strip()
        current_hyp_sha = hypothesis_sha256(
            entry,
            resolved_predicted_cell_ids=frozen_pcells,
            linked_attributions=linked_attrs,
        )
        hyp_ok = bool(frozen_hyp_sha) and current_hyp_sha == frozen_hyp_sha

        has_stage_b = bool(
            entry.get("our_test_run_id")
            or entry.get("reproduction_run_id")
            or entry.get("effect")
            or any(
                isinstance(arm, Mapping) and bool(arm.get("run_id"))
                for attr in linked_attrs
                for arm in (attr.get("arms") or [])
            )
            or (ledger_entry_sha and current_entry_sha != ledger_entry_sha)
        )
        stage_b_ok = True
        if has_stage_b:
            attr_entries = [
                e
                for e in grade_context.ledger_entries
                if e.kind == KIND_ATTRIBUTION
                and e.record_id == grade_context.record_id
                and (
                    grade_context.ledger_high_water_mark is None
                    or e.entry_id <= grade_context.ledger_high_water_mark
                )
            ]
            latest_attr_pl: dict[str, Any] | None = None
            for ae in attr_entries:
                try:
                    apl = json.loads(ae.payload)
                except (ValueError, TypeError):
                    apl = {}
                if isinstance(apl, dict) and str(apl.get("discrepancy_id", "")) == entry_id:
                    latest_attr_pl = apl
            expected_attr_sha = attribution_entry_sha256(entry, linked_attrs)
            if latest_attr_pl is None or (
                str(latest_attr_pl.get("hypothesis_sha256", "")) != frozen_hyp_sha
                or str(latest_attr_pl.get("entry_sha256", "")) != current_entry_sha
                or str(latest_attr_pl.get("attribution_sha256", "")) != expected_attr_sha
            ):
                stage_b_ok = False

        # Uncached run clock: baseline results must exist and T2 < min(arm_first_start)
        arm_run_ids: list[str] = []
        for attr in linked_attrs:
            for arm in attr.get("arms") or []:
                if isinstance(arm, Mapping) and arm.get("run_id"):
                    arm_run_ids.append(str(arm["run_id"]).strip())
        test_run_ids = list(arm_run_ids)
        for rk in ("our_test_run_id", "reproduction_run_id"):
            rv = entry.get(rk)
            if isinstance(rv, str) and rv.strip():
                test_run_ids.append(rv.strip())

        clock_ok = results_start is not None and bool(arm_run_ids)
        if clock_ok:
            arm_script_fps: set[str] = set()
            cited_runs: list[Run] = []
            for rid in test_run_ids:
                r_obj = clock_runs_by_id.get(rid) or all_runs_by_id.get(rid)
                if r_obj is None or r_obj.status != "completed":
                    clock_ok = False
                    break
                cited_runs.append(r_obj)
                if rid in test_run_ids:
                    arm_script_fps.update(_run_script_fingerprints(r_obj))
            if clock_ok and arm_script_fps:
                seen_pool = list(clock_runs_by_id.values()) + list(all_runs_by_id.values())
                for cand in seen_pool:
                    if cand is None or cand.status != "completed":
                        continue
                    if _run_script_fingerprints(cand) & arm_script_fps:
                        cited_runs.append(cand)
            if clock_ok and cited_runs and precedes_runs(created_at, cited_runs) is False:
                clock_ok = False

        ok = hyp_ok and stage_b_ok and clock_ok
        return {
            "ok": ok,
            "basis_flag": None if ok else FLAG_DISCREPANCY_BASIS_MISMATCH,
            "frozen_basis": frozen_pb,
            "frozen_predicted_cell_ids": frozen_pcells,
            "disc_ledger_entry": disc_ledger_entry,
            "created_at": created_at,
            "pre_results_ok": ok and pre_results_ok,
            "pre_ablation_ok": ok,
            "known_from_verified": known_from_res
            if (ok and known_from_res and known_from_res["ok"])
            else None,
        }

    # post_hoc or legacy omitted prediction_basis
    if frozen_pb == "post_hoc":
        hash_ok = current_entry_sha == disc_ledger_entry.declaration_sha256 and (
            not ledger_entry_sha or current_entry_sha == ledger_entry_sha
        )
        return {
            "ok": hash_ok,
            "basis_flag": None if hash_ok else FLAG_DISCREPANCY_BASIS_MISMATCH,
            "frozen_basis": frozen_pb,
            "frozen_predicted_cell_ids": frozen_pcells,
            "disc_ledger_entry": disc_ledger_entry,
            "created_at": created_at,
            "pre_results_ok": False,
            "pre_ablation_ok": False,
            "known_from_verified": None,
        }

    return {
        "ok": True,
        "basis_flag": None,
        "frozen_basis": frozen_pb,
        "frozen_predicted_cell_ids": frozen_pcells,
        "disc_ledger_entry": disc_ledger_entry,
        "created_at": created_at,
        "pre_results_ok": pre_results_ok,
        "pre_ablation_ok": False,
        "known_from_verified": known_from_res
        if (pre_results_ok and known_from_res and known_from_res["ok"])
        else None,
    }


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
    discrepancy_doc: Mapping[str, Any] | None = None,
) -> bool:
    """Evaluate the §3.17.6 predicate: anchored before results OR complete route-P clearing."""
    basis = _verify_discrepancy_basis(
        entry=entry,
        discrepancy_doc=discrepancy_doc,
        grade_context=grade_context,
        all_runs_by_id=runs_by_id,
        clock_runs_by_id=clock_runs_by_id,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
        cell_evidence_run_ids=cell_row.get("evidence_run_ids", ()),
        store=store,
    )
    if not basis["ok"]:
        return False
    if basis["disc_ledger_entry"] is None or basis["created_at"] is None:
        return False
    frozen_pb = str(basis["frozen_basis"])
    if basis["pre_results_ok"]:
        return True
    if frozen_pb == "pre_results":
        # Falsely labelled pre_results after results never degrades into Route P
        return False

    return _check_route_p_clearing(
        entry_id=str(entry.get("id", "")).strip(),
        created_id=str(entry.get("created", "")).strip(),
        created_at=basis["created_at"],
        declaration=declaration,
        first_decl=first_decl,
        cell_row=cell_row,
        store=store,
        runs_by_id=runs_by_id,
        expected_slug_norm=expected_slug_norm,
        judgement_mark=judgement_mark,
    )


def _fail_cell(
    cell_row: dict[str, Any], flag: str, *, discrepancy_ids: list[str] | None = None
) -> None:
    cell_row["verdict"] = "fail"
    if flag not in cell_row["flags"]:
        cell_row["flags"].append(flag)
    if discrepancy_ids is not None:
        cell_row["discrepancy_ids"] = list(discrepancy_ids)


_UMBRELLA_LOC_LINE_RE = re.compile(r"^(.*?):L?(\d+)(?:@.*)?$")
_UMBRELLA_TEXT_REF_RE = re.compile(
    r"\b([A-Za-z0-9_./-]+\.(?:py|pyi|pyx|c|cc|cpp|h|hpp|rs|js|ts|go|jl)):L?(\d+)\b"
)


def _has_umbrella_locations(entry: Mapping[str, Any]) -> bool:
    locs = normalize_locations(entry.get("locations"))
    coords_by_file: dict[tuple[str, str], list[int | None]] = {}
    for loc in locs:
        src = str(loc.get("source") or "").strip()
        at_val = str(loc.get("at") or "").strip()
        if not at_val:
            continue
        m = _UMBRELLA_LOC_LINE_RE.match(at_val)
        if m:
            coords_by_file.setdefault((src, m.group(1).strip()), []).append(int(m.group(2)))
        else:
            coords_by_file.setdefault((src, at_val), []).append(None)
    if len(coords_by_file) >= 2:
        return True
    for lines in coords_by_file.values():
        nums = [n for n in lines if n is not None]
        if len(nums) >= 2 and (max(nums) - min(nums) > 10):
            return True
    text_coords: dict[str, list[int]] = {}
    txt = f"{entry.get('topic') or ''}\n{entry.get('reason') or ''}"
    for m in _UMBRELLA_TEXT_REF_RE.finditer(txt):
        text_coords.setdefault(m.group(1), []).append(int(m.group(2)))
    if len(text_coords) >= 2:
        return True
    return any(len(nums) >= 2 and (max(nums) - min(nums) > 10) for nums in text_coords.values())


def _check_umbrella_waiver_judgement(
    *,
    entry: Mapping[str, Any],
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    cell_row: Mapping[str, Any],
    judgement_mark: str | None,
) -> bool:
    """Enforce ``resolve_discrepancy`` judgement + ``not_actor`` on umbrella ``code_defect`` entries."""
    if not _has_umbrella_locations(entry):
        return True
    jid = str(entry.get("judgement_id") or "").strip()
    if not jid:
        return False
    roles = extract_discrepancy_evidence_roles(entry)
    test_actor: JudgementActor | None = None
    for cand_rid in (
        roles["our_test_run_id"],
        roles["reproduction_run_id"],
        *(str(r) for r in (cell_row.get("evidence_run_ids") or ())),
    ):
        if cand_rid and cand_rid in runs_by_id:
            test_actor = resolve_test_run_actor(runs_by_id[cand_rid])
            if test_actor is not None:
                break
    try:
        if test_actor is not None:
            validate_recorded_judgement(
                store.root,
                jid,
                "resolve_discrepancy",
                not_actor=test_actor,
                up_to=judgement_mark,
            )
        else:
            validate_recorded_judgement_without_actor_check(
                store.root,
                jid,
                "resolve_discrepancy",
                up_to=judgement_mark,
            )
        return True
    except JudgementError:
        return False


@order_context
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
    baseline_manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]] | None = None,
    tols_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run first-class G21 checks over *evaluated_cells* in place."""
    expected_slug_norm = expected_project_slug.strip().lower()
    refs = declaration.get("reference", [])
    ref_ids = frozenset(
        str(r["id"])
        for r in refs
        if isinstance(r, Mapping) and isinstance(r.get("id"), str) and r["id"].strip()
    )
    spec_source_ids = frozenset(
        str(r["id"])
        for r in refs
        if isinstance(r, Mapping)
        and r.get("role") == "specification"
        and isinstance(r.get("id"), str)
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
            if (
                isinstance(entry, Mapping)
                and isinstance(entry.get("id"), str)
                and entry["id"].strip()
            ):
                entries_by_id[entry["id"].strip()] = entry

    normal_passing_cell_ids = frozenset(
        str(c["cell_id"])
        for c in evaluated_cells
        if c.get("verdict") == "pass"
        and not collect_plan_cell_discrepancy_ids(plan_by_cell_id.get(str(c["cell_id"]), {}))
        and not (
            isinstance(plan_by_cell_id.get(str(c["cell_id"]), {}).get("incompatibility"), Mapping)
            and plan_by_cell_id[str(c["cell_id"])]["incompatibility"].get("class")
            == "reference_defect"
        )
    )

    is_black_box = str(declaration.get("parity", {}).get("instrumentation", "")) == "black_box"

    # Pre-resolve discrepancy bases, predicted_cells, and [[cell_plan]] link consistency (§4.1–§4.3)
    all_plan_cells = [
        dict(pc) for pc in declaration.get("cell_plan", []) if isinstance(pc, Mapping)
    ]
    cells_by_id: dict[str, dict[str, Any]] = {str(c["cell_id"]): c for c in evaluated_cells}

    inline_cited_by_did: dict[str, set[str]] = {}
    for cid_p, pc in plan_by_cell_id.items():
        for pdid in collect_plan_cell_discrepancy_ids(pc):
            inline_cited_by_did.setdefault(pdid, set()).add(cid_p)

    basis_info_by_did: dict[str, dict[str, Any]] = {}
    link_mismatch_cids: set[str] = set()
    predicted_links_by_cid: dict[str, list[str]] = {}

    for did, entry in entries_by_id.items():
        disk_pcells: list[str] = []
        if "predicted_cells" in entry and all_plan_cells:
            try:
                disk_pcells = resolve_cell_selector(
                    entry["predicted_cells"], all_plan_cells, allow_domain_scope=False
                )
            except (SelectorSchemaError, SelectorEmptyMatchError):
                disk_pcells = []

        # Collect evidence_run_ids across cited or predicted cells for pre_results clock check
        rel_cids = set(inline_cited_by_did.get(did, ())) | set(disk_pcells)
        rel_ev_rids: list[str] = []
        for rcid in sorted(rel_cids):
            crow = cells_by_id.get(rcid)
            if crow is not None:
                rel_ev_rids.extend(str(r) for r in (crow.get("evidence_run_ids") or ()))

        binfo = _verify_discrepancy_basis(
            entry=entry,
            discrepancy_doc=discrepancy_doc,
            grade_context=grade_context,
            all_runs_by_id=all_runs_by_id,
            clock_runs_by_id=clock_runs_by_id,
            results_start=results_start,
            first_has_prior_runs=first_has_prior_runs,
            cell_evidence_run_ids=rel_ev_rids,
            store=store,
        )
        basis_info_by_did[did] = binfo
        eff_pcells = list(binfo["frozen_predicted_cell_ids"]) or disk_pcells
        inline_set = inline_cited_by_did.get(did, set())
        if "predicted_cells" in entry and inline_set and inline_set != set(eff_pcells):
            link_mismatch_cids.update(inline_set ^ set(eff_pcells))
            link_mismatch_cids.update(inline_set)

        for pcid in binfo["frozen_predicted_cell_ids"] or disk_pcells:
            predicted_links_by_cid.setdefault(pcid, []).append(did)

        if not binfo["ok"] and binfo["basis_flag"] == FLAG_DISCREPANCY_BASIS_MISMATCH:
            for fail_cid in sorted(rel_cids):
                crow = cells_by_id.get(fail_cid)
                if crow is not None and crow.get("verdict") not in ("waived", "not_covered"):
                    _fail_cell(crow, FLAG_DISCREPANCY_BASIS_MISMATCH, discrepancy_ids=[did])

    for bad_cid in sorted(link_mismatch_cids):
        crow = cells_by_id.get(bad_cid)
        if crow is not None and crow.get("verdict") not in ("waived", "not_covered"):
            _fail_cell(crow, FLAG_DISCREPANCY_CELL_LINK_MISMATCH)

    for cell_row in evaluated_cells:
        cid = str(cell_row["cell_id"])
        plan_cell = plan_by_cell_id.get(cid, {})
        incompat = plan_cell.get("incompatibility")
        is_ref_defect = (
            isinstance(incompat, Mapping) and incompat.get("class") == "reference_defect"
        )
        cited_ids = collect_plan_cell_discrepancy_ids(plan_cell)
        if (
            not cited_ids
            and cid in predicted_links_by_cid
            and (is_ref_defect or cell_row.get("verdict") == "fail")
        ):
            cited_ids = sorted(set(predicted_links_by_cid[cid]))

        if not is_ref_defect and not cited_ids:
            continue

        existing_flags = set(cell_row.get("flags", []))
        if existing_flags & _HARD_FAIL_FLAGS:
            continue

        if cid in link_mismatch_cids:
            _fail_cell(cell_row, FLAG_DISCREPANCY_CELL_LINK_MISMATCH, discrepancy_ids=cited_ids)
            continue

        if len(cited_ids) == 0:
            _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=cited_ids)
            continue

        if len(cited_ids) > 1:
            raw_attrs_doc = (
                discrepancy_doc.get("attribution") if isinstance(discrepancy_doc, Mapping) else None
            )
            matching_suite = False
            if isinstance(raw_attrs_doc, Sequence) and not isinstance(raw_attrs_doc, (str, bytes)):
                cited_set = set(cited_ids)
                for attr_s in raw_attrs_doc:
                    if not isinstance(attr_s, Mapping):
                        continue
                    suite_causes = {
                        str(x).strip() for x in (attr_s.get("causes") or ()) if str(x).strip()
                    }
                    if cited_set <= suite_causes:
                        matching_suite = True
                        break
            if not matching_suite:
                _fail_cell(cell_row, FLAG_ATTRIBUTION_UNVERIFIED, discrepancy_ids=cited_ids)
                if FLAG_DEVIATION_UNEVIDENCED not in cell_row["flags"]:
                    cell_row["flags"].append(FLAG_DEVIATION_UNEVIDENCED)
                continue

            missing_dids = [d for d in cited_ids if d not in entries_by_id]
            if missing_dids:
                flag = (
                    FLAG_UNDECLARED_PAPER_CODE_GAP if is_black_box else FLAG_DEVIATION_UNEVIDENCED
                )
                _fail_cell(cell_row, flag, discrepancy_ids=cited_ids)
                continue

            has_bug_compat = False
            basis_mismatch_hit = False
            all_ev_ok = True
            all_317_6_ok = True
            cats_found: set[str] = set()
            bug_compat_did = ""
            multi_kf: dict[str, Any] | None = None

            for d_sub in cited_ids:
                e_sub = entries_by_id[d_sub]
                cb_sub = _verify_discrepancy_basis(
                    entry=e_sub,
                    discrepancy_doc=discrepancy_doc,
                    grade_context=grade_context,
                    all_runs_by_id=all_runs_by_id,
                    clock_runs_by_id=clock_runs_by_id,
                    results_start=results_start,
                    first_has_prior_runs=first_has_prior_runs,
                    cell_evidence_run_ids=cell_row.get("evidence_run_ids", ()),
                    store=store,
                )
                if not cb_sub["ok"] and cb_sub["basis_flag"] == FLAG_DISCREPANCY_BASIS_MISMATCH:
                    basis_mismatch_hit = True
                    break
                if cb_sub.get("known_from_verified") and multi_kf is None:
                    kf_v = cb_sub["known_from_verified"]
                    multi_kf = {
                        "record_id": kf_v["source_record_id"],
                        "discrepancy_id": kf_v["source_discrepancy_id"],
                        **(
                            {"result_sha256": kf_v["source_result_sha256"]}
                            if kf_v.get("source_result_sha256")
                            else {}
                        ),
                    }

                k_sub = str(e_sub.get("kind", "")).strip()
                wf_sub = str(e_sub.get("we_follow", "")).strip()
                is_entry_bug_compat = (
                    is_ref_defect and str(incompat.get("behaviour", "")).strip() == "bug_compatible"
                ) or str(e_sub.get("behaviour", "")).strip() == "bug_compatible"
                if is_entry_bug_compat:
                    has_bug_compat = True
                    if not bug_compat_did:
                        bug_compat_did = d_sub
                    continue

                if k_sub == "code_defect":
                    if not wf_sub or wf_sub == "neither" or (ref_ids and wf_sub not in ref_ids):
                        all_ev_ok = False
                        break
                    if not _check_umbrella_waiver_judgement(
                        entry=e_sub,
                        store=store,
                        runs_by_id=all_runs_by_id,
                        cell_row=cell_row,
                        judgement_mark=judgement_mark,
                    ):
                        all_ev_ok = False
                        break
                    ev_ok_s, _ = _check_three_evidence_items(
                        entry=e_sub,
                        cell_row=cell_row,
                        runs_by_id=all_runs_by_id,
                        expected_slug_norm=expected_slug_norm,
                        normal_passing_cell_ids=normal_passing_cell_ids,
                    )
                    if not ev_ok_s:
                        all_ev_ok = False
                        break
                elif k_sub == "policy_difference":
                    reason_s = str(e_sub.get("reason", "")).strip()
                    if (
                        wf_sub != "neither"
                        or not reason_s
                        or not _validate_format_citation(e_sub, spec_source_ids=spec_source_ids)
                    ):
                        all_ev_ok = False
                        break
                    ev_ok_s, our_run_s = _check_three_evidence_items(
                        entry=e_sub,
                        cell_row=cell_row,
                        runs_by_id=all_runs_by_id,
                        expected_slug_norm=expected_slug_norm,
                        normal_passing_cell_ids=normal_passing_cell_ids,
                    )
                    if not ev_ok_s or our_run_s is None:
                        all_ev_ok = False
                        break
                    t_actor = resolve_test_run_actor(our_run_s)
                    jid_s = str(e_sub.get("judgement_id", "")).strip()
                    if t_actor is None or not jid_s or judgement_mark is None:
                        all_ev_ok = False
                        break
                    try:
                        validate_recorded_judgement(
                            store.root,
                            jid_s,
                            "resolve_discrepancy",
                            not_actor=t_actor,
                            up_to=judgement_mark,
                        )
                    except JudgementError:
                        all_ev_ok = False
                        break
                else:
                    all_ev_ok = False
                    break

                if not _satisfies_317_6(
                    entry=e_sub,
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
                    discrepancy_doc=discrepancy_doc,
                ):
                    all_317_6_ok = False

                cats_found.add(DEVIATION_CATEGORIES.get(k_sub, "defect"))

            if basis_mismatch_hit:
                _fail_cell(cell_row, FLAG_DISCREPANCY_BASIS_MISMATCH, discrepancy_ids=cited_ids)
                continue
            if has_bug_compat:
                cell_row["verdict"] = "fail"
                cell_row["reproduces_defect"] = bug_compat_did
                cell_row["discrepancy_ids"] = list(cited_ids)
                continue
            if not all_ev_ok:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=cited_ids)
                continue
            if not all_317_6_ok:
                _fail_cell(cell_row, FLAG_DEVIATION_AFTER_RESULTS, discrepancy_ids=cited_ids)
                continue
            if not (existing_flags & _BLOCKING_INCONCLUSIVE_FLAGS) and cell_row.get(
                "verdict"
            ) not in (
                "inconclusive",
                "contested",
                "waived",
                "not_covered",
            ):
                cell_row["verdict"] = "declared_deviation"
                if "kind_shortfall" in cell_row["flags"]:
                    cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = (
                "mixed"
                if len(cats_found) >= 2
                else (next(iter(cats_found)) if cats_found else "defect")
            )
            cell_row["discrepancy_ids"] = list(cited_ids)
            if multi_kf is not None:
                cell_row["known_from"] = multi_kf
            continue

        did = cited_ids[0]
        entry = entries_by_id.get(did)
        if entry is None:
            flag = FLAG_UNDECLARED_PAPER_CODE_GAP if is_black_box else FLAG_DEVIATION_UNEVIDENCED
            _fail_cell(cell_row, flag, discrepancy_ids=[did])
            continue

        cell_basis = _verify_discrepancy_basis(
            entry=entry,
            discrepancy_doc=discrepancy_doc,
            grade_context=grade_context,
            all_runs_by_id=all_runs_by_id,
            clock_runs_by_id=clock_runs_by_id,
            results_start=results_start,
            first_has_prior_runs=first_has_prior_runs,
            cell_evidence_run_ids=cell_row.get("evidence_run_ids", ()),
            store=store,
        )
        if not cell_basis["ok"] and cell_basis["basis_flag"] == FLAG_DISCREPANCY_BASIS_MISMATCH:
            _fail_cell(cell_row, FLAG_DISCREPANCY_BASIS_MISMATCH, discrepancy_ids=[did])
            continue
        if (
            is_ref_defect
            and isinstance(incompat, Mapping)
            and incompat.get("known_from") is not None
        ):
            e_kf = entry.get("known_from")
            i_kf = incompat["known_from"]
            if not isinstance(e_kf, Mapping) or dict(e_kf) != dict(i_kf):
                _fail_cell(cell_row, FLAG_DISCREPANCY_BASIS_MISMATCH, discrepancy_ids=[did])
                continue
        kf_verified = cell_basis.get("known_from_verified")
        kf_cell_meta = (
            {
                "record_id": kf_verified["source_record_id"],
                "discrepancy_id": kf_verified["source_discrepancy_id"],
                **(
                    {"result_sha256": kf_verified["source_result_sha256"]}
                    if kf_verified.get("source_result_sha256")
                    else {}
                ),
            }
            if isinstance(kf_verified, Mapping)
            else None
        )

        kind = str(entry.get("kind", "")).strip()
        we_follow = str(entry.get("we_follow", "")).strip()

        if is_ref_defect:
            behaviour = str(incompat.get("behaviour", "")).strip()
            if behaviour not in REFERENCE_DEFECT_BEHAVIOURS:
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            if (
                kind != "code_defect"
                or not we_follow
                or we_follow == "neither"
                or (ref_ids and we_follow not in ref_ids)
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
            if behaviour == "bug_compatible":
                cell_row["reproduces_defect"] = did
                cell_row["discrepancy_ids"] = [did]
                if kf_cell_meta is not None:
                    cell_row["known_from"] = kf_cell_meta
                continue

            # corrected
            if not _check_umbrella_waiver_judgement(
                entry=entry,
                store=store,
                runs_by_id=all_runs_by_id,
                cell_row=cell_row,
                judgement_mark=judgement_mark,
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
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
                discrepancy_doc=discrepancy_doc,
            ):
                fail_flag = cell_basis["basis_flag"] or FLAG_DEVIATION_AFTER_RESULTS
                _fail_cell(cell_row, fail_flag, discrepancy_ids=[did])
                continue

            if not (existing_flags & _BLOCKING_INCONCLUSIVE_FLAGS) and cell_row.get(
                "verdict"
            ) not in ("inconclusive", "contested", "waived", "not_covered"):
                cell_row["verdict"] = "declared_deviation"
                if "kind_shortfall" in cell_row["flags"]:
                    cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES["code_defect"]
            cell_row["discrepancy_ids"] = [did]
            if kf_cell_meta is not None:
                cell_row["known_from"] = kf_cell_meta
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
                discrepancy_doc=discrepancy_doc,
            ):
                fail_flag = cell_basis["basis_flag"] or FLAG_DEVIATION_AFTER_RESULTS
                _fail_cell(cell_row, fail_flag, discrepancy_ids=[did])
                continue

            if not (existing_flags & _BLOCKING_INCONCLUSIVE_FLAGS) and cell_row.get(
                "verdict"
            ) not in ("inconclusive", "contested", "waived", "not_covered"):
                cell_row["verdict"] = "declared_deviation"
                if "kind_shortfall" in cell_row["flags"]:
                    cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES["policy_difference"]
            cell_row["discrepancy_ids"] = [did]
            continue

        # Black-box paper-followed failure (§3.14.4)
        if is_black_box and we_follow in spec_source_ids and cell_row.get("verdict") == "fail":
            if kind == "code_defect" and not _check_umbrella_waiver_judgement(
                entry=entry,
                store=store,
                runs_by_id=all_runs_by_id,
                cell_row=cell_row,
                judgement_mark=judgement_mark,
            ):
                _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])
                continue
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
                discrepancy_doc=discrepancy_doc,
            ):
                fail_flag = cell_basis["basis_flag"] or FLAG_DEVIATION_AFTER_RESULTS
                _fail_cell(cell_row, fail_flag, discrepancy_ids=[did])
                continue
            cell_row["verdict"] = "declared_deviation"
            if "kind_shortfall" in cell_row["flags"]:
                cell_row["flags"] = [f for f in cell_row["flags"] if f != "kind_shortfall"]
            cell_row["deviation_category"] = DEVIATION_CATEGORIES.get(kind, "defect")
            cell_row["discrepancy_ids"] = [did]
            if kf_cell_meta is not None:
                cell_row["known_from"] = kf_cell_meta
            continue

        # Any other entry kind (contradiction / omission / ambiguity / un-incompat code_defect) on a deviation cell
        _fail_cell(cell_row, FLAG_DEVIATION_UNEVIDENCED, discrepancy_ids=[did])

    # 3b. Counterfactual [[attribution]] evaluation (#4126)
    from bathos.parity.attribution import evaluate_attribution_suites

    uses_map = {
        str(u["id"]): u
        for u in (declaration.get("use") or ())
        if isinstance(u, Mapping) and isinstance(u.get("id"), str)
    }
    attr_res = evaluate_attribution_suites(
        declaration=declaration,
        discrepancy_doc=discrepancy_doc,
        evaluated_cells=evaluated_cells,
        store=store,
        all_runs_by_id=all_runs_by_id,
        clock_runs_by_id=clock_runs_by_id,
        baseline_manifests_by_cell=baseline_manifests_by_cell or {},
        effective_uses_by_cell_id=effective_uses_by_cell_id or {},
        uses_by_id=uses_map,
        tols_by_id=tols_by_id or {},
        expected_project_slug=expected_project_slug,
        record_id=grade_context.record_id,
        parity_mode=str(declaration.get("parity", {}).get("mode", "confirmatory")),
    )
    if attr_res.get("present") and not attr_res.get("verified"):
        for s_item in attr_res.get("suites") or ():
            if not isinstance(s_item, Mapping) or s_item.get("verified"):
                continue
            s_causes = {str(x) for x in (s_item.get("causes") or ())}
            for crow in evaluated_cells:
                c_dids = {str(x) for x in (crow.get("discrepancy_ids") or ())}
                if (c_dids & s_causes or crow.get("reproduces_defect") in s_causes) and crow.get(
                    "verdict"
                ) != "waived":
                    if FLAG_ATTRIBUTION_UNVERIFIED not in crow["flags"]:
                        crow["flags"].append(FLAG_ATTRIBUTION_UNVERIFIED)
                    if not crow.get("reproduces_defect"):
                        crow["verdict"] = "fail"

    # 4. Deterministic causal prediction adjudication (§4.3)
    adjudications: dict[str, dict[str, Any]] = {}
    has_prediction_metadata = any(
        isinstance(e, Mapping) and ("prediction_basis" in e or "predicted_cells" in e)
        for e in entries_by_id.values()
    )
    if has_prediction_metadata:
        non_waived_cids = {
            str(c["cell_id"])
            for c in evaluated_cells
            if c.get("verdict") not in ("waived", "not_covered")
        }
        has_attr_suites = bool(attr_res.get("present") and attr_res.get("verified"))
        attr_cause_cells = attr_res.get("cause_attributed_cells") or {}
        for did in sorted(entries_by_id):
            entry = entries_by_id[did]
            binfo = basis_info_by_did[did]
            frozen_pb = str(binfo["frozen_basis"] or entry.get("prediction_basis") or "post_hoc")
            P = set(binfo["frozen_predicted_cell_ids"])
            attributed_cids = {
                str(c["cell_id"])
                for c in evaluated_cells
                if did in (c.get("discrepancy_ids") or ()) or c.get("reproduces_defect") == did
            }
            target_cids = (P | attributed_cids) & non_waived_cids
            has_incomplete = any(
                cells_by_id[tcid].get("verdict") in ("inconclusive", "not_run")
                for tcid in target_cids
                if tcid in cells_by_id
            )

            adj_flags: list[str] = []
            if not binfo["ok"] and binfo["basis_flag"]:
                adj_flags.append(str(binfo["basis_flag"]))

            if has_incomplete:
                adjudications[did] = {
                    "discrepancy_id": did,
                    "prediction_basis": frozen_pb,
                    "adjudication_status": "incomplete",
                    "predicted_cell_ids": sorted(P),
                    "flags": adj_flags,
                }
                continue

            if frozen_pb == "post_hoc" or "predicted_cells" not in entry or not P:
                adjudications[did] = {
                    "discrepancy_id": did,
                    "prediction_basis": "post_hoc"
                    if frozen_pb not in PREDICTION_BASES
                    else frozen_pb,
                    "adjudication_status": "post_hoc",
                    "predicted_cell_ids": sorted(P),
                    "flags": adj_flags,
                }
                continue

            # Compute F_cause over non-waived failing/attributed cells
            if has_attr_suites and did in attr_cause_cells:
                F_cause = {str(x) for x in attr_cause_cells[did]} & non_waived_cids
            else:
                F_cause = set()
                for cid_k in non_waived_cids:
                    crow = cells_by_id[cid_k]
                    ver = crow.get("verdict")
                    c_dids = {str(x) for x in (crow.get("discrepancy_ids") or ())}
                    is_failed = (
                        ver in ("fail", "declared_deviation")
                        or crow.get("reproduces_defect") == did
                    )
                    if not is_failed:
                        continue
                    if (
                        did in c_dids
                        or crow.get("reproduces_defect") == did
                        or (len(entries_by_id) == 1 and not has_attr_suites and not c_dids)
                    ):
                        F_cause.add(cid_k)

            if F_cause == P:
                adjudications[did] = {
                    "discrepancy_id": did,
                    "prediction_basis": frozen_pb,
                    "adjudication_status": "confirmed",
                    "predicted_cell_ids": sorted(P),
                    "observed_cell_ids": sorted(F_cause),
                    "precision": 1.0,
                    "recall": 1.0,
                    "unpredicted_failures": [],
                    "overpredicted_cells": [],
                    "flags": adj_flags,
                }
            elif P & F_cause:
                unpred = sorted(F_cause - P)
                overpred = sorted(P - F_cause)
                prec = len(P & F_cause) / len(P)
                rec = len(P & F_cause) / len(F_cause)
                for ucid in unpred:
                    ucrow = cells_by_id.get(ucid)
                    if ucrow is not None:
                        _fail_cell(ucrow, "unpredicted_failure", discrepancy_ids=[did])
                adjudications[did] = {
                    "discrepancy_id": did,
                    "prediction_basis": frozen_pb,
                    "adjudication_status": "partial",
                    "predicted_cell_ids": sorted(P),
                    "observed_cell_ids": sorted(F_cause),
                    "precision": prec,
                    "recall": rec,
                    "unpredicted_failures": unpred,
                    "overpredicted_cells": overpred,
                    "flags": adj_flags,
                }
            else:
                if FLAG_PREDICTION_REFUTED not in adj_flags:
                    adj_flags.append(FLAG_PREDICTION_REFUTED)
                for rcid in sorted(P | attributed_cids):
                    rcrow = cells_by_id.get(rcid)
                    if rcrow is None or rcrow.get("verdict") in ("waived", "not_covered"):
                        continue
                    if FLAG_PREDICTION_REFUTED not in rcrow["flags"]:
                        rcrow["flags"].append(FLAG_PREDICTION_REFUTED)
                    if rcrow.get("verdict") == "declared_deviation":
                        rcrow["verdict"] = "fail"
                adjudications[did] = {
                    "discrepancy_id": did,
                    "prediction_basis": frozen_pb,
                    "adjudication_status": "refuted",
                    "predicted_cell_ids": sorted(P),
                    "observed_cell_ids": sorted(F_cause),
                    "precision": 0.0,
                    "recall": 0.0,
                    "unpredicted_failures": sorted(F_cause),
                    "overpredicted_cells": sorted(P),
                    "flags": adj_flags,
                }

    return {
        "authority_ok": True,
        "authority_flag": None,
        "transcription_ok": trans_ok,
        "transcription_reasons": trans_reasons,
        **({"adjudications": adjudications} if adjudications else {}),
        **({"attribution": attr_res} if attr_res.get("present") else {}),
    }
