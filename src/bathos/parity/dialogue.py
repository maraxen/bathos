"""Declare-time HiTL dialogue loop (#4147 Phase 1).

Eight-state pipeline:
  [1] init & DATA_TIER_RANK tiering
  [2] facilitation prefill (no-op in Phase 1)
  [3] clean-room partition via project_implementer_view
  [4] 8-facet elicitation (TTY / --answers / --draft / --non-interactive)
  [5] judgement synthesis
  [6] fail-closed anti-rubber-stamping gate (zero disk mutation on refusal)
  [7] author_parity_declaration
  [8] pre-anchored judgement append, then declare_parity_record when requested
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
    classify_elicitation,
    raise_if_blocked,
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
from bathos.parity.provenance import project_implementer_view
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
    present = {
        1: bool(parity) and isinstance(decl.get("implementation"), Mapping),
        2: bool(cells),
        3: bool(uses) and isinstance(decl.get("registry"), Mapping),
        4: True,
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
        8: True,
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


def _collect_judgement_ids(decl: Mapping[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for use in decl.get("use") or []:
        if isinstance(use, Mapping) and use.get("judgement_id"):
            found.append((str(use["judgement_id"]), "choose_metric"))
    for tol in decl.get("tolerance") or []:
        if isinstance(tol, Mapping) and tol.get("judgement_id"):
            found.append((str(tol["judgement_id"]), "set_tolerance"))
    for waiver in decl.get("waiver") or []:
        if isinstance(waiver, Mapping) and waiver.get("judgement_id"):
            found.append((str(waiver["judgement_id"]), "waive_cell"))
    return found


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
    resolved_tier = classified.tier if tier in ("", "auto") else tier
    # State [2] facilitation prefill is a Phase 1 no-op.
    facilitation = {"enabled": False, "reason": "phase1_noop"}
    view = project_implementer_view(data)
    from bathos.parity.dialogue_checks import check_tolerance_headroom

    exceptions = check_tolerance_headroom(data)
    rec = ""
    parity = data.get("parity")
    if isinstance(parity, Mapping):
        rec = str(parity.get("record_id") or "")
    return DialoguePlan(
        ok=True,
        tier=str(resolved_tier),
        declaration_path=str(path),
        record_id=rec or record_id,
        facets=_facet_checklist(data),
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
    return synthesized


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
) -> tuple[bool, str]:
    """``--skip-dialogue`` is valid on F0, or when stored judgements already pass checks."""
    classified = classify_elicitation(decl)
    if classified.tier == "F0":
        return True, ""
    stored = _stored_judgements(parity_store, decl)
    needed = _collect_judgement_ids(decl)
    if needed and len(stored) < len(needed):
        return False, "F1/F2 --skip-dialogue requires stored judgements for every judgement-bearing block"
    report = run_anti_rubber_stamp_gate(
        decl,
        stored,
        tier=classified.tier,
        newly_synthesized=False,
        stdin_isatty=False,
        answers_supplied=False,
    )
    if not report.ok:
        return False, report.blocking[0].message
    return True, ""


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
    force: bool = True,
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
    resolved_tier = classified.tier if tier in ("", "auto") else str(tier)
    rec = ""
    parity = data.get("parity")
    if isinstance(parity, Mapping):
        rec = str(parity.get("record_id") or "")

    # State [2] facilitation prefill: Phase 1 no-op.
    _facilitation_bundle = {"enabled": False}

    # State [3] clean-room partition before any prompt rendering.
    _implementer_view = project_implementer_view(data)

    answers = _load_answers(answers_path) if answers_path else {}
    stdin_isatty = bool(sys.stdin.isatty()) and not non_interactive
    answers_supplied = bool(answers_path)
    store_path = Path(parity_store) if parity_store else None

    # State [4] elicitation happens before judgement synthesis so a TTY
    # confirmation can mint actor.kind='person' on newly synthesized records.
    intervals: list[float] = []
    if stdin_isatty and not answers_supplied and resolved_tier != "F0":
        answers = dict(answers)
        prompts: list[str]
        if resolved_tier == "F2":
            prompts = [
                f"Confirm F2 facet {n} {name} for {rec} [y/N]: "
                for n, name in FACETS
            ]
        else:
            prompts = [f"Confirm {resolved_tier} declaration {rec} facets [y/N/a]: "]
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

    if draft:
        draft_path = path.with_name(path.stem + ".draft.toml")
        if path.name.endswith(".parity.bth.toml"):
            draft_path = path.with_name(path.name.replace(".parity.bth.toml", ".parity.draft.toml"))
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
            packet_id = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            state = {
                "packet_id": packet_id,
                "tier": resolved_tier,
                "declaration_path": str(path),
                "draft_sha256": authored.sha256,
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
    payload = payload_from_declaration_dict(data)
    authored = author_parity_declaration(
        payload,
        out_path,
        force=force or out_path.exists(),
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
        )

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
                declaration_path=str(out_path),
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
                    declaration_path=str(out_path),
                    record_id=rec,
                    error=str(exc),
                    error_code=BathosErrorCode.DOCUMENT_INVALID.value,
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
