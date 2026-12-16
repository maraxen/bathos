"""Component tree validation, consistency flags, first divergence, and nondegeneracy (WP06; spec 261123 §3.5).

Implements §3.5 rules 1-4:
1. No inferred verdicts (parents never inferred from children or vice versa).
2. Consistency flags per ``(use_id, knob_setting, axis_value)``:
   - ``masked_divergence``: a composite parent passes while a descendant fails.
   - ``unlocated_divergence``: a composite parent fails while every declared child passes.
3. First diverging component: depth-first post-order walk by ``order`` (children before composite
   parent), finding the first component with verdict ``fail`` in the slice, **gated on a passed
   localisation control** (refuses with ``status="not_defined"`` without one).
4. Nondegeneracy checks before comparison:
   - shape, dtype, and finiteness (expected finiteness from reference);
   - ``numel > 1`` all-zero or constant (zero variance / all equal) on either/both sides -> ``degenerate``;
   - 1-element scalar (``numel == 1``) constant across ``n > 1`` distinct inputs -> ``degenerate``;
   - ``allow_constant=True`` AND matching declared ``expected_value`` -> ``nondegenerate``.

No imports of ``torch``, ``jax``, or ``xtrax``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from bathos.errors import ComponentTreeError
from bathos.parity.schema import COMPONENT_KINDS


def _canonical_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class ComponentNode:
    """Validated node in a declared ``[[component]]`` tree."""

    id: str
    parent: str
    kind: str
    order: int
    seam: dict[str, Any]
    reference_seam: dict[str, Any] | None
    children: tuple[str, ...]
    depth: int

    @property
    def is_composite(self) -> bool:
        return bool(self.children)

    @property
    def is_leaf(self) -> bool:
        return not self.children


@dataclass(frozen=True)
class ComponentTree:
    """Validated component tree with deterministic depth-first execution order."""

    nodes: dict[str, ComponentNode]
    roots: tuple[str, ...]
    execution_order: tuple[str, ...]
    pre_order: tuple[str, ...]

    @property
    def leaf_ids(self) -> frozenset[str]:
        return frozenset(cid for cid, node in self.nodes.items() if node.is_leaf)

    @property
    def composite_ids(self) -> frozenset[str]:
        return frozenset(cid for cid, node in self.nodes.items() if node.is_composite)

    def is_composite(self, component_id: str) -> bool:
        return self.nodes[component_id].is_composite

    def children(self, component_id: str) -> tuple[str, ...]:
        return self.nodes[component_id].children

    def descendants(self, component_id: str) -> tuple[str, ...]:
        """Return all proper descendants in execution order."""
        out: list[str] = []

        def _visit(cid: str) -> None:
            for ch in self.nodes[cid].children:
                _visit(ch)
                out.append(ch)

        _visit(component_id)
        return tuple(out)

    def to_records(self) -> list[dict[str, Any]]:
        """Serialize tree nodes in pre-order for result/report metadata."""
        return [
            {
                "id": n.id,
                "parent": n.parent,
                "kind": n.kind,
                "order": n.order,
                "role": "composite" if n.is_composite else "leaf",
                "children": list(n.children),
            }
            for cid in self.pre_order
            for n in (self.nodes[cid],)
        ]


def validate_component_tree(
    components: Sequence[Mapping[str, Any]],
    *,
    execution_order: Sequence[str] | None = None,
    require_distinct_sibling_orders: bool = True,
) -> ComponentTree:
    """Validate ``[[component]]`` structure, acyclicity, leaf/composite roles, and execution order."""
    if (
        not isinstance(components, Sequence)
        or isinstance(components, (str, bytes))
        or not components
    ):
        raise ComponentTreeError("[[component]] must be a non-empty sequence of tables")

    raw_by_id: dict[str, Mapping[str, Any]] = {}
    parents: dict[str, str] = {}
    orders: dict[str, int] = {}
    has_order: dict[str, bool] = {}

    for idx, comp in enumerate(components):
        if not isinstance(comp, Mapping):
            raise ComponentTreeError(f"component[{idx}] must be a table")
        cid = comp.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise ComponentTreeError(f"component[{idx}].id must be a non-empty string")
        cid = cid.strip()
        if cid in raw_by_id:
            raise ComponentTreeError(f"duplicate component id {cid!r}")

        kind = comp.get("kind")
        if not isinstance(kind, str) or kind not in COMPONENT_KINDS:
            raise ComponentTreeError(
                f"component[{idx}].kind {kind!r} must be one of {sorted(COMPONENT_KINDS)}"
            )

        parent = comp.get("parent")
        if not isinstance(parent, str):
            raise ComponentTreeError(f"component[{idx}].parent must be a string")
        if parent == cid:
            raise ComponentTreeError(f"component {cid!r} has a self-referential parent cycle")

        seam = comp.get("seam")
        if (
            not isinstance(seam, Mapping)
            or not isinstance(seam.get("adapter"), str)
            or not seam["adapter"].strip()
        ):
            raise ComponentTreeError(
                f"component[{idx}].seam must be a table with non-empty 'adapter'"
            )
        if not isinstance(seam.get("locator"), str):
            raise ComponentTreeError(f"component[{idx}].seam.locator must be a string")

        raw_order = comp.get("order")
        if raw_order is not None:
            if isinstance(raw_order, bool) or not isinstance(raw_order, int) or raw_order < 0:
                raise ComponentTreeError(f"component[{idx}].order must be a non-negative integer")
            orders[cid] = raw_order
            has_order[cid] = True
        else:
            orders[cid] = 0
            has_order[cid] = False

        raw_by_id[cid] = comp
        parents[cid] = parent

    roots_unsorted = [cid for cid, p in parents.items() if p == ""]
    if not roots_unsorted:
        raise ComponentTreeError("[[component]] must declare at least one root with parent = ''")

    for cid, p in parents.items():
        if p and p not in raw_by_id:
            raise ComponentTreeError(f"component {cid!r} references unknown parent {p!r}")

    # Cycle detection
    for cid in raw_by_id:
        seen: set[str] = set()
        cur = cid
        while cur:
            if cur in seen:
                raise ComponentTreeError(f"component parent cycle involving {cur!r}")
            seen.add(cur)
            cur = parents.get(cur, "")

    children_map: dict[str, list[str]] = {cid: [] for cid in raw_by_id}
    for cid, p in parents.items():
        if p:
            children_map[p].append(cid)

    # Check sibling order uniqueness when multiple siblings share a parent (or multiple roots).
    if require_distinct_sibling_orders:
        groups: list[tuple[str, list[str]]] = [("<root>", roots_unsorted)] + [
            (pid, chs) for pid, chs in children_map.items() if len(chs) > 1
        ]
        for group_name, siblings in groups:
            if len(siblings) <= 1:
                continue
            missing = [s for s in siblings if not has_order[s]]
            if missing:
                raise ComponentTreeError(
                    f"siblings under {group_name} require explicit 'order' for execution ordering (missing on {missing})"
                )
            seen_orders: dict[int, str] = {}
            for s in siblings:
                o = orders[s]
                if o in seen_orders:
                    raise ComponentTreeError(
                        f"duplicate sibling order {o} under {group_name}: {seen_orders[o]!r} and {s!r}"
                    )
                seen_orders[o] = s

    roots = tuple(sorted(roots_unsorted, key=lambda cid: (orders[cid], cid)))
    sorted_children = {
        cid: tuple(sorted(chs, key=lambda ch: (orders[ch], ch)))
        for cid, chs in children_map.items()
    }

    depths: dict[str, int] = {}
    pre_order: list[str] = []
    post_order: list[str] = []

    def _walk(cid: str, depth: int) -> None:
        depths[cid] = depth
        pre_order.append(cid)
        for ch in sorted_children[cid]:
            _walk(ch, depth + 1)
        post_order.append(cid)

    for root_id in roots:
        _walk(root_id, 0)

    nodes: dict[str, ComponentNode] = {}
    for cid, comp in raw_by_id.items():
        ref_seam = comp.get("reference_seam")
        nodes[cid] = ComponentNode(
            id=cid,
            parent=parents[cid],
            kind=str(comp["kind"]),
            order=orders[cid],
            seam=dict(comp["seam"]),
            reference_seam=dict(ref_seam) if isinstance(ref_seam, Mapping) else None,
            children=sorted_children[cid],
            depth=depths[cid],
        )

    tree = ComponentTree(
        nodes=nodes,
        roots=roots,
        execution_order=tuple(post_order),
        pre_order=tuple(pre_order),
    )

    if execution_order is not None:
        validate_execution_order(tree, execution_order)

    return tree


def validate_execution_order(tree: ComponentTree, execution_order: Sequence[str]) -> None:
    """Verify an observed *execution_order* is consistent with *tree* (children before parents, sibling order)."""
    pos: dict[str, int] = {}
    for idx, raw_cid in enumerate(execution_order):
        cid = str(raw_cid)
        if cid not in tree.nodes:
            raise ComponentTreeError(f"execution_order references unknown component {cid!r}")
        if cid in pos:
            raise ComponentTreeError(f"execution_order contains duplicate component {cid!r}")
        pos[cid] = idx

    # Every composite parent must appear after all its captured descendants.
    for cid, idx in pos.items():
        parent = tree.nodes[cid].parent
        while parent:
            if parent in pos and pos[parent] < idx:
                raise ComponentTreeError(
                    f"execution_order places composite parent {parent!r} before child {cid!r}"
                )
            parent = tree.nodes[parent].parent

    # Subtree/sibling ordering consistency: earlier-ordered siblings precede later-ordered siblings.
    def _check_siblings(siblings: tuple[str, ...]) -> None:
        present = [s for s in siblings if s in pos]
        for i in range(len(present) - 1):
            a, b = present[i], present[i + 1]
            if pos[a] > pos[b]:
                raise ComponentTreeError(
                    f"execution_order places {b!r} (order={tree.nodes[b].order}) before {a!r} (order={tree.nodes[a].order})"
                )

    _check_siblings(tree.roots)
    for node in tree.nodes.values():
        if len(node.children) > 1:
            _check_siblings(node.children)


@dataclass(frozen=True)
class ConsistencyFlag:
    """Consistency violation on a ``(use_id, knob_setting, axis_value)`` slice (§3.5 rule 2)."""

    flag: str
    component_id: str
    related_components: tuple[str, ...]
    use_id: str
    knob_setting: Any
    axis_value: Any
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "flag": self.flag,
            "component_id": self.component_id,
            "related_components": list(self.related_components),
            "use_id": self.use_id,
            "knob_setting": self.knob_setting,
            "axis_value": self.axis_value,
            "reason": self.reason,
        }


def _slice_key(cell: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(cell.get("use_id", "")),
        _canonical_key(cell.get("knob_setting")),
        _canonical_key(cell.get("axis_value")),
    )


def _component_verdict_summary(cells_for_comp: Sequence[Mapping[str, Any]]) -> str:
    if not cells_for_comp:
        return "missing"
    verdicts = [str(c.get("verdict", "")) for c in cells_for_comp]
    if any(v == "fail" for v in verdicts):
        return "fail"
    if all(v == "pass" for v in verdicts):
        return "pass"
    return "other"


def detect_consistency_flags(
    tree: ComponentTree,
    cells: Sequence[Mapping[str, Any]],
) -> list[ConsistencyFlag]:
    """Detect ``masked_divergence`` and ``unlocated_divergence`` per ``(use, knob_setting, axis_value)``."""
    grouped: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for cell in cells:
        grouped.setdefault(_slice_key(cell), []).append(cell)

    flags: list[ConsistencyFlag] = []
    for skey in sorted(grouped):
        slice_cells = grouped[skey]
        by_comp: dict[str, list[Mapping[str, Any]]] = {}
        for c in slice_cells:
            by_comp.setdefault(str(c.get("component_id", "")), []).append(c)

        rep = slice_cells[0]
        use_id = str(rep.get("use_id", ""))
        knob_setting = rep.get("knob_setting")
        axis_value = rep.get("axis_value")

        comp_status = {
            cid: _component_verdict_summary(by_comp.get(cid, ())) for cid in tree.execution_order
        }

        for cid in tree.execution_order:
            if not tree.is_composite(cid):
                continue
            status = comp_status[cid]
            if status == "pass":
                failing_desc = tuple(
                    d for d in tree.descendants(cid) if comp_status.get(d) == "fail"
                )
                if failing_desc:
                    flags.append(
                        ConsistencyFlag(
                            flag="masked_divergence",
                            component_id=cid,
                            related_components=failing_desc,
                            use_id=use_id,
                            knob_setting=knob_setting,
                            axis_value=axis_value,
                            reason=(
                                f"composite component {cid!r} passed while descendant(s) "
                                f"{list(failing_desc)} failed"
                            ),
                        )
                    )
            elif status == "fail":
                children = tree.children(cid)
                if children and all(comp_status.get(ch) == "pass" for ch in children):
                    flags.append(
                        ConsistencyFlag(
                            flag="unlocated_divergence",
                            component_id=cid,
                            related_components=children,
                            use_id=use_id,
                            knob_setting=knob_setting,
                            axis_value=axis_value,
                            reason=(
                                f"composite component {cid!r} failed while every declared child "
                                f"{list(children)} passed"
                            ),
                        )
                    )
    return flags


@dataclass(frozen=True)
class LocalisationControlResult:
    """Result of the mandatory localisation control for first-divergence attribution (§3.5 rule 3)."""

    passed: bool
    planted_component: str
    located_component: str | None
    reason: str
    use_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "pass" if self.passed else "fail",
            "passed": self.passed,
            "planted_component": self.planted_component,
            "located_component": self.located_component,
            "reason": self.reason,
            "use_id": self.use_id,
        }


@dataclass(frozen=True)
class FirstDivergenceResult:
    """First-divergence outcome (§3.5 rule 3)."""

    status: str  # "located" | "none" | "not_defined"
    component_id: str | None
    reason: str
    use_id: str | None = None
    knob_setting: Any = None
    axis_value: Any = None
    cell_id: str | None = None
    order_index: int | None = None
    localisation_control_passed: bool = False
    earliest_failing_component: str | None = None
    component_order_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "component_id": self.component_id,
            "reason": self.reason,
            "use_id": self.use_id,
            "knob_setting": self.knob_setting,
            "axis_value": self.axis_value,
            "cell_id": self.cell_id,
            "order_index": self.order_index,
            "localisation_control_passed": self.localisation_control_passed,
        }
        if self.earliest_failing_component is not None:
            out["earliest_failing_component"] = self.earliest_failing_component
        if self.component_order_mode is not None:
            out["component_order_mode"] = self.component_order_mode
        return out


_UNSET = object()


def _filter_slice_cells(
    cells: Sequence[Mapping[str, Any]],
    *,
    use_id: str | None = None,
    knob_setting: Any = _UNSET,
    axis_value: Any = _UNSET,
) -> list[Mapping[str, Any]]:
    matched: list[Mapping[str, Any]] = []
    knob_key = None if knob_setting is _UNSET else _canonical_key(knob_setting)
    axis_key = None if axis_value is _UNSET else _canonical_key(axis_value)
    for cell in cells:
        if use_id is not None and str(cell.get("use_id", "")) != use_id:
            continue
        if knob_key is not None and _canonical_key(cell.get("knob_setting")) != knob_key:
            continue
        if axis_key is not None and _canonical_key(cell.get("axis_value")) != axis_key:
            continue
        matched.append(cell)
    return matched


def _scan_first_fail(
    tree: ComponentTree,
    slice_cells: Sequence[Mapping[str, Any]],
) -> tuple[str | None, Mapping[str, Any] | None, int | None]:
    by_comp: dict[str, list[Mapping[str, Any]]] = {}
    for cell in slice_cells:
        cid = str(cell.get("component_id", ""))
        if cid in tree.nodes:
            by_comp.setdefault(cid, []).append(cell)
    for idx, cid in enumerate(tree.execution_order):
        for cell in by_comp.get(cid, ()):
            if cell.get("verdict") == "fail":
                return cid, cell, idx
    return None, None, None


def run_localisation_control(
    tree: ComponentTree,
    control_cells: Sequence[Mapping[str, Any]],
    *,
    planted_component: str,
    use_id: str | None = None,
    knob_setting: Any = _UNSET,
    axis_value: Any = _UNSET,
) -> LocalisationControlResult:
    """Verify the locator reports *planted_component* on a planted-perturbation control trace."""
    if planted_component not in tree.nodes:
        raise ComponentTreeError(
            f"planted_component {planted_component!r} is not in component tree"
        )
    scoped = _filter_slice_cells(
        control_cells,
        use_id=use_id,
        knob_setting=knob_setting,
        axis_value=axis_value,
    )
    if not scoped:
        return LocalisationControlResult(
            passed=False,
            planted_component=planted_component,
            located_component=None,
            reason="no_control_cells",
            use_id=use_id,
        )
    located, _cell, _idx = _scan_first_fail(tree, scoped)
    if located == planted_component:
        return LocalisationControlResult(
            passed=True,
            planted_component=planted_component,
            located_component=located,
            reason="planted_component_localized",
            use_id=use_id,
        )
    return LocalisationControlResult(
        passed=False,
        planted_component=planted_component,
        located_component=located,
        reason=f"expected {planted_component!r}, located {located!r}",
        use_id=use_id,
    )


def _is_localisation_control_passed(control: Any) -> bool:
    if control is None:
        return False
    if isinstance(control, LocalisationControlResult):
        return bool(control.passed)
    if isinstance(control, Mapping):
        if "passed" in control and not bool(control["passed"]):
            return False
        status = control.get("status", control.get("verdict"))
        if status is not None and str(status).lower() not in ("pass", "passed"):
            return False
        if not ("passed" in control or status is not None):
            return False
        planted = control.get("planted_component")
        located = control.get("located_component", control.get("reported_component"))
        return not (planted is not None and located is not None and planted != located)
    if isinstance(control, Sequence) and not isinstance(control, (str, bytes)):
        return any(
            isinstance(item, (Mapping, LocalisationControlResult))
            and (
                isinstance(item, LocalisationControlResult)
                or item.get("kind") in ("component_split", "localisation_control", None)
            )
            and _is_localisation_control_passed(item)
            for item in control
        )
    return False


def locate_first_divergence(
    tree: ComponentTree,
    cells: Sequence[Mapping[str, Any]],
    *,
    localisation_control: Any = None,
    use_id: str | None = None,
    knob_setting: Any = _UNSET,
    axis_value: Any = _UNSET,
) -> FirstDivergenceResult:
    """Locate the first component with verdict ``fail`` in execution order (§3.5 rule 3).

    Strictly gated on a passed localisation control: if *localisation_control* is absent or failed,
    returns ``status="not_defined"`` and ``component_id=None``.
    """
    if localisation_control is None:
        return FirstDivergenceResult(
            status="not_defined",
            component_id=None,
            reason="no_passed_localisation_control",
            use_id=use_id,
            localisation_control_passed=False,
        )
    if not _is_localisation_control_passed(localisation_control):
        return FirstDivergenceResult(
            status="not_defined",
            component_id=None,
            reason="localisation_control_not_passed",
            use_id=use_id,
            localisation_control_passed=False,
        )

    scoped = _filter_slice_cells(
        cells,
        use_id=use_id,
        knob_setting=knob_setting,
        axis_value=axis_value,
    )
    tree_cells = [c for c in scoped if str(c.get("component_id", "")) in tree.nodes]
    if not tree_cells:
        return FirstDivergenceResult(
            status="not_defined",
            component_id=None,
            reason="no_component_cells_for_use",
            use_id=use_id,
            localisation_control_passed=True,
        )

    # Group by exact slice if knob_setting/axis_value weren't pinned, walking in deterministic slice order.
    # A slice can only establish execution-order first divergence when it compares >= 2 distinct components.
    slices: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for c in tree_cells:
        slices.setdefault(_slice_key(c), []).append(c)

    cross_component_slices = [
        skey
        for skey in sorted(slices)
        if len({str(c.get("component_id", "")) for c in slices[skey]}) >= 2
    ]

    for skey in cross_component_slices:
        slice_cells = slices[skey]
        cid, fail_cell, order_idx = _scan_first_fail(tree, slice_cells)
        if cid is not None and fail_cell is not None:
            return FirstDivergenceResult(
                status="located",
                component_id=cid,
                reason="first_fail_in_execution_order",
                use_id=str(fail_cell.get("use_id", "")),
                knob_setting=fail_cell.get("knob_setting"),
                axis_value=fail_cell.get("axis_value"),
                cell_id=str(fail_cell.get("cell_id"))
                if fail_cell.get("cell_id") is not None
                else None,
                order_index=order_idx,
                localisation_control_passed=True,
            )

    earliest_cid, earliest_cell, earliest_idx = _scan_first_fail(tree, tree_cells)
    if not cross_component_slices or earliest_cid is not None:
        rep = earliest_cell if earliest_cell is not None else tree_cells[0]
        distinct_uses = {str(c.get("use_id", "")) for c in tree_cells}
        resolved_use_id = (
            use_id
            if use_id is not None
            else (str(rep.get("use_id", "")) if len(distinct_uses) == 1 else None)
        )
        return FirstDivergenceResult(
            status="not_defined",
            component_id=None,
            reason="no_cross_component_slice",
            use_id=resolved_use_id,
            knob_setting=rep.get("knob_setting") if len(slices) == 1 else None,
            axis_value=rep.get("axis_value") if len(slices) == 1 else None,
            order_index=earliest_idx,
            localisation_control_passed=True,
            earliest_failing_component=earliest_cid,
            component_order_mode=(
                "per_component_execution_order" if earliest_cid is not None else None
            ),
        )

    rep = tree_cells[0]
    return FirstDivergenceResult(
        status="none",
        component_id=None,
        reason="no_failing_component",
        use_id=str(rep.get("use_id", "")),
        knob_setting=rep.get("knob_setting"),
        axis_value=rep.get("axis_value"),
        localisation_control_passed=True,
    )


@dataclass(frozen=True)
class NondegeneracyResult:
    """Result of WP06 / §3.5 rule 4 nondegeneracy checks."""

    status: str  # "nondegenerate" | "degenerate"
    reasons: tuple[str, ...] = ()
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "reasons": list(self.reasons),
        }
        if self.details is not None:
            out["details"] = dict(self.details)
        return out


def _matches_expected_scalar(
    arr: np.ndarray,
    expected_value: Any,
    *,
    atol: float = 0.0,
    rtol: float = 0.0,
) -> bool:
    if arr.size == 0 or expected_value is None:
        return False
    if np.issubdtype(arr.dtype, np.floating) or np.issubdtype(arr.dtype, np.complexfloating):
        if not np.all(np.isfinite(arr)):
            return False
        exp = float(expected_value)
        if not math.isfinite(exp):
            return False
        return bool(np.all(np.abs(arr - exp) <= atol + rtol * abs(exp)))
    return bool(np.all(arr == expected_value))


def _check_single_array_nondegeneracy(
    arr: np.ndarray,
    side: str,
    *,
    expected_shape: Sequence[int] | None,
    expected_dtype: str | None,
    allow_constant: bool,
    expected_value: Any,
    atol: float,
    rtol: float,
    allow_constant_true_mask: bool = False,
) -> list[str]:
    reasons: list[str] = []
    if expected_shape is not None and tuple(arr.shape) != tuple(int(d) for d in expected_shape):
        reasons.append(
            f"{side}:shape_mismatch:{tuple(arr.shape)}!={tuple(int(d) for d in expected_shape)}"
        )
    if (
        expected_dtype is not None
        and str(arr.dtype) != str(expected_dtype)
        and arr.dtype.str != str(expected_dtype)
    ):
        reasons.append(f"{side}:dtype_mismatch:{arr.dtype}!={expected_dtype}")
    if arr.size == 0:
        reasons.append(f"{side}:empty_array")
        return reasons

    is_float = np.issubdtype(arr.dtype, np.floating) or np.issubdtype(arr.dtype, np.complexfloating)
    if is_float and not np.any(np.isfinite(arr)):
        reasons.append(f"{side}:all_nonfinite")
        return reasons

    if allow_constant:
        if expected_value is None:
            reasons.append(f"{side}:allow_constant_missing_expected_value")
            return reasons
        if not _matches_expected_scalar(arr, expected_value, atol=atol, rtol=rtol):
            reasons.append(f"{side}:constant_expected_value_mismatch")
        return reasons

    if arr.size > 1:
        if np.all(arr == 0):
            reasons.append(f"{side}:all_zero")
        elif allow_constant_true_mask and arr.dtype == np.bool_ and bool(np.all(arr)):
            # An unpadded all-True boolean mask alongside payload outputs is valid; all-False remains all_zero.
            pass
        else:
            flat = arr.reshape(-1)
            if (not is_float or np.all(np.isfinite(flat))) and bool(np.all(flat == flat[0])):
                reasons.append(f"{side}:constant_array")
    return reasons


def check_tensor_nondegeneracy(
    ours: Any,
    ref: Any,
    *,
    expected_shape: Sequence[int] | None = None,
    expected_dtype: str | None = None,
    allow_constant: bool = False,
    expected_value: Any = None,
    atol: float = 0.0,
    rtol: float = 0.0,
    allow_all_nonfinite_matching_masks: bool = False,
    allow_constant_true_mask: bool = False,
) -> NondegeneracyResult:
    """Check shape, dtype, finiteness (relative to ref), and non-constancy for a pair of tensors (§3.5 rule 4)."""
    a = np.asarray(ours)
    b = np.asarray(ref)
    reasons: list[str] = []

    if a.shape != b.shape:
        reasons.append(f"shape_mismatch:ours={a.shape},ref={b.shape}")
    if a.dtype != b.dtype:
        reasons.append(f"dtype_mismatch:ours={a.dtype.str},ref={b.dtype.str}")

    a_float = np.issubdtype(a.dtype, np.floating) or np.issubdtype(a.dtype, np.complexfloating)
    b_float = np.issubdtype(b.dtype, np.floating) or np.issubdtype(b.dtype, np.complexfloating)

    if not allow_all_nonfinite_matching_masks:
        reasons.extend(
            _check_single_array_nondegeneracy(
                a,
                "ours",
                expected_shape=expected_shape,
                expected_dtype=expected_dtype,
                allow_constant=allow_constant,
                expected_value=expected_value,
                atol=atol,
                rtol=rtol,
                allow_constant_true_mask=allow_constant_true_mask,
            )
        )
        reasons.extend(
            _check_single_array_nondegeneracy(
                b,
                "ref",
                expected_shape=expected_shape,
                expected_dtype=expected_dtype,
                allow_constant=allow_constant,
                expected_value=expected_value,
                atol=atol,
                rtol=rtol,
                allow_constant_true_mask=allow_constant_true_mask,
            )
        )
        # Expected finiteness comes from the reference side (§3.5 rule 4).
        if (
            b_float
            and np.all(np.isfinite(b))
            and a_float
            and not np.all(np.isfinite(a))
            and "ours:nonfinite_when_ref_finite" not in reasons
        ):
            reasons.append("ours:nonfinite_when_ref_finite")

    status = "degenerate" if reasons else "nondegenerate"
    return NondegeneracyResult(status=status, reasons=tuple(dict.fromkeys(reasons)))


def check_scalar_across_inputs(
    ours_outputs: Sequence[Any],
    ref_outputs: Sequence[Any],
    *,
    input_keys: Sequence[Any] | None = None,
    allow_constant: bool = False,
    expected_value: Any = None,
    atol: float = 0.0,
    rtol: float = 0.0,
) -> NondegeneracyResult:
    """Check 1-element scalar outputs across ``n > 1`` distinct inputs for non-constancy (§3.5 rule 4)."""
    if len(ours_outputs) != len(ref_outputs):
        return NondegeneracyResult(
            status="degenerate",
            reasons=(f"scalar_count_mismatch:{len(ours_outputs)}!={len(ref_outputs)}",),
        )
    if not ours_outputs:
        return NondegeneracyResult(status="degenerate", reasons=("empty_scalar_outputs",))

    ours_arrs = [np.asarray(x) for x in ours_outputs]
    ref_arrs = [np.asarray(x) for x in ref_outputs]

    reasons: list[str] = []
    for idx, (a, b) in enumerate(zip(ours_arrs, ref_arrs, strict=True)):
        if a.size != 1 or b.size != 1:
            reasons.append(f"non_scalar_element_at_{idx}:ours={a.size},ref={b.size}")
        if np.issubdtype(b.dtype, np.floating) and not np.all(np.isfinite(b)):
            reasons.append(f"ref:nonfinite_at_{idx}")
        if np.issubdtype(a.dtype, np.floating) and not np.all(np.isfinite(a)):
            reasons.append(f"ours:nonfinite_at_{idx}")

    if reasons:
        return NondegeneracyResult(status="degenerate", reasons=tuple(dict.fromkeys(reasons)))

    if allow_constant:
        if expected_value is None:
            return NondegeneracyResult(
                status="degenerate", reasons=("allow_constant_missing_expected_value",)
            )
        for idx, (a, b) in enumerate(zip(ours_arrs, ref_arrs, strict=True)):
            if not _matches_expected_scalar(a, expected_value, atol=atol, rtol=rtol):
                reasons.append(f"ours:constant_expected_value_mismatch_at_{idx}")
            if not _matches_expected_scalar(b, expected_value, atol=atol, rtol=rtol):
                reasons.append(f"ref:constant_expected_value_mismatch_at_{idx}")
        return NondegeneracyResult(
            status="degenerate" if reasons else "nondegenerate",
            reasons=tuple(dict.fromkeys(reasons)),
        )

    if input_keys is not None:
        if len(input_keys) != len(ours_arrs):
            return NondegeneracyResult(status="degenerate", reasons=("input_keys_length_mismatch",))
        n_distinct = len({_canonical_key(k) for k in input_keys})
    else:
        n_distinct = len(ours_arrs)

    if n_distinct > 1:
        ours_vals = [x.reshape(-1)[0].item() for x in ours_arrs]
        ref_vals = [x.reshape(-1)[0].item() for x in ref_arrs]
        if all(v == ours_vals[0] for v in ours_vals):
            reasons.append("ours:constant_scalar_across_inputs")
        if all(v == ref_vals[0] for v in ref_vals):
            reasons.append("ref:constant_scalar_across_inputs")

    return NondegeneracyResult(
        status="degenerate" if reasons else "nondegenerate",
        reasons=tuple(dict.fromkeys(reasons)),
    )


def check_cell_nondegeneracy(
    *,
    ours_batches: Sequence[Mapping[str, Any]],
    ref_batches: Sequence[Mapping[str, Any]],
    input_keys: Sequence[Any] | None = None,
    seam: Mapping[str, Any] | None = None,
    expected_value: Any = None,
    atol: float = 0.0,
    rtol: float = 0.0,
) -> NondegeneracyResult:
    """Run tensor and cross-input scalar nondegeneracy across all arrays in a cell's batches."""
    if len(ours_batches) != len(ref_batches) or not ours_batches:
        return NondegeneracyResult(status="degenerate", reasons=("empty_or_mismatched_batches",))

    allow_constant = bool(seam.get("allow_constant", False)) if isinstance(seam, Mapping) else False
    eff_expected = (
        expected_value
        if expected_value is not None
        else (seam.get("expected_value") if isinstance(seam, Mapping) else None)
    )

    reasons: list[str] = []
    scalar_series: dict[str, tuple[list[np.ndarray], list[np.ndarray]]] = {}

    for batch_idx, (o_map, r_map) in enumerate(zip(ours_batches, ref_batches, strict=True)):
        if sorted(o_map) != sorted(r_map):
            reasons.append(f"array_keys_mismatch_at_{batch_idx}")
            continue
        for name in sorted(o_map):
            o_arr = np.asarray(o_map[name])
            r_arr = np.asarray(r_map[name])
            is_companion_mask = (
                len(o_map) > 1
                and (name == "mask" or name.endswith("_mask"))
                and o_arr.dtype == np.bool_
                and r_arr.dtype == np.bool_
            )
            t_res = check_tensor_nondegeneracy(
                o_arr,
                r_arr,
                allow_constant=allow_constant,
                expected_value=eff_expected,
                atol=atol,
                rtol=rtol,
                allow_constant_true_mask=is_companion_mask,
            )
            if t_res.status != "nondegenerate":
                reasons.extend(f"{name}:{r}" for r in t_res.reasons)
            if o_arr.size == 1 and r_arr.size == 1:
                o_list, r_list = scalar_series.setdefault(name, ([], []))
                o_list.append(o_arr)
                r_list.append(r_arr)

    for name, (o_list, r_list) in sorted(scalar_series.items()):
        s_res = check_scalar_across_inputs(
            o_list,
            r_list,
            input_keys=input_keys,
            allow_constant=allow_constant,
            expected_value=eff_expected,
            atol=atol,
            rtol=rtol,
        )
        if s_res.status != "nondegenerate":
            reasons.extend(f"{name}:{r}" for r in s_res.reasons)

    deduped = tuple(dict.fromkeys(reasons))
    return NondegeneracyResult(
        status="degenerate" if deduped else "nondegenerate",
        reasons=deduped,
    )
