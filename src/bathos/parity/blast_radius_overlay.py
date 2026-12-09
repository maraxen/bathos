"""WP21b blast-radius propagation overlay hook (Spec 261123 §3.2, §3.11.2, §7.5, §12.2 WP21b).

Thin overlay wrapper delegating blast-radius ledger and run-id pin queries to
``bathos.parity.pins`` (WP45 unified staleness & pin query layer).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.blast_radius import BlastRadiusRecord
from bathos.config import default_catalog_dir
from bathos.parity.pins import (
    collect_cell_run_ids,
    fold_active_blast_anchors,
    format_blast_radius_flag,
    query_cell_blast_radius_flags,
    read_run_blast_radius_records,
)

if TYPE_CHECKING:
    from bathos.parity.grader import CellOverlayHook, ContextCellHook
    from bathos.parity.grader_core import GradeContext

_SKIPPED_VERDICTS = frozenset({"waived", "not_covered"})

# Re-export unified query helpers for backwards compatibility with internal callers/tests.
_fold_active_anchors = fold_active_blast_anchors
_read_ledger_records_for_runs = read_run_blast_radius_records


def _resolve_catalog_dir(
    catalog_dir: Path | str | None,
    context: GradeContext | None,
) -> Path | None:
    if catalog_dir is not None:
        return Path(catalog_dir)
    if context is not None:
        ctx_cat = getattr(context, "catalog_dir", None)
        if ctx_cat is not None:
            return Path(ctx_cat)
        if getattr(context, "portable_context", None) is not None:
            return None
        if getattr(context, "validity_by_id", None) is not None and hasattr(context, "catalog_dir"):
            return None
    return default_catalog_dir()


def _resolve_validity_map(context: GradeContext | None) -> Mapping[str, Any]:
    if context is None:
        return {}
    direct = getattr(context, "validity_by_id", None)
    if isinstance(direct, Mapping) and direct:
        return direct
    portable_ctx = getattr(context, "portable_context", None)
    if portable_ctx is not None:
        pv = getattr(portable_ctx, "validity_by_id", None)
        if isinstance(pv, Mapping):
            return pv
    return {}


def _active_candidate_runs(cell: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return ``(usable_run_ids, hidden_candidate_run_ids)`` excluding superseded runs."""
    usable, hidden, _aux = collect_cell_run_ids(cell)
    return usable, hidden


def apply_blast_radius_to_cell(
    cell: dict[str, Any],
    declaration: Mapping[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    context: GradeContext | None = None,
) -> list[str]:
    """Propagate active blast-radius anchors to *cell* in place; returns overlay strings (empty)."""
    _ = declaration
    verdict = str(cell.get("verdict", ""))
    if verdict in _SKIPPED_VERDICTS:
        return []

    cat = _resolve_catalog_dir(catalog_dir, context)
    validity_map = _resolve_validity_map(context)
    matched_flags, saw_affected_hidden = query_cell_blast_radius_flags(
        cell,
        catalog_dir=cat,
        validity_map=validity_map,
        context=context,
    )
    if not matched_flags:
        return []

    flags = cell.setdefault("flags", [])
    if isinstance(flags, list):
        for flag in sorted(matched_flags):
            if flag not in flags:
                flags.append(flag)

    if verdict in ("pass", "contested", "inconclusive") or (
        verdict == "not_run" and saw_affected_hidden
    ):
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
    resolved = Path(catalog_dir) if catalog_dir is not None else None

    def blast_radius_overlay_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
    ) -> list[str]:
        return apply_blast_radius_to_cell(cell, declaration, catalog_dir=resolved)

    return blast_radius_overlay_hook


def make_blast_radius_context_hook(catalog_dir: Path | str | None = None) -> ContextCellHook:
    """Return a ``grader.ContextCellHook`` querying active anchors in *catalog_dir* or *context*."""
    resolved = Path(catalog_dir) if catalog_dir is not None else None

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


__all__ = [
    "BlastRadiusRecord",
    "apply_blast_radius_overlays",
    "apply_blast_radius_to_cell",
    "format_blast_radius_flag",
    "install_blast_radius_overlay",
    "make_blast_radius_context_hook",
    "make_blast_radius_overlay_hook",
    "uninstall_blast_radius_overlay",
]
