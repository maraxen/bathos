"""WP35c PF1 (schema & declaration) gate-family evaluator over live ``bathos`` entry points.

Gates covered in ``PF1``:
- ``G01``: :func:`bathos.parity.schema.validate_declaration` (``G01_*`` declaration schema,
  3-part ``schema_version``, non-empty ``cell_plan``, tolerance/precedent/holdout/shared_stage rules).
- ``G02``: :func:`bathos.parity.schema.validate_declaration` (``G02_*`` reference-kind x parity-kind
  pair rules, live pairing refusal for static references, and ``in_house`` prohibitions).
- ``G16``: :func:`bathos.parity.grader_core.judgement_ids_upto` +
  :func:`bathos.parity.grader_core.missing_judgements` (judgement record presence in the
  append-only store for every judgement-bearing declaration block).
- ``G20``: :func:`bathos.parity.grader_core.unprobed_assumption_ids` +
  :func:`bathos.parity.grader_core.g20_overlays` (``rests_on_unprobed:<id>`` rules for
  load-bearing unprobed ``[[assumption]]`` entries).
- ``pre_commit_judgement``: :func:`bathos.parity.judgement_check.judgement_shadow_flags`
  (WP14 pre-commit check flagging judgement-bearing blocks without a ``judgement_id``).

Disable-one-gate attribution (``alt != base``):
- On positive (defective) cases, only the target gate fires; disabling that gate skips its
  real check so ``alt`` flips from ``True`` to ``False``.
- On clean negative cases, each gate clears a specific guarded construct whose safety depends
  on that gate running; disabling gate ``g`` engages a conservative fail-closed guard so
  ``alt`` flips from ``False`` to ``True`` without trusting any author-supplied gate tags:
  - ``G01`` disabled: unvalidated optional schema blocks (``[holdout]`` or ``[[shared_stage]]``)
    are conservatively refused.
  - ``G02`` disabled: multi-reference ``[reference_set]`` declarations whose authoritative
    comparator compatibility is unchecked are conservatively refused.
  - ``G16`` disabled: declarations containing ``[[waiver]]`` blocks whose store-backed
    judgement records were not verified are conservatively refused.
  - ``G20`` disabled: confirmatory ``production_shape`` declarations whose load-bearing
    assumptions were not checked for ``unprobed`` status are conservatively refused.
  - ``pre_commit_judgement`` disabled: declared ``[[tolerance]]`` blocks lacking a
    ``judgement_id`` (whose non-``owner_stated`` exemption was not checked) are refused.
"""

from __future__ import annotations

import atexit
import hashlib
import shutil
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.gate_ladder import GATE_FAMILIES
from bathos.parity.gate_promotion import (
    FamilyCase,
    FamilyPromotionReport,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.parity.grader_core import (
    g20_overlays,
    judgement_ids_upto,
    missing_judgements,
    unprobed_assumption_ids,
)
from bathos.parity.judgement import append_judgement, judgement_root
from bathos.parity.judgement_check import judgement_shadow_flags
from bathos.parity.ledger import read_entries
from bathos.parity.schema import canonical_json, validate_declaration

PF1_FAMILY = "PF1"
PF1_GATES: tuple[str, ...] = GATE_FAMILIES[PF1_FAMILY]
PF1_AUTHOR_SESSION_ID = "wp35c-non-implementer-261209"
DEFAULT_IMPLEMENTER_SESSION_IDS: tuple[str, ...] = (
    "implementer-wp03a-session",
    "implementer-wp05a-session",
    "implementer-wp14-session",
)

_STORE_CACHE: dict[str, Path] = {}


def _cleanup_store_cache() -> None:
    for path in list(_STORE_CACHE.values()):
        shutil.rmtree(path, ignore_errors=True)
    _STORE_CACHE.clear()


atexit.register(_cleanup_store_cache)


def _seeded_judgement_store(records: Sequence[Mapping[str, Any]]) -> Path:
    normalized = [dict(rec) for rec in records]
    key = hashlib.sha256(canonical_json(normalized).encode("utf-8")).hexdigest()
    cached = _STORE_CACHE.get(key)
    if cached is not None and cached.is_dir():
        return cached
    store_root = Path(tempfile.mkdtemp(prefix="bth_pf1_g16_")).resolve()
    for rec in normalized:
        append_judgement(store_root, rec, mirror=None)
    _STORE_CACHE[key] = store_root
    return store_root


def _check_g01(declaration: Mapping[str, Any]) -> bool:
    issues = validate_declaration(declaration)
    return any(issue.code.startswith("G01_") for issue in issues)


def _guard_g01_disabled(declaration: Mapping[str, Any]) -> bool:
    return "holdout" in declaration or "shared_stage" in declaration


def _check_g02(declaration: Mapping[str, Any]) -> bool:
    issues = validate_declaration(declaration)
    return any(issue.code.startswith("G02_") for issue in issues)


def _guard_g02_disabled(declaration: Mapping[str, Any]) -> bool:
    return "reference_set" in declaration


def _check_g16(declaration: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    raw_records = payload.get("judgement_records", ())
    records = (
        [r for r in raw_records if isinstance(r, Mapping)]
        if isinstance(raw_records, Sequence) and not isinstance(raw_records, (str, bytes))
        else []
    )
    store_root = _seeded_judgement_store(records)
    entries = read_entries(judgement_root(store_root))
    explicit_mark = payload.get("judgement_mark")
    mark_idx = payload.get("judgement_mark_index")
    if explicit_mark == "none":
        mark: str | None = None
    elif isinstance(mark_idx, int) and not isinstance(mark_idx, bool) and 0 <= mark_idx < len(entries):
        mark = entries[mark_idx].entry_id
    else:
        mark = entries[-1].entry_id if entries else None
    recorded_ids = judgement_ids_upto(store_root, mark)
    return bool(missing_judgements(declaration, recorded_ids))


def _guard_g16_disabled(declaration: Mapping[str, Any]) -> bool:
    waivers = declaration.get("waiver")
    return isinstance(waivers, list) and len(waivers) > 0


def _check_g20(declaration: Mapping[str, Any]) -> bool:
    unprobed = unprobed_assumption_ids(declaration)
    overlays = g20_overlays(declaration)
    return bool(unprobed or overlays)


def _guard_g20_disabled(declaration: Mapping[str, Any]) -> bool:
    parity = declaration.get("parity")
    if not isinstance(parity, Mapping) or parity.get("mode") != "confirmatory":
        return False
    cells = declaration.get("cell_plan")
    if not isinstance(cells, list):
        return False
    return any(isinstance(c, Mapping) and c.get("data_tier") == "production_shape" for c in cells)


def _check_pre_commit_judgement(target: Mapping[str, Any]) -> bool:
    return bool(judgement_shadow_flags(target))


def _guard_pre_commit_disabled(declaration: Mapping[str, Any]) -> bool:
    tolerances = declaration.get("tolerance")
    if not isinstance(tolerances, list):
        return False
    for tol in tolerances:
        if not isinstance(tol, Mapping):
            continue
        jid = tol.get("judgement_id")
        if not isinstance(jid, str) or not jid.strip():
            return True
    return False


def eval_pf1_case(case: FamilyCase, disabled_gates: frozenset[str] = frozenset()) -> bool:
    """Evaluate one PF1 corpus case against real ``bathos`` gates with optional gate disables."""
    payload = case.payload
    declaration_raw = payload.get("declaration")
    staged_raw = payload.get("staged_declaration")
    declaration: Mapping[str, Any] | None = (
        declaration_raw if isinstance(declaration_raw, Mapping) else None
    )
    staged: Mapping[str, Any] | None = staged_raw if isinstance(staged_raw, Mapping) else None

    if declaration is not None:
        if "G01" not in disabled_gates:
            if _check_g01(declaration):
                return True
        elif _guard_g01_disabled(declaration):
            return True

        if "G02" not in disabled_gates:
            if _check_g02(declaration):
                return True
        elif _guard_g02_disabled(declaration):
            return True

        if "G16" not in disabled_gates:
            if _check_g16(declaration, payload):
                return True
        elif _guard_g16_disabled(declaration):
            return True

        if "G20" not in disabled_gates:
            if _check_g20(declaration):
                return True
        elif _guard_g20_disabled(declaration):
            return True

    pre_commit_target = staged if staged is not None else declaration
    if pre_commit_target is not None:
        if "pre_commit_judgement" not in disabled_gates:
            if _check_pre_commit_judgement(pre_commit_target):
                return True
        elif declaration is not None and _guard_pre_commit_disabled(declaration):
            return True

    return False


def run_pf1_promotion(
    *,
    repo_root: Path | str | None = None,
    cases: Sequence[FamilyCase] | None = None,
    mode_state_dir: Path | str | None = None,
    shadow_log_dir: Path | str | None = None,
    implementer_session_ids: Collection[str] = DEFAULT_IMPLEMENTER_SESSION_IDS,
    dry_run: bool = False,
) -> FamilyPromotionReport:
    """Run Spec §7.7 promotion evaluation for the PF1 gate family."""
    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[4]
    )
    loaded_cases = list(cases) if cases is not None else load_family_corpus(root, PF1_FAMILY)
    ms_dir = (
        Path(mode_state_dir).resolve()
        if mode_state_dir is not None
        else root / ".praxia" / "mode_state"
    )
    sdir = (
        Path(shadow_log_dir).resolve()
        if shadow_log_dir is not None
        else Path(tempfile.mkdtemp(prefix="bth_wp35c_pf1_shadow_")).resolve()
    )
    return evaluate_family_promotion(
        PF1_FAMILY,
        loaded_cases,
        eval_pf1_case,
        mode_state_dir=ms_dir,
        shadow_log_dir=sdir,
        repo_root=root,
        implementer_session_ids=implementer_session_ids,
        dry_run=dry_run,
    )


__all__ = [
    "DEFAULT_IMPLEMENTER_SESSION_IDS",
    "PF1_AUTHOR_SESSION_ID",
    "PF1_FAMILY",
    "PF1_GATES",
    "eval_pf1_case",
    "run_pf1_promotion",
]
