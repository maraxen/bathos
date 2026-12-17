"""Claim check for clean-room evidence (spec 261209, CR-8 "Claims"; first slice).

One predicate, :func:`claims_independence`, says whether a claim asserts independence. When it
does, :func:`check_independence_claim` is the only gate: this slice has no assessment record, so
every such claim is refused. The lookup for a ``cleanroom_assessment`` ledger entry is written now
so a later slice adds the passing path without restructuring.

Wording rule (AC-8.4): nothing built here contains the bare word that names the claimed property,
outside a delimited ``claim_text`` field. The noun form is allowed, and the output uses it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KIND_CLEANROOM_ASSESSMENT = "cleanroom_assessment"

CODE_NO_ASSESSMENT = "no_assessment"
CODE_LEGACY_UNASSESSED = "legacy_claim_unassessed"
CODE_STORE_UNAVAILABLE = "cleanroom_store_unavailable"

FINDING_LABEL_NOT_CLAIMED = "cleanroom_label_not_claimed"

LINE_NOT_EVIDENCED = "independence: not evidenced"
LINE_NOT_CLAIMED = "independence: not evidenced (not claimed)"

_CLEANROOM_PREFIXES = (LINE_NOT_EVIDENCED, "independence:", "refusal:", "finding:")

_REFERENCE_PARITY_KEYS = ("independent", "clean_room", "claims_independence")
_CONFOUND_KEYS = ("independent", "clean_room")

# AC-8.4: whole-word test for the claimed property, used to scrub text that is not ours.
_WHOLE_WORD = re.compile(r"(?<![A-Za-z0-9_])independent(?![A-Za-z0-9_])")


_FALSE_STRINGS = frozenset({"", "false", "no", "0"})


def _asserts(value: Any) -> bool:
    """Truthiness of one key; a string that spells false (or is empty) does not assert.

    Every other truthy value asserts, so an unrecognised spelling fails closed.
    """
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    return bool(value)


def claims_independence(confound: Mapping[str, Any]) -> bool:
    """True when the confound asserts independence under any of the five accepted keys."""
    raw = confound.get("reference_parity")
    ref_par: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return any(_asserts(ref_par.get(k)) for k in _REFERENCE_PARITY_KEYS) or any(
        _asserts(confound.get(k)) for k in _CONFOUND_KEYS
    )


@dataclass(frozen=True)
class IndependenceCheck:
    refused: bool
    code: str  # "", "no_assessment", "legacy_claim_unassessed", "cleanroom_store_unavailable"
    findings: tuple[str, ...]  # e.g. ("cleanroom_label_not_claimed",)
    lines: tuple[str, ...]  # the first line is always "independence: not evidenced" when asserted
    detail: str = ""


def _scrub(text: str) -> str:
    return _WHOLE_WORD.sub("[word]", text)


def refusal_error(check: IndependenceCheck, run_id: str | None) -> str:
    """The error text for a refused check; no whole-word hit outside quoted claim text.

    Always begins with the fixed line, so a path that drops the notes still shows it.
    `run_id` is None for a confound that cites no parity run.
    """
    if check.code == CODE_LEGACY_UNASSESSED:
        why = (
            "legacy_claim_unassessed: this registered claim has no clean-room assessment; "
            "the claim file is not rewritten"
        )
    elif check.code == CODE_STORE_UNAVAILABLE:
        why = (
            f"{CODE_STORE_UNAVAILABLE}: {_scrub(check.detail) or 'the parity store cannot be read'}"
        )
    else:
        why = "no_assessment: no clean-room assessment is recorded for the record this run cites"
    target = f"run '{run_id}'" if run_id else "a confound that cites no parity run"
    return f"{LINE_NOT_EVIDENCED}; independence claim refused for {target}: {why}"


def check_claim_without_parity_run(*, registered: bool = False) -> IndependenceCheck:
    """Refusal for a confound that asserts independence but cites no parity run.

    There is no run, so there can be no assessment. The parity store is never resolved.
    """
    return _refused(CODE_LEGACY_UNASSESSED if registered else CODE_NO_ASSESSMENT)


def is_cleanroom_text(text: str) -> bool:
    """True for a line or error that the clean-room check produced."""
    return text.startswith(_CLEANROOM_PREFIXES)


def with_claim_text(text: str, label: str) -> str:
    """Append the claim author's label as a delimited `claim_text="..."` field."""
    esc = label.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'{text} claim_text="{esc}"'


def port_provenance_entries(meta: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], str]]:
    """Each `[port_provenance]` entry of a run with its resolved `cleanroom_record_id`.

    A module entry's own value wins; the top-level value is the default (CR-8 "Run-to-record
    mapping"). The top-level block counts as an entry only when it names an upstream or a
    relationship, as the claim check always treated it.
    """
    raw_pp = meta.get("port_provenance")
    if not isinstance(raw_pp, Mapping):
        return []
    default = str(raw_pp.get("cleanroom_record_id") or "").strip()
    out: list[tuple[Mapping[str, Any], str]] = []
    if raw_pp.get("upstream") or raw_pp.get("relationship"):
        out.append((raw_pp, default))
    raw_mods = raw_pp.get("modules")
    if isinstance(raw_mods, list):
        for mod in raw_mods:
            if isinstance(mod, Mapping):
                own = str(mod.get("cleanroom_record_id") or "").strip()
                out.append((mod, own or default))
    return out


def label_without_claim(meta: Mapping[str, Any]) -> bool:
    """True when any port_provenance entry of the run has relationship == "clean_room"."""
    return any(
        str(entry.get("relationship") or "").strip() == "clean_room"
        for entry, _rid in port_provenance_entries(meta)
    )


def check_label_without_claim(meta: Mapping[str, Any]) -> IndependenceCheck:
    """The finding for a clean_room label on a claim that does not assert independence (OD-CR18).

    Never a refusal, and it never resolves the parity store.
    """
    if not label_without_claim(meta):
        return IndependenceCheck(False, "", (), ())
    return IndependenceCheck(False, "", (FINDING_LABEL_NOT_CLAIMED,), (LINE_NOT_CLAIMED,))


def _refused(code: str, detail: str = "") -> IndependenceCheck:
    return IndependenceCheck(
        refused=True,
        code=code,
        findings=(),
        lines=(LINE_NOT_EVIDENCED, f"refusal: {code}"),
        detail=detail,
    )


def _open_ledger(project_root: Path | None) -> tuple[Path | None, str]:
    """Resolve the parity store and verify its ledger chain: (store_root, "") or (None, reason)."""
    from bathos.parity.ledger import verify_chain
    from bathos.parity.store import ParityStoreConfigError, resolve_parity_store

    try:
        res = resolve_parity_store(start_dir=project_root)
    except ParityStoreConfigError as exc:
        return None, f"parity store configuration is malformed: {exc}"
    except Exception as exc:  # noqa: BLE001 - fail closed on any resolution problem
        return None, f"parity store could not be resolved: {exc}"
    if res.path is None:
        return None, f"no parity store is configured ({res.source})"
    try:
        verdict = verify_chain(res.path)
    except Exception as exc:  # noqa: BLE001 - an unreadable ledger is unavailable
        return None, f"ledger could not be read: {exc}"
    if not verdict.ok:
        return None, f"ledger chain fails verification at {verdict.first_broken}: {verdict.reason}"
    return res.path, ""


def _assessment_entries(store_root: Path) -> dict[str, Any]:
    """Latest `cleanroom_assessment` ledger entry per record id (empty until `assess` exists)."""
    from bathos.parity.ledger import read_entries

    latest: dict[str, Any] = {}
    for entry in read_entries(store_root):
        if entry.kind == KIND_CLEANROOM_ASSESSMENT:
            latest[entry.record_id] = entry
    return latest


def check_independence_claim(
    meta: Mapping[str, Any],
    run_id: str,
    *,
    project_root: Path | None,
    registered: bool = False,
) -> IndependenceCheck:
    """Check a run cited by a claim that asserts independence.

    Refused at every gate stage. This slice has no assessment to find, so the outcome is
    `cleanroom_store_unavailable` or `no_assessment` (`legacy_claim_unassessed` for a claim that
    is already registered). The caller invokes this only when `claims_independence` is true, so
    other claims never resolve the store.
    """
    store_root, reason = _open_ledger(project_root)
    if store_root is None:
        return _refused(CODE_STORE_UNAVAILABLE, reason)
    no_assessment = CODE_LEGACY_UNASSESSED if registered else CODE_NO_ASSESSMENT

    entries = port_provenance_entries(meta)
    if not entries or any(not rid for _entry, rid in entries):
        return _refused(no_assessment)
    try:
        assessed = _assessment_entries(store_root)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return _refused(CODE_STORE_UNAVAILABLE, f"ledger could not be read: {exc}")
    if any(rid not in assessed for _entry, rid in entries):
        return _refused(no_assessment)
    # An assessment is evaluated here once `assess` exists (staleness, scope, axis states). Until
    # then no `cleanroom_assessment` entry can be written honestly, so one that is present is not
    # trusted and the claim stays refused.
    logger.warning("cleanroom_assessment entry present for run %s but not yet evaluable", run_id)
    return _refused(no_assessment)


def validate_attest_parity_claim(claim: Any) -> str | None:
    """Validate `[confounds.reference_parity]` mappings and target selection prior to ``attest_parity`` (#4081).

    Returns an error string when a confound has a non-mapping ``reference_parity`` or when
    target selection among multiple bound ``reference_parity`` confounds is ambiguous;
    otherwise returns ``None``.
    """
    confounds = getattr(claim, "confounds", ()) or ()
    parity_confounds: list[Mapping[str, Any]] = []
    for confound in confounds:
        if not isinstance(confound, Mapping) or "reference_parity" not in confound:
            continue
        ref_par = confound.get("reference_parity")
        if not isinstance(ref_par, Mapping):
            return "[confounds.reference_parity] must be a table"
        parity_confounds.append(confound)

    if len(parity_confounds) > 1:
        unbound = [
            c
            for c in parity_confounds
            if not (c.get("reference_parity") or {}).get("parity_record")
            and not (c.get("reference_parity") or {}).get("parity_run_id")
        ]
        if not unbound:
            return (
                f"Claim has {len(parity_confounds)} bound [confounds.reference_parity] blocks; "
                "attest_parity cannot determine which block to update."
            )
    return None
