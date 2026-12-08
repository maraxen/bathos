"""WP21b blast-radius propagation overlay hook (Spec 261123 §3.2, §3.11.2, §7.5, §12.2 WP21b).

Queries active (uncleared) entries in ``blast_radius_ledger`` via ``bathos.blast_radius``
read helpers (never calling ``duckdb.connect`` directly — AC-18) for the evidence runs
referenced by each parity cell:
- Unaffected or cleared records/cells are left completely unchanged.
- Active ``affected`` or ``unverifiable`` anchors mark passing/contested/hidden-run cells
  ``inconclusive`` and attach ``blast_radius:<anchor>`` to ``cell["flags"]``.
- Existing ``fail`` verdicts keep ``verdict == "fail"`` (precedence over ``inconclusive``)
  and still receive ``blast_radius:<anchor>``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.blast_radius import BlastRadiusRecord, latest_ledger_record
from bathos.config import default_catalog_dir

if TYPE_CHECKING:
    from bathos.parity.grader import CellOverlayHook, ContextCellHook
    from bathos.parity.grader_core import GradeContext

_ACTIVE_BLAST_STATES = frozenset({"affected", "unverifiable"})
_SKIPPED_VERDICTS = frozenset({"waived", "not_covered"})
_ORDERING_EXCLUSION_FLAGS = frozenset(
    {
        "ordering_unanchored",
        "ordering_before_anchor",
        "non_confirmatory_run",
        "stage_not_confirmatory",
        "ordering_other_version",
    }
)


def format_blast_radius_flag(record: BlastRadiusRecord) -> str:
    """Format ``blast_radius:<anchor>`` flag from a ``BlastRadiusRecord``."""
    kind = (record.anchor_kind or "").strip()
    val = (record.anchor_value or "").strip()
    if kind and val:
        anchor = val if val.startswith(f"{kind}:") else f"{kind}:{val}"
    elif val:
        anchor = val
    elif kind:
        anchor = kind
    else:
        anchor = "unknown"
    return f"blast_radius:{anchor}"


def _is_active_anchor(record: BlastRadiusRecord | None) -> bool:
    return record is not None and record.to_state in _ACTIVE_BLAST_STATES


def _active_candidate_runs(cell: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return ``(usable_run_ids, hidden_candidate_run_ids)`` excluding superseded runs."""
    superseded = {str(r) for r in (cell.get("superseded_run_ids") or ()) if r}
    usable: list[str] = []
    seen_usable: set[str] = set()
    for rv in cell.get("run_verdicts") or ():
        if isinstance(rv, Mapping) and rv.get("run_id"):
            rid = str(rv["run_id"])
            if rid not in superseded and rid not in seen_usable:
                seen_usable.add(rid)
                usable.append(rid)

    hidden_candidates: list[str] = []
    seen_hidden: set[str] = set()
    for raw_rid in cell.get("evidence_run_ids") or ():
        if not raw_rid:
            continue
        rid = str(raw_rid)
        if rid in superseded or rid in seen_usable or rid in seen_hidden:
            continue
        seen_hidden.add(rid)
        hidden_candidates.append(rid)
    return usable, hidden_candidates


def apply_blast_radius_to_cell(
    cell: dict[str, Any],
    declaration: Mapping[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    context: GradeContext | None = None,
) -> list[str]:
    """Propagate active blast-radius anchors to *cell* in place; returns overlay strings (empty)."""
    _ = (declaration, context)
    verdict = str(cell.get("verdict", ""))
    if verdict in _SKIPPED_VERDICTS:
        return []

    cat = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    if not cat.exists():
        return []

    usable_rids, hidden_rids = _active_candidate_runs(cell)
    if not usable_rids and not hidden_rids:
        return []

    matched_flags: list[str] = []
    saw_affected_hidden = False
    existing_flags = set(str(f) for f in (cell.get("flags") or ()))

    def _check_run(rid: str, *, allow_unverifiable: bool) -> None:
        nonlocal saw_affected_hidden
        rec = latest_ledger_record(cat, "run", rid)
        if not _is_active_anchor(rec):
            return
        assert rec is not None
        if rec.to_state == "unverifiable" and not allow_unverifiable:
            return
        if rec.to_state == "affected":
            saw_affected_hidden = True
        flag = format_blast_radius_flag(rec)
        if flag not in matched_flags:
            matched_flags.append(flag)

    for rid in sorted(usable_rids):
        _check_run(rid, allow_unverifiable=True)

    # Runs not in run_verdicts may have been hidden by resolve_validity (to_state == "affected"),
    # or passed directly in unit-test cell dicts that omit run_verdicts.
    has_direct_verdict_without_rv = not usable_rids and verdict in ("pass", "fail", "inconclusive", "contested")
    skip_other_version_not_run = (
        verdict == "not_run"
        and not usable_rids
        and bool(existing_flags & _ORDERING_EXCLUSION_FLAGS)
    )
    if not skip_other_version_not_run:
        for rid in sorted(hidden_rids):
            if has_direct_verdict_without_rv:
                _check_run(rid, allow_unverifiable=True)
            else:
                # Only treat a run absent from run_verdicts as implicated if it was actually hidden
                # by blast radius ("affected"), or if ordering exclusion didn't drop it.
                _check_run(rid, allow_unverifiable=False)

    if not matched_flags:
        return []

    flags = cell.setdefault("flags", [])
    if isinstance(flags, list):
        for flag in sorted(matched_flags):
            if flag not in flags:
                flags.append(flag)

    # Precedence (§3.11.2 / axes.py): fail stays fail; pass/contested/inconclusive and
    # blast-radius-hidden not_run become inconclusive.
    if verdict in ("pass", "contested", "inconclusive") or (verdict == "not_run" and saw_affected_hidden):
        cell["verdict"] = "inconclusive"

    return []


def apply_blast_radius_overlays(
    cells: Sequence[dict[str, Any]],
    declaration: Mapping[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    context: GradeContext | None = None,
) -> None:
    """Apply blast-radius propagation across a sequence of evaluated parity cells."""
    for cell in cells:
        apply_blast_radius_to_cell(cell, declaration, catalog_dir=catalog_dir, context=context)


def make_blast_radius_overlay_hook(catalog_dir: Path | str | None = None) -> CellOverlayHook:
    """Return a ``grader.CellOverlayHook`` querying active anchors in *catalog_dir*."""
    resolved = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()

    def blast_radius_overlay_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
    ) -> list[str]:
        return apply_blast_radius_to_cell(cell, declaration, catalog_dir=resolved)

    return blast_radius_overlay_hook


def make_blast_radius_context_hook(catalog_dir: Path | str | None = None) -> ContextCellHook:
    """Return a ``grader.ContextCellHook`` querying active anchors in *catalog_dir*."""
    resolved = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()

    def blast_radius_context_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
        context: GradeContext,
    ) -> list[str]:
        return apply_blast_radius_to_cell(cell, declaration, catalog_dir=resolved, context=context)

    return blast_radius_context_hook


def install_blast_radius_overlay(
    catalog_dir: Path | str | None = None,
    *,
    as_context_hook: bool = False,
) -> CellOverlayHook | ContextCellHook:
    """Register the WP21b blast-radius hook with ``grader`` and return the registered hook."""
    from bathos.parity.grader import register_context_hook, register_overlay_hook

    if as_context_hook:
        ctx_hook = make_blast_radius_context_hook(catalog_dir)
        register_context_hook(ctx_hook)
        return ctx_hook
    ov_hook = make_blast_radius_overlay_hook(catalog_dir)
    register_overlay_hook(ov_hook)
    return ov_hook


def uninstall_blast_radius_overlay(hook: CellOverlayHook | ContextCellHook) -> bool:
    """Remove *hook* from ``grader._REGISTERED_OVERLAY_HOOKS`` / ``_REGISTERED_CONTEXT_HOOKS``."""
    import bathos.parity.grader as grader_mod

    removed = False
    kept_ov = [h for h in grader_mod._REGISTERED_OVERLAY_HOOKS if h is not hook]
    if len(kept_ov) != len(grader_mod._REGISTERED_OVERLAY_HOOKS):
        grader_mod._REGISTERED_OVERLAY_HOOKS[:] = kept_ov
        removed = True
    kept_ctx = [h for h in grader_mod._REGISTERED_CONTEXT_HOOKS if h is not hook]
    if len(kept_ctx) != len(grader_mod._REGISTERED_CONTEXT_HOOKS):
        grader_mod._REGISTERED_CONTEXT_HOOKS[:] = kept_ctx
        removed = True
    return removed
