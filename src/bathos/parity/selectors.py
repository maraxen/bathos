"""Shared canonical cell selector schema & resolution (Spec r2 §1.4, §2)."""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.schema import canonical_json, compute_cell_id

SELECTOR_CRITERIA_KEYS: frozenset[str] = frozenset(
    {
        "cell_ids",
        "use_id",
        "component_id",
        "knob_setting",
        "axis_value",
        "axis_values",
        "data_tier",
        "pairing",
    }
)
NC_DOMAIN_SCOPES: frozenset[str] = frozenset({"agreeing_only", "all_planned"})

_TYPO_SUGGESTIONS: dict[str, str] = {
    "affected_cells": "predicted_cells (on [[discrepancy]]) or cell_ids (inside a selector)",
    "cell_id": "cell_ids",
    "use_ids": "use_id",
    "component_ids": "component_id",
    "knob_settings": "knob_setting",
    "data_tiers": "data_tier",
    "pairings": "pairing",
    "axis": "axis_value",
    "axes": "axis_values",
    "component": "component_id",
    "use": "use_id",
    "tier": "data_tier",
}


class SelectorSchemaError(ValueError):
    """Raised when a cell selector has unknown keys, forbidden fields, or invalid types."""


class SelectorEmptyMatchError(ValueError):
    """Raised when a cell selector matches zero planned cells."""


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_str_sequence(val: Any) -> bool:
    return isinstance(val, Sequence) and not isinstance(val, (str, bytes))


def canonical_value_equal(a: Any, b: Any) -> bool:
    """Return True iff *a* and *b* match with exact key-set and JSON-canonical type equality."""
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if len(a) != len(b) or set(a.keys()) != set(b.keys()):
            return False
        return all(canonical_value_equal(a[k], b[k]) for k in a)
    if _is_str_sequence(a) and _is_str_sequence(b):
        if len(a) != len(b):
            return False
        return all(canonical_value_equal(x, y) for x, y in zip(a, b, strict=True))
    if type(a) is not type(b):
        return False
    return bool(a == b) and canonical_json(a) == canonical_json(b)


def _normalize_str_or_list(val: Any, key: str) -> tuple[str, ...]:
    if _is_nonempty_str(val):
        return (str(val),)
    if _is_str_sequence(val):
        items = list(val)
        if not items or not all(_is_nonempty_str(x) for x in items):
            raise SelectorSchemaError(f"selector.{key} list must contain only non-empty strings")
        return tuple(str(x) for x in items)
    raise SelectorSchemaError(
        f"selector.{key} must be a non-empty string or non-empty list of strings"
    )


def _normalize_mapping_or_list(val: Any, key: str) -> tuple[Mapping[str, Any], ...]:
    if isinstance(val, Mapping):
        return (val,)
    if _is_str_sequence(val):
        items = list(val)
        if not items or not all(isinstance(x, Mapping) for x in items):
            raise SelectorSchemaError(f"selector.{key} list must contain only tables")
        return tuple(items)
    raise SelectorSchemaError(f"selector.{key} must be a table or non-empty list of tables")


def _validate_single_selector(
    selector: Mapping[str, Any],
    *,
    allow_domain_scope: bool = False,
) -> dict[str, Any]:
    if not isinstance(selector, Mapping):
        raise SelectorSchemaError(f"cell selector must be a table, got {type(selector).__name__}")

    allowed = set(SELECTOR_CRITERIA_KEYS)
    if allow_domain_scope:
        allowed.add("domain_scope")

    for raw_key in selector:
        key = str(raw_key)
        if key == "baseline_status":
            raise SelectorSchemaError(
                "selector key 'baseline_status' is forbidden so selectors never depend on post-run baseline status"
            )
        if key == "domain_scope" and not allow_domain_scope:
            raise SelectorSchemaError(
                "selector key 'domain_scope' is only permitted on negative_control selectors"
            )
        if key not in allowed:
            hint = _TYPO_SUGGESTIONS.get(key)
            if hint is None:
                close = difflib.get_close_matches(key, sorted(allowed), n=1, cutoff=0.5)
                hint = close[0] if close else ""
            suffix = f"; did you mean {hint!r}?" if hint else ""
            raise SelectorSchemaError(f"unknown cell selector key {key!r}{suffix}")

    if "axis_value" in selector and "axis_values" in selector:
        raise SelectorSchemaError("selector cannot combine 'axis_value' and 'axis_values'")

    if "domain_scope" in selector:
        ds = selector["domain_scope"]
        if not isinstance(ds, str) or ds not in NC_DOMAIN_SCOPES:
            raise SelectorSchemaError(
                f"selector.domain_scope must be one of {sorted(NC_DOMAIN_SCOPES)}, got {ds!r}"
            )

    criteria_present = [k for k in selector if k in SELECTOR_CRITERIA_KEYS]
    if not criteria_present:
        raise SelectorSchemaError("cell selector must specify at least one cell criterion")

    normalized: dict[str, Any] = {}
    if "cell_ids" in selector:
        raw_cids = selector["cell_ids"]
        if not _is_str_sequence(raw_cids):
            raise SelectorSchemaError("selector.cell_ids must be a non-empty list of strings")
        cids = list(raw_cids)
        if not cids or not all(_is_nonempty_str(c) for c in cids):
            raise SelectorSchemaError(
                "selector.cell_ids must be a non-empty list of non-empty strings"
            )
        normalized["cell_ids"] = tuple(str(c) for c in cids)

    for str_key in ("use_id", "component_id", "data_tier", "pairing"):
        if str_key in selector:
            normalized[str_key] = _normalize_str_or_list(selector[str_key], str_key)

    if "knob_setting" in selector:
        normalized["knob_setting"] = _normalize_mapping_or_list(
            selector["knob_setting"], "knob_setting"
        )

    if "axis_value" in selector:
        av = selector["axis_value"]
        if not isinstance(av, Mapping):
            raise SelectorSchemaError("selector.axis_value must be a table")
        normalized["axis_value"] = (av,)
    elif "axis_values" in selector:
        avs = selector["axis_values"]
        if not _is_str_sequence(avs):
            raise SelectorSchemaError("selector.axis_values must be a non-empty list of tables")
        av_list = list(avs)
        if not av_list or not all(isinstance(x, Mapping) for x in av_list):
            raise SelectorSchemaError("selector.axis_values must be a non-empty list of tables")
        normalized["axis_value"] = tuple(av_list)

    return normalized


def validate_cell_selector_syntax(
    selector: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    allow_domain_scope: bool = False,
) -> None:
    """Validate one selector table or a sequence of selector tables without matching cells."""
    if isinstance(selector, Mapping):
        _validate_single_selector(selector, allow_domain_scope=allow_domain_scope)
        return
    if _is_str_sequence(selector):
        items = list(selector)
        if not items:
            raise SelectorSchemaError("cell selector list must not be empty")
        for item in items:
            _validate_single_selector(item, allow_domain_scope=allow_domain_scope)
        return
    raise SelectorSchemaError(
        f"cell selector must be a table or list of tables, got {type(selector).__name__}"
    )


def _cell_id_for_row(cell: Mapping[str, Any]) -> str:
    raw_cid = cell.get("cell_id")
    if isinstance(raw_cid, str) and raw_cid.strip():
        return raw_cid.strip()
    return compute_cell_id(
        str(cell.get("component_id", "")),
        str(cell.get("use_id", "")),
        cell.get("knob_setting", {}),
        cell.get("axis_value", {}),
        str(cell.get("data_tier", "")),
        str(cell.get("pairing", "")),
    )


def _cell_matches_normalized(
    cell: Mapping[str, Any], cell_id: str, norm: Mapping[str, Any]
) -> bool:
    if "cell_ids" in norm and cell_id not in norm["cell_ids"]:
        return False
    for str_key in ("use_id", "component_id", "data_tier", "pairing"):
        if str_key in norm and str(cell.get(str_key, "")) not in norm[str_key]:
            return False
    if "knob_setting" in norm:
        cell_ks = cell.get("knob_setting")
        if not isinstance(cell_ks, Mapping):
            return False
        if not any(canonical_value_equal(cell_ks, cand) for cand in norm["knob_setting"]):
            return False
    if "axis_value" in norm:
        cell_av = cell.get("axis_value")
        if not isinstance(cell_av, Mapping):
            return False
        if not any(canonical_value_equal(cell_av, cand) for cand in norm["axis_value"]):
            return False
    return True


def resolve_cell_selector(
    selector: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    planned_cells: Sequence[Mapping[str, Any]],
    *,
    allow_domain_scope: bool = False,
) -> list[str]:
    """Validate *selector* and return sorted matched ``cell_id`` values from *planned_cells*.

    Every individual selector table MUST match at least one cell in *planned_cells*,
    otherwise :class:`SelectorEmptyMatchError` is raised.
    """
    if isinstance(selector, Mapping):
        items: list[Mapping[str, Any]] = [selector]
    elif _is_str_sequence(selector):
        items = list(selector)
        if not items:
            raise SelectorSchemaError("cell selector list must not be empty")
    else:
        raise SelectorSchemaError(
            f"cell selector must be a table or list of tables, got {type(selector).__name__}"
        )

    materialized: list[tuple[Mapping[str, Any], str]] = [
        (cell, _cell_id_for_row(cell)) for cell in planned_cells if isinstance(cell, Mapping)
    ]

    matched_ids: set[str] = set()
    for idx, item in enumerate(items):
        norm = _validate_single_selector(item, allow_domain_scope=allow_domain_scope)
        item_matches = [
            cid for cell, cid in materialized if _cell_matches_normalized(cell, cid, norm)
        ]
        if not item_matches:
            raise SelectorEmptyMatchError(
                f"cell selector[{idx}] ({canonical_json(dict(item))}) matched 0 planned cells"
            )
        matched_ids.update(item_matches)
    return sorted(matched_ids)
