"""Declare-time HiTL dialogue loop (#4147 Phase 1).

Eight-state pipeline:
  [1] init & DATA_TIER_RANK tiering
  [2] facilitation prefill (no-op in Phase 1)
  [3] clean-room partition via project_implementer_view
  [4] 8-facet elicitation (TTY / --answers / --draft / --non-interactive)
  [5] judgement synthesis
  [6] fail-closed anti-rubber-stamping gate (zero disk mutation on refusal)
  [7] pre-anchored judgement append and validation
  [8] author_parity_declaration, then declare_parity_record when requested
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.authoring.write import author_parity_declaration, payload_from_declaration_dict
from bathos.errors import BathosErrorCode, ParityDialogueError
from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
from bathos.parity.dialogue_checks import (
    CheckReport,
    ExceptionItem,
    _alias_map_proves_waiver,
    classify_elicitation,
    raise_if_blocked,
    resolve_requested_tier,
    run_anti_rubber_stamp_gate,
)
from bathos.parity.judgement import (
    JudgementError,
    JudgementNotFoundError,
    append_judgement,
    load_judgement,
    validate_recorded_judgement,
    validate_recorded_judgement_without_actor_check,
)
from bathos.parity.provenance import _is_clean_room_decl, project_implementer_view
from bathos.parity.schema import validate_declaration

FACETS: tuple[tuple[int, str], ...] = (
    (1, "intent_and_target"),
    (2, "input_classes_and_cell_plan"),
    (3, "axes_uses_and_metrics"),
    (4, "components_and_seams"),
    (5, "reference_pin_and_provenance"),
    (6, "tolerances_and_basis"),
    (7, "negative_controls_and_rng"),
    (8, "discrepancies_waivers_and_assumptions"),
)


@dataclass
class DialoguePlan:
    """Read-only plan produced by :func:`plan_parity_dialogue`."""

    ok: bool
    tier: str
    declaration_path: str
    record_id: str
    facets: list[dict[str, Any]] = field(default_factory=list)
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    implementer_view: dict[str, Any] = field(default_factory=dict)
    facilitation: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    error_code: str | None = None

    def as_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier": self.tier,
            "declaration_path": self.declaration_path,
            "record_id": self.record_id,
            "facets": list(self.facets),
            "exceptions": list(self.exceptions),
            "warnings": list(self.warnings),
            "implementer_view": dict(self.implementer_view),
            "facilitation": dict(self.facilitation),
            "error": self.error,
            "error_code": self.error_code,
        }


@dataclass
class DialogueResult:
    """Outcome of :func:`run_parity_dialogue`."""

    ok: bool
    tier: str = ""
    declaration_path: str = ""
    record_id: str = ""
    authored_sha256: str | None = None
    judgement_ids: list[str] = field(default_factory=list)
    declared: bool = False
    draft: bool = False
    warnings: list[str] = field(default_factory=list)
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    declare_result: dict[str, Any] | None = None

    def as_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier": self.tier,
            "declaration_path": self.declaration_path,
            "record_id": self.record_id,
            "authored_sha256": self.authored_sha256,
            "judgement_ids": list(self.judgement_ids),
            "declared": self.declared,
            "draft": self.draft,
            "warnings": list(self.warnings),
            "exceptions": list(self.exceptions),
            "error": self.error,
            "error_code": self.error_code,
            "declare_result": self.declare_result,
        }


def _agent_session() -> bool:
    return bool(os.environ.get("CLAUDECODE") or os.environ.get("CURSOR_AGENT"))


def _load_decl(path: Path) -> tuple[bytes, dict[str, Any]]:
    raw, data = load_parsed_declaration(path)
    if not isinstance(data, dict):
        raise ParityDialogueError(
            f"declaration {path} did not parse as a table",
            code=BathosErrorCode.DOCUMENT_INVALID,
        )
    return raw, data


def _resolve_decl_path(
    decl_or_dir: str | Path | None,
    *,
    record_id: str = "",
) -> Path:
    if decl_or_dir:
        path = Path(decl_or_dir)
        if path.is_dir():
            matches = sorted(path.glob("*.parity.bth.toml"))
            if record_id:
                named = path / f"{record_id}.parity.bth.toml"
                if named.is_file():
                    return named
            if len(matches) == 1:
                return matches[0]
            raise ParityDialogueError(
                f"directory {path} does not contain a unique *.parity.bth.toml",
                code=BathosErrorCode.INVALID_PARAM,
            )
        return path
    if record_id:
        from bathos.parity.record_config import resolve_record_options

        resolved = resolve_record_options(record_id)
        if resolved.declaration:
            return Path(resolved.declaration)
    raise ParityDialogueError(
        "declaration path or --record <id> is required",
        code=BathosErrorCode.INVALID_PARAM,
    )


def _facet_checklist(decl: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_parity = decl.get("parity")
    parity: Mapping[str, Any] = raw_parity if isinstance(raw_parity, Mapping) else {}
    raw_uses = decl.get("use")
    uses: list[Any] = raw_uses if isinstance(raw_uses, list) else []
    raw_cells = decl.get("cell_plan")
    cells: list[Any] = raw_cells if isinstance(raw_cells, list) else []
    raw_refs = decl.get("reference")
    refs: list[Any] = raw_refs if isinstance(raw_refs, list) else []
    raw_tols = decl.get("tolerance")
    tols: list[Any] = raw_tols if isinstance(raw_tols, list) else []
    raw_comps = decl.get("component")
    comps: list[Any] = raw_comps if isinstance(raw_comps, list) else []
    raw_assumptions = decl.get("assumption")
    assumptions: list[Any] = raw_assumptions if isinstance(raw_assumptions, list) else []
    raw_waivers = decl.get("waiver")
    waivers: list[Any] = raw_waivers if isinstance(raw_waivers, list) else []
    raw_discrepancies = decl.get("discrepancy")
    raw_alt_disc = decl.get("discrepancies")
    discrepancies: list[Any] = (
        raw_discrepancies
        if isinstance(raw_discrepancies, list)
        else (raw_alt_disc if isinstance(raw_alt_disc, list) else [])
    )
    present = {
        1: bool(parity) and isinstance(decl.get("implementation"), Mapping),
        2: bool(cells),
        3: bool(uses) and isinstance(decl.get("registry"), Mapping),
        4: bool(comps)
        and all(isinstance(c, Mapping) and c.get("seam") not in (None, "") for c in comps),
        5: bool(refs) and isinstance(decl.get("environment"), Mapping),
        6: bool(tols) or not any(
            isinstance(u, Mapping) and u.get("parity_kind") == "within_tolerance" for u in uses
        ),
        7: all(
            isinstance(u, Mapping) and (u.get("negative_control") or u.get("negative_controls"))
            for u in uses
        )
        if uses
        else False,
        8: bool(assumptions or waivers or discrepancies),
    }
    return [
        {
            "n": n,
            "name": name,
            "present": bool(present[n]),
            "record_id": parity.get("record_id", ""),
        }
        for n, name in FACETS
    ]


def _exception_dicts(items: list[ExceptionItem]) -> list[dict[str, Any]]:
    return [
        {
            "code": i.code,
            "message": i.message,
            "facet": i.facet,
            "blocking": i.blocking,
            "bucket": i.bucket,
        }
        for i in items
    ]


def _append_jid(found: list[tuple[str, str]], raw: object, step: str) -> None:
    jid = str(raw or "").strip()
    if jid:
        found.append((jid, step))


def _collect_use_judgement_ids(use: Mapping[str, Any], found: list[tuple[str, str]]) -> None:
    _append_jid(found, use.get("judgement_id"), "choose_metric")
    raw_pa = use.get("precision_amplification")
    if isinstance(raw_pa, Mapping):
        fallback = raw_pa.get("fallback_use")
        if isinstance(fallback, Mapping):
            _collect_use_judgement_ids(fallback, found)


def _collect_judgement_ids(decl: Mapping[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    raw_uses = decl.get("use")
    for use in raw_uses if isinstance(raw_uses, list) else []:
        if isinstance(use, Mapping):
            _collect_use_judgement_ids(use, found)
    raw_tols = decl.get("tolerance")
    for tol in raw_tols if isinstance(raw_tols, list) else []:
        if isinstance(tol, Mapping):
            _append_jid(found, tol.get("judgement_id"), "set_tolerance")
    raw_waivers = decl.get("waiver")
    for waiver in raw_waivers if isinstance(raw_waivers, list) else []:
        if isinstance(waiver, Mapping):
            _append_jid(found, waiver.get("judgement_id"), "waive_cell")
    raw_ref_set = decl.get("reference_set")
    if isinstance(raw_ref_set, Mapping):
        _append_jid(found, raw_ref_set.get("authority_judgement"), "select_authoritative_source")
    raw_rng = decl.get("rng")
    if isinstance(raw_rng, Mapping):
        raw_rng_uses = raw_rng.get("uses")
        if isinstance(raw_rng_uses, Mapping):
            for entry in raw_rng_uses.values():
                if isinstance(entry, Mapping):
                    _append_jid(found, entry.get("judgement_id"), "choose_rng")
        rng_reserved = {
            "strategy",
            "uses",
            "draw_sites",
            "scheme_mapping",
            "stream_bundle_sha256",
        }
        for key, entry in raw_rng.items():
            if key not in rng_reserved and isinstance(entry, Mapping):
                _append_jid(found, entry.get("judgement_id"), "choose_rng")
    raw_prov = decl.get("provenance")
    if isinstance(raw_prov, Mapping):
        _append_jid(found, raw_prov.get("judgement_id"), "issue_clean_room")
    raw_amend = decl.get("amendment")
    if isinstance(raw_amend, Mapping):
        _append_jid(found, raw_amend.get("judgement_id"), "amend")
    for key in ("discrepancy", "discrepancies"):
        raw_discs = decl.get(key)
        for disc in raw_discs if isinstance(raw_discs, list) else []:
            if isinstance(disc, Mapping):
                _append_jid(found, disc.get("judgement_id"), "resolve_discrepancy")
    raw_cells = decl.get("cell_plan")
    for cell in raw_cells if isinstance(raw_cells, list) else []:
        if not isinstance(cell, Mapping):
            continue
        raw_inc = cell.get("incompatibility")
        if isinstance(raw_inc, Mapping):
            fallback = raw_inc.get("fallback_use")
            if isinstance(fallback, Mapping):
                _collect_use_judgement_ids(fallback, found)
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for item in found:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _mint_judgement_id() -> str:
    return "jdg_" + secrets.token_hex(8)


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def plan_parity_dialogue(
    declaration_path: str | Path | None = None,
    *,
    record_id: str = "",
    tier: str = "auto",
    parity_store: str | Path | None = None,
) -> DialoguePlan:
    """Read-only dialogue plan: tier, facets, exceptions. No disk mutation."""
    del parity_store  # reserved for store-backed judgement lookup; plan stays read-only
    try:
        path = _resolve_decl_path(declaration_path, record_id=record_id)
        _raw, data = _load_decl(path)
    except (ParityDialogueError, ParityDeclareError, OSError, ValueError) as exc:
        code = getattr(exc, "error_code", None) or BathosErrorCode.INVALID_PARAM.value
        return DialoguePlan(
            ok=False,
            tier="",
            declaration_path=str(declaration_path or ""),
            record_id=record_id,
            error=str(exc),
            error_code=str(code),
        )

    classified = classify_elicitation(data)
    try:
        resolved_tier = resolve_requested_tier(classified.tier, tier)
    except ParityDialogueError as exc:
        return DialoguePlan(
            ok=False,
            tier=classified.tier,
            declaration_path=str(path),
            record_id=record_id,
            error=str(exc),
            error_code=exc.error_code,
        )
    # State [2] facilitation prefill is a Phase 1 no-op.
    facilitation = {"enabled": False, "reason": "phase1_noop"}
    view = project_implementer_view(data)
    from bathos.parity.dialogue_checks import check_tolerance_headroom
    from bathos.parity.schema import DATA_TIER_RANK

    exceptions = list(check_tolerance_headroom(data))
    for w in classified.warnings:
        if "suspicious_control" in w.casefold():
            exceptions.append(
                ExceptionItem(
                    code="suspicious_control_flag",
                    message=w,
                    facet="intent_and_target",
                    blocking=False,
                )
            )
    raw_parity = data.get("parity")
    parity: Mapping[str, Any] = raw_parity if isinstance(raw_parity, Mapping) else {}
    raw_cells = data.get("cell_plan")
    is_conf_prod = str(parity.get("mode") or "") == "confirmatory" and any(
        isinstance(c, Mapping)
        and DATA_TIER_RANK.get(str(c.get("data_tier") or ""), 0) >= DATA_TIER_RANK["production_shape"]
        for c in (raw_cells if isinstance(raw_cells, list) else [])
    )
    if is_conf_prod:
        raw_assump = data.get("assumption")
        for idx, item in enumerate(raw_assump if isinstance(raw_assump, list) else []):
            if (
                isinstance(item, Mapping)
                and bool(item.get("load_bearing"))
                and str(item.get("status") or "") == "unprobed"
            ):
                aid = str(item.get("id") or idx)
                exceptions.append(
                    ExceptionItem(
                        code="EX-ASSUMPTION-UNPROBED",
                        message=f"load-bearing assumption {aid!r} is unprobed on confirmatory production_shape",
                        facet="discrepancies_waivers_and_assumptions",
                        blocking=True,
                    )
                )
    raw_waivers = data.get("waiver")
    for idx, waiver in enumerate(raw_waivers if isinstance(raw_waivers, list) else []):
        if isinstance(waiver, Mapping) and not _alias_map_proves_waiver(data, waiver):
            wid = str(waiver.get("cell_selector") or waiver.get("id") or idx)
            exceptions.append(
                ExceptionItem(
                    code="EX-WAIVER-UNPROVED",
                    message=f"waiver {wid!r} is not backed by a proved alias_map entry",
                    facet="discrepancies_waivers_and_assumptions",
                    blocking=True,
                )
            )
    if _has_inline_verifier_fields(data):
        exceptions.append(
            ExceptionItem(
                code="EX-CLEANROOM-SPLIT",
                message="clean-room declaration contains inline verifier-only fields requiring separate verifier TOML",
                facet="reference_pin_and_provenance",
                blocking=True,
            )
        )
    rec = str(parity.get("record_id") or "")
    return DialoguePlan(
        ok=True,
        tier=str(resolved_tier),
        declaration_path=str(path),
        record_id=rec or record_id,
        facets=_facet_checklist(view if view else data),
        exceptions=_exception_dicts(exceptions),
        warnings=list(classified.warnings),
        implementer_view=view,
        facilitation=facilitation,
    )


def _load_answers(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    target = Path(path)
    text = target.read_text(encoding="utf-8")
    if target.suffix.lower() == ".toml":
        loaded = tomllib.loads(text)
        return loaded if isinstance(loaded, dict) else {}
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def _stored_judgements(
    store: Path | None, decl: Mapping[str, Any]
) -> list[dict[str, Any]]:
    if store is None:
        return []
    out: list[dict[str, Any]] = []
    for jid, _step in _collect_judgement_ids(decl):
        try:
            rec = load_judgement(store, jid)
        except (JudgementNotFoundError, OSError, ValueError):
            continue
        out.append(rec.to_dict())
    return out


def _synthesize_judgements(
    decl: Mapping[str, Any],
    answers: Mapping[str, Any],
    *,
    actor: Mapping[str, Any],
) -> list[dict[str, Any]]:
    supplied = answers.get("judgements")
    if isinstance(supplied, list) and supplied:
        out = []
        for row in supplied:
            if isinstance(row, Mapping):
                body = dict(row)
                body.setdefault("actor", dict(actor))
                body.setdefault("created_at", _now())
                body.setdefault("id", _mint_judgement_id())
                out.append(body)
        return out

    synthesized: list[dict[str, Any]] = []
    shared_rationale = answers.get("rationale")
    shared_wrong_if = answers.get("wrong_if")
    for use in decl.get("use") or []:
        if not isinstance(use, Mapping):
            continue
        use_id = str(use.get("id") or "use")
        jid = str(use.get("judgement_id") or _mint_judgement_id())
        rationale = str(
            shared_rationale
            or (
                f"The {use_id} metric matches the compared quantity "
                "and the recorded G18 precedent."
            )
        )
        wrong_if = str(shared_wrong_if or f"rank order flips on {use_id}")
        synthesized.append(
            {
                "id": jid,
                "step": "choose_metric",
                "subject": f"use:{use_id}",
                "choice": str(use.get("parity_kind") or "within_tolerance"),
                "rationale": rationale,
                "alternatives": [
                    {
                        "option": "bitwise equality",
                        "why_set_aside": (
                            f"floating outputs for {use_id} are not bit-identical across backends"
                        ),
                    }
                ],
                "wrong_if": wrong_if,
                "actor": dict(actor),
                "precedent": use.get("precedent")
                if isinstance(use.get("precedent"), Mapping)
                else {"followed": [], "departure_reason": ""},
                "created_at": _now(),
            }
        )
    shared_tol_rationale = answers.get("tolerance_rationale")
    shared_tol_wrong_if = answers.get("tolerance_wrong_if")
    for tol in decl.get("tolerance") or []:
        if not isinstance(tol, Mapping):
            continue
        tol_id = str(tol.get("id") or "tolerance")
        jid = str(tol.get("judgement_id") or _mint_judgement_id())
        synthesized.append(
            {
                "id": jid,
                "step": "set_tolerance",
                "subject": f"tolerance:{tol_id}",
                "choice": f"atol={tol.get('atol')}, rtol={tol.get('rtol')}",
                "rationale": str(
                    shared_tol_rationale
                    or (
                        f"The owner-stated bound for {tol_id} matches the declared "
                        f"{tol.get('dtype') or 'float32'} noise floor."
                    )
                ),
                "alternatives": [],
                "wrong_if": str(shared_tol_wrong_if or f"ULP > 4 on {tol_id}"),
                "actor": dict(actor),
                "created_at": _now(),
            }
        )
    for idx, waiver in enumerate(decl.get("waiver") or []):
        if not isinstance(waiver, Mapping):
            continue
        sel = str(waiver.get("cell_selector") or waiver.get("id") or idx)
        jid = str(waiver.get("judgement_id") or _mint_judgement_id())
        synthesized.append(
            {
                "id": jid,
                "step": "waive_cell",
                "subject": f"waiver:{sel}",
                "choice": str(waiver.get("reason_code") or "out_of_scope"),
                "rationale": str(
                    waiver.get("reason_text")
                    or f"Waiver for {sel} documents explicit scope exclusion."
                ),
                "alternatives": [],
                "wrong_if": "",
                "actor": dict(actor),
                "created_at": _now(),
            }
        )
    raw_ref_set = decl.get("reference_set")
    if isinstance(raw_ref_set, Mapping) and (
        raw_ref_set.get("authoritative") or raw_ref_set.get("authority_judgement")
    ):
        auth = str(raw_ref_set.get("authoritative") or "reference")
        jid = str(raw_ref_set.get("authority_judgement") or _mint_judgement_id())
        synthesized.append(
            {
                "id": jid,
                "step": "select_authoritative_source",
                "subject": f"reference_set:{auth}",
                "choice": auth,
                "rationale": (
                    f"Selected {auth} as authoritative comparator among declared references."
                ),
                "alternatives": [],
                "wrong_if": "",
                "actor": dict(actor),
                "created_at": _now(),
            }
        )
    raw_prov = decl.get("provenance")
    if isinstance(raw_prov, Mapping) and (
        raw_prov.get("judgement_id") or raw_prov.get("level_claimed")
    ):
        jid = str(raw_prov.get("judgement_id") or _mint_judgement_id())
        synthesized.append(
            {
                "id": jid,
                "step": "issue_clean_room",
                "subject": "provenance:clean_room",
                "choice": str(raw_prov.get("level_claimed") or "clean_room"),
                "rationale": "Clean-room boundary and verifier-only TOML separation reviewed.",
                "alternatives": [],
                "wrong_if": "",
                "actor": dict(actor),
                "created_at": _now(),
            }
        )
    raw_amend = decl.get("amendment")
    if isinstance(raw_amend, Mapping) and (
        raw_amend.get("judgement_id") or raw_amend.get("reason") or raw_amend.get("phase")
    ):
        jid = str(raw_amend.get("judgement_id") or _mint_judgement_id())
        raw_obs = raw_amend.get("observed")
        observed = (
            [str(x) for x in raw_obs if str(x).strip()]
            if isinstance(raw_obs, list) and raw_obs
            else ["obs_dialogue_amend_001"]
        )
        raw_ev = raw_amend.get("evidence")
        evidence = (
            raw_ev
            if isinstance(raw_ev, list) and raw_ev
            else [{"observation_id": observed[0], "bears_on": ["amendment:declaration"]}]
        )
        why_wrong = str(
            raw_amend.get("why_original_wrong")
            or raw_amend.get("reason")
            or "Original declaration parameters needed revision prior to re-anchor."
        )
        synthesized.append(
            {
                "id": jid,
                "step": "amend",
                "subject": "amendment:declaration",
                "choice": str(raw_amend.get("phase") or "pre_results"),
                "rationale": str(
                    raw_amend.get("reason")
                    or "Recorded declaration amendment rationale prior to re-anchor."
                ),
                "alternatives": [
                    {
                        "option": "keep_original_declaration",
                        "why_set_aside": why_wrong,
                    }
                ],
                "wrong_if": "",
                "observed": observed,
                "evidence": evidence,
                "why_original_wrong": why_wrong,
                "actor": dict(actor),
                "created_at": _now(),
            }
        )
    for key in ("discrepancy", "discrepancies"):
        raw_discs = decl.get(key)
        for idx, disc in enumerate(raw_discs if isinstance(raw_discs, list) else []):
            if not isinstance(disc, Mapping):
                continue
            did = str(disc.get("id") or idx)
            jid = str(disc.get("judgement_id") or _mint_judgement_id())
            synthesized.append(
                {
                    "id": jid,
                    "step": "resolve_discrepancy",
                    "subject": f"discrepancy:{did}",
                    "choice": str(disc.get("kind") or "ambiguity"),
                    "rationale": str(
                        disc.get("reason")
                        or f"Resolved discrepancy {did} with documented disposition."
                    ),
                    "alternatives": [
                        {
                            "option": "defer_discrepancy",
                            "why_set_aside": (
                                f"discrepancy {did} requires explicit disposition before anchor"
                            ),
                        }
                    ],
                    "wrong_if": "",
                    "actor": dict(actor),
                    "created_at": _now(),
                }
            )
    return synthesized


def _has_inline_verifier_fields(decl: Mapping[str, Any]) -> bool:
    if not _is_clean_room_decl(decl):
        return False
    raw_prov = decl.get("provenance")
    if isinstance(raw_prov, Mapping) and (
        raw_prov.get("verifier_sessions") or raw_prov.get("live_reference")
    ):
        return True
    raw_comps = decl.get("component")
    return any(
        isinstance(c, Mapping) and "reference_seam" in c
        for c in (raw_comps if isinstance(raw_comps, list) else [])
    )


def _split_clean_room_verifier_toml(
    data: dict[str, Any], out_path: Path
) -> tuple[Path, str] | None:
    """Write D3 verifier-only fields (top-level keys) to a sha256-pinned TOML and strip them from *data*."""
    if not _has_inline_verifier_fields(data):
        return None
    import tomlkit

    raw_prov = data.get("provenance")
    prov = raw_prov if isinstance(raw_prov, dict) else {}
    verifier_doc = tomlkit.document()
    if "verifier_sessions" in prov:
        verifier_doc["verifier_sessions"] = list(prov.pop("verifier_sessions") or [])
    if "live_reference" in prov:
        live = prov.pop("live_reference")
        if live is not None:
            verifier_doc["live_reference"] = live

    raw_comps = data.get("component")
    v_seams = tomlkit.table()
    if isinstance(raw_comps, list):
        for comp in raw_comps:
            if isinstance(comp, dict) and "reference_seam" in comp:
                cid = str(comp.get("id") or "component")
                seam_val = comp.pop("reference_seam")
                v_seams[cid] = seam_val
    if v_seams:
        verifier_doc["reference_seam"] = v_seams

    configured = str(prov.get("verifier_only_toml_path") or "").strip()
    if configured:
        cfg_p = Path(configured)
        v_path = cfg_p if cfg_p.is_absolute() else (out_path.parent / cfg_p)
    elif out_path.name.endswith(".parity.bth.toml"):
        v_path = out_path.with_name(
            out_path.name.replace(".parity.bth.toml", ".verifier.bth.toml")
        )
    else:
        v_path = out_path.with_name(out_path.stem + ".verifier.bth.toml")

    rendered = tomlkit.dumps(verifier_doc)
    v_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_v = v_path.with_suffix(v_path.suffix + ".tmp")
    tmp_v.write_text(rendered, encoding="utf-8")
    os.replace(tmp_v, v_path)
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    prov["verifier_only_toml_path"] = str(v_path)
    prov["verifier_only_toml_sha256"] = digest
    data["provenance"] = prov
    return v_path, digest


def _validate_pre_anchor(
    store: Path,
    judgement_id: str,
    step: str,
    *,
    not_actor: Mapping[str, Any] | None,
) -> None:
    if not_actor:
        validate_recorded_judgement(store, judgement_id, step, not_actor=not_actor)
    else:
        validate_recorded_judgement_without_actor_check(store, judgement_id, step)


def skip_dialogue_allowed(
    decl: Mapping[str, Any],
    *,
    parity_store: Path | None,
) -> tuple[bool, str, str]:
    """``--skip-dialogue`` is valid on F0, or when stored judgements already pass checks."""
    classified = classify_elicitation(decl)
    if classified.tier == "F0":
        return True, "", ""
    stored = _stored_judgements(parity_store, decl)
    needed = _collect_judgement_ids(decl)
    if needed and len(stored) < len(needed):
        return (
            False,
            "F1/F2 --skip-dialogue requires stored judgements for every judgement-bearing block",
            BathosErrorCode.OWNER_ATTESTATION_REQUIRED.value,
        )
    report = run_anti_rubber_stamp_gate(
        decl,
        stored,
        tier=classified.tier,
        newly_synthesized=False,
        stdin_isatty=False,
        answers_supplied=False,
    )
    if not report.ok:
        first = report.blocking[0]
        return False, first.message, first.code
    return True, "", ""


def _draft_paths(path: Path) -> tuple[Path, str]:
    if path.name.endswith(".parity.bth.toml"):
        draft_path = path.with_name(path.name.replace(".parity.bth.toml", ".parity.draft.toml"))
    else:
        draft_path = path.with_name(path.stem + ".draft.toml")
    packet_id = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    return draft_path, packet_id


def _inputs_sha256(path: Path, answers_path: str | Path | None) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    if answers_path:
        digest.update(Path(answers_path).read_bytes())
    return digest.hexdigest()


def _apply_minted_judgement_ids(
    data: dict[str, Any], judgements: list[dict[str, Any]]
) -> None:
    by_subject = {
        str(j.get("subject") or ""): str(j.get("id") or "")
        for j in judgements
        if isinstance(j, dict)
    }
    raw_uses = data.get("use")
    if isinstance(raw_uses, list):
        for use in raw_uses:
            if isinstance(use, dict) and not str(use.get("judgement_id") or "").strip():
                minted = by_subject.get(f"use:{use.get('id') or 'use'}")
                if minted:
                    use["judgement_id"] = minted
    raw_tols = data.get("tolerance")
    if isinstance(raw_tols, list):
        for tol in raw_tols:
            if isinstance(tol, dict) and not str(tol.get("judgement_id") or "").strip():
                minted = by_subject.get(f"tolerance:{tol.get('id') or 'tolerance'}")
                if minted:
                    tol["judgement_id"] = minted
    raw_waivers = data.get("waiver")
    if isinstance(raw_waivers, list):
        for idx, waiver in enumerate(raw_waivers):
            if isinstance(waiver, dict) and not str(waiver.get("judgement_id") or "").strip():
                sel = str(waiver.get("cell_selector") or waiver.get("id") or idx)
                minted = by_subject.get(f"waiver:{sel}")
                if minted:
                    waiver["judgement_id"] = minted
    raw_ref_set = data.get("reference_set")
    if isinstance(raw_ref_set, dict) and not str(raw_ref_set.get("authority_judgement") or "").strip():
        auth = str(raw_ref_set.get("authoritative") or "reference")
        minted = by_subject.get(f"reference_set:{auth}")
        if minted:
            raw_ref_set["authority_judgement"] = minted
    raw_prov = data.get("provenance")
    if isinstance(raw_prov, dict) and not str(raw_prov.get("judgement_id") or "").strip():
        minted = by_subject.get("provenance:clean_room")
        if minted:
            raw_prov["judgement_id"] = minted
    raw_amend = data.get("amendment")
    if isinstance(raw_amend, dict) and not str(raw_amend.get("judgement_id") or "").strip():
        minted = by_subject.get("amendment:declaration")
        if minted:
            raw_amend["judgement_id"] = minted
    for key in ("discrepancy", "discrepancies"):
        raw_discs = data.get(key)
        if isinstance(raw_discs, list):
            for idx, disc in enumerate(raw_discs):
                if isinstance(disc, dict) and not str(disc.get("judgement_id") or "").strip():
                    did = str(disc.get("id") or idx)
                    minted = by_subject.get(f"discrepancy:{did}")
                    if minted:
                        disc["judgement_id"] = minted


def run_parity_dialogue(
    declaration_path: str | Path | None = None,
    *,
    record_id: str = "",
    tier: str = "auto",
    answers_path: str | Path | None = None,
    draft: bool = False,
    non_interactive: bool = False,
    declare: bool = False,
    parity_store: str | Path | None = None,
    target_path: str | Path | None = None,
    owner_name: str = "",
    owner_confirmed: bool = False,
    force: bool = False,
) -> DialogueResult:
    """Run the 8-state declare-time dialogue. Fail-closed: refusal writes nothing."""
    t0 = time.monotonic()
    try:
        path = _resolve_decl_path(declaration_path, record_id=record_id)
        _raw, data = _load_decl(path)
    except (ParityDialogueError, ParityDeclareError, OSError, ValueError) as exc:
        code = getattr(exc, "error_code", None) or BathosErrorCode.INVALID_PARAM.value
        return DialogueResult(ok=False, error=str(exc), error_code=str(code))

    classified = classify_elicitation(data)
    try:
        resolved_tier = resolve_requested_tier(classified.tier, str(tier))
    except ParityDialogueError as exc:
        return DialogueResult(
            ok=False,
            tier=classified.tier,
            declaration_path=str(path),
            error=str(exc),
            error_code=exc.error_code,
        )
    rec = ""
    parity = data.get("parity")
    if isinstance(parity, Mapping):
        rec = str(parity.get("record_id") or "")

    # State [2] facilitation prefill: Phase 1 no-op.
    _facilitation_bundle = {"enabled": False}

    # State [3] clean-room partition before any prompt rendering.
    _implementer_view = project_implementer_view(data)
    prompt_record = rec
    raw_view_parity = _implementer_view.get("parity")
    if isinstance(raw_view_parity, Mapping) and raw_view_parity.get("record_id"):
        prompt_record = str(raw_view_parity.get("record_id"))

    answers = _load_answers(answers_path) if answers_path else {}
    stdin_isatty = bool(sys.stdin.isatty()) and not non_interactive
    answers_supplied = bool(answers_path)
    store_path = Path(parity_store) if parity_store else None

    draft_path, packet_id = _draft_paths(path)
    inputs_sha = _inputs_sha256(path, answers_path)
    if draft and store_path is not None:
        state_file = store_path / "dialogues" / f"{packet_id}.state.json"
        if state_file.is_file() and draft_path.is_file():
            try:
                raw_state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return DialogueResult(
                    ok=False,
                    tier=resolved_tier,
                    declaration_path=str(path),
                    record_id=rec,
                    error=f"draft state is unreadable: {exc}",
                    error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                )
            state = raw_state if isinstance(raw_state, dict) else {}
            stored_inputs = str(state.get("inputs_sha256") or "")
            if stored_inputs and stored_inputs != inputs_sha:
                return DialogueResult(
                    ok=False,
                    tier=resolved_tier,
                    declaration_path=str(path),
                    record_id=rec,
                    error=(
                        "draft resume refused: inputs_sha256 does not match "
                        "the current declaration"
                    ),
                    error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                )
            stored_partition = state.get("clean_room_partition")
            current_partition = {
                "clean_room": _is_clean_room_decl(data),
                "implementer_keys": sorted(_implementer_view),
            }
            if isinstance(stored_partition, dict) and stored_partition != current_partition:
                return DialogueResult(
                    ok=False,
                    tier=resolved_tier,
                    declaration_path=str(path),
                    record_id=rec,
                    error="draft resume refused: clean-room partition metadata changed",
                    error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                )
            _raw_draft, data = _load_decl(draft_path)
            _implementer_view = project_implementer_view(data)
            classified = classify_elicitation(data)
            try:
                resolved_tier = resolve_requested_tier(classified.tier, str(tier))
            except ParityDialogueError as exc:
                return DialogueResult(
                    ok=False,
                    tier=classified.tier,
                    declaration_path=str(path),
                    record_id=rec,
                    error=str(exc),
                    error_code=exc.error_code,
                )
            parity = data.get("parity")
            if isinstance(parity, Mapping):
                rec = str(parity.get("record_id") or rec)
            raw_view_parity = _implementer_view.get("parity")
            if isinstance(raw_view_parity, Mapping) and raw_view_parity.get("record_id"):
                prompt_record = str(raw_view_parity.get("record_id"))

    # State [4] elicitation happens before judgement synthesis so a TTY
    # confirmation can mint actor.kind='person' on newly synthesized records.
    # --answers may supply rationale text without disabling TTY confirmation.
    intervals: list[float] = []
    if stdin_isatty and resolved_tier != "F0":
        answers = dict(answers)
        prompts: list[str]
        if resolved_tier == "F2":
            prompts = [
                f"Confirm F2 facet {n} {name} for {prompt_record} [y/N]: "
                for n, name in FACETS
            ]
        else:
            prompts = [f"Confirm {resolved_tier} declaration {prompt_record} facets [y/N/a]: "]
        confirmed = True
        for prompt in prompts:
            prompt_started = time.monotonic()
            try:
                reply = input(prompt).strip()
            except EOFError:
                reply = ""
            intervals.append(time.monotonic() - prompt_started)
            answers["response"] = reply
            folded = reply.casefold()
            if folded in {"a", "accept all", "all"}:
                answers["batch"] = reply
                confirmed = False
                break
            if folded not in {"y", "yes"}:
                confirmed = False
                break
        owner_confirmed = confirmed

    stored = _stored_judgements(store_path, data)
    needed = _collect_judgement_ids(data)
    newly_synthesized = False
    judgements: list[dict[str, Any]]
    if stored and needed and len(stored) >= len({j for j, _ in needed}):
        judgements = stored
    else:
        newly_synthesized = True
        actor: dict[str, Any]
        if stdin_isatty and owner_confirmed:
            actor = {
                "kind": "person",
                "name": (
                    owner_name
                    or os.environ.get("BTH_OWNER_NAME")
                    or os.environ.get("USER")
                    or "owner"
                ),
            }
        else:
            actor = {
                "kind": "agent",
                "name": "parity-dialogue",
                "session_id": "dialogue-local",
            }
        if isinstance(answers.get("actor"), Mapping):
            actor = dict(answers["actor"])
        judgements = _synthesize_judgements(data, answers, actor=actor)

    # F0 non-interactive: structural validation is enough when judgements are not newly minted
    # under owner-attestation rules.
    if resolved_tier == "F0" and (non_interactive or not stdin_isatty):
        issues = validate_declaration(data, allow_draft=draft)
        if issues and not draft:
            return DialogueResult(
                ok=False,
                tier=resolved_tier,
                declaration_path=str(path),
                record_id=rec,
                error="; ".join(str(i) for i in issues),
                error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                warnings=list(classified.warnings),
            )

    report: CheckReport = run_anti_rubber_stamp_gate(
        data,
        judgements,
        tier=resolved_tier,
        newly_synthesized=newly_synthesized,
        stdin_isatty=stdin_isatty,
        answers_supplied=answers_supplied,
        agent_session=_agent_session(),
        owner_confirmed=owner_confirmed,
        answers=answers or None,
        intervals_s=intervals,
        edits=int(answers.get("edits") or 0),
    )
    if (
        report.ok
        and resolved_tier == "F2"
        and stdin_isatty
        and "rubber_stamp_velocity_warning" in report.warnings
    ):
        try:
            velocity_reply = input(
                f"Velocity anomaly on F2 {prompt_record}: re-confirm rulings [y/N]: "
            ).strip()
        except EOFError:
            velocity_reply = ""
        if velocity_reply.casefold() not in {"y", "yes"}:
            return DialogueResult(
                ok=False,
                tier=resolved_tier,
                declaration_path=str(path),
                record_id=rec,
                error="F2 velocity anomaly requires a second TTY owner confirmation",
                error_code=BathosErrorCode.OWNER_ATTESTATION_REQUIRED.value,
                warnings=list(classified.warnings) + list(report.warnings),
            )

    if not report.ok:
        first = report.blocking[0]
        return DialogueResult(
            ok=False,
            tier=resolved_tier,
            declaration_path=str(path),
            record_id=rec,
            warnings=list(classified.warnings) + list(report.warnings),
            exceptions=_exception_dicts(report.items),
            error=first.message,
            error_code=first.code,
        )

    if newly_synthesized:
        _apply_minted_judgement_ids(data, judgements)

    appended_ids: list[str] = []
    if newly_synthesized and store_path is not None:
        try:
            for raw_j in judgements:
                append_judgement(store_path, raw_j, mirror=None)
                appended_ids.append(str(raw_j.get("id") or ""))
            for jid, step in _collect_judgement_ids(data):
                _validate_pre_anchor(store_path, jid, step, not_actor=None)
        except (JudgementError, OSError, ValueError) as exc:
            return DialogueResult(
                ok=False,
                tier=resolved_tier,
                declaration_path=str(path),
                record_id=rec,
                error=str(exc),
                error_code=BathosErrorCode.DOCUMENT_INVALID.value,
            )
    elif store_path is not None:
        for jid, step in needed:
            try:
                _validate_pre_anchor(store_path, jid, step, not_actor=None)
            except (JudgementError, OSError, ValueError) as exc:
                return DialogueResult(
                    ok=False,
                    tier=resolved_tier,
                    declaration_path=str(path),
                    record_id=rec,
                    error=str(exc),
                    error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                )

    if draft:
        _split_clean_room_verifier_toml(data, draft_path)
        payload = payload_from_declaration_dict(data)
        authored = author_parity_declaration(
            payload,
            draft_path,
            force=True,
            actor="cli",
            reason="parity dialogue draft",
            draft=True,
        )
        if not authored.ok:
            return DialogueResult(
                ok=False,
                tier=resolved_tier,
                declaration_path=str(path),
                record_id=rec,
                error=authored.errors[0] if authored.errors else "draft authoring failed",
                error_code=authored.error_code,
            )
        if store_path is not None:
            state_dir = store_path / "dialogues"
            state_dir.mkdir(parents=True, exist_ok=True)
            partition = {
                "clean_room": _is_clean_room_decl(data),
                "implementer_keys": sorted(_implementer_view),
            }
            state = {
                "packet_id": packet_id,
                "tier": resolved_tier,
                "declaration_path": str(path),
                "draft_sha256": authored.sha256,
                "inputs_sha256": inputs_sha,
                "clean_room_partition": partition,
                "facilitation_sha256": hashlib.sha256(
                    json.dumps(_facilitation_bundle, sort_keys=True).encode()
                ).hexdigest(),
            }
            (state_dir / f"{packet_id}.state.json").write_text(
                json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        return DialogueResult(
            ok=True,
            tier=resolved_tier,
            declaration_path=str(draft_path),
            record_id=rec,
            authored_sha256=authored.sha256,
            draft=True,
            warnings=list(classified.warnings) + list(report.warnings),
        )

    out_path = Path(target_path) if target_path else path
    same_target = out_path.resolve() == path.resolve()
    _split_clean_room_verifier_toml(data, out_path)
    payload = payload_from_declaration_dict(data)
    authored = author_parity_declaration(
        payload,
        out_path,
        force=force or same_target,
        actor="cli",
        reason="parity dialogue",
        draft=False,
    )
    if not authored.ok:
        return DialogueResult(
            ok=False,
            tier=resolved_tier,
            declaration_path=str(path),
            record_id=rec,
            error=authored.errors[0] if authored.errors else "authoring failed",
            error_code=authored.error_code,
            warnings=list(classified.warnings),
            judgement_ids=appended_ids,
        )

    declare_payload = None
    declared = False
    if declare:
        from bathos.parity.declare import declare_parity_record

        if resolved_tier in {"F1", "F2"}:
            if store_path is None:
                return DialogueResult(
                    ok=False,
                    tier=resolved_tier,
                    declaration_path=str(out_path),
                    record_id=rec,
                    error="F1/F2 declare requires a parity store with pre-anchored judgements",
                    error_code=BathosErrorCode.INVALID_PARAM.value,
                )
            for jid, step in _collect_judgement_ids(data):
                try:
                    _validate_pre_anchor(store_path, jid, step, not_actor=None)
                except (JudgementError, OSError, ValueError) as exc:
                    return DialogueResult(
                        ok=False,
                        tier=resolved_tier,
                        declaration_path=str(out_path),
                        record_id=rec,
                        error=str(exc),
                        error_code=BathosErrorCode.DOCUMENT_INVALID.value,
                    )

        # Judgements are appended BEFORE declare (pre-anchored ordering invariant).
        try:
            result = declare_parity_record(out_path, parity_store=store_path)
        except (ParityDeclareError, OSError, ValueError) as exc:
            return DialogueResult(
                ok=False,
                tier=resolved_tier,
                declaration_path=str(out_path),
                record_id=rec,
                authored_sha256=authored.sha256,
                judgement_ids=appended_ids or [j for j, _ in needed],
                error=str(exc),
                error_code=BathosErrorCode.DOCUMENT_INVALID.value,
            )
        declared = True
        declare_payload = {
            "record_id": result.record_id,
            "declaration_sha256": result.declaration_sha256,
            "head_commit": result.head_commit,
            "current_head_commit": result.current_head_commit,
            "head_commit_recorded": result.head_commit_recorded,
            "head_commit_note": result.head_commit_note,
        }

    elapsed_ms = (time.monotonic() - t0) * 1000.0
    warnings = list(classified.warnings) + list(report.warnings)
    if resolved_tier == "F0":
        warnings.append(f"f0_dialogue_overhead_ms={elapsed_ms:.1f}")

    return DialogueResult(
        ok=True,
        tier=resolved_tier,
        declaration_path=str(out_path),
        record_id=rec,
        authored_sha256=authored.sha256,
        judgement_ids=appended_ids or [j for j, _ in needed],
        declared=declared,
        warnings=warnings,
        exceptions=_exception_dicts(report.items),
        declare_result=declare_payload,
    )


def refuse_dialogue(report: CheckReport) -> None:
    """Public fail-closed helper used by tests."""
    raise_if_blocked(report)
