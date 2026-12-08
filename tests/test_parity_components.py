"""Tests for WP06: component tree validation, consistency flags, first divergence, and nondegeneracy."""

from __future__ import annotations

import numpy as np
import pytest

from bathos.parity.components import (
    ComponentTreeError,
    check_cell_nondegeneracy,
    check_scalar_across_inputs,
    check_tensor_nondegeneracy,
    detect_consistency_flags,
    locate_first_divergence,
    run_localisation_control,
    validate_component_tree,
)


def _chain_components() -> list[dict[str, object]]:
    return [
        {
            "id": "model",
            "parent": "",
            "kind": "model",
            "order": 0,
            "seam": {"adapter": "torch_module", "locator": ""},
        },
        {
            "id": "comp_1",
            "parent": "model",
            "kind": "stage",
            "order": 0,
            "seam": {"adapter": "torch_module", "locator": "comp_1"},
        },
        {
            "id": "comp_2",
            "parent": "model",
            "kind": "stage",
            "order": 1,
            "seam": {"adapter": "torch_module", "locator": "comp_2"},
        },
        {
            "id": "comp_3",
            "parent": "model",
            "kind": "stage",
            "order": 2,
            "seam": {"adapter": "torch_module", "locator": "comp_3"},
        },
        {
            "id": "comp_4",
            "parent": "model",
            "kind": "stage",
            "order": 3,
            "seam": {"adapter": "torch_module", "locator": "comp_4"},
        },
    ]


def _cell(
    component_id: str,
    verdict: str,
    *,
    use_id: str = "forward",
    knob_setting: object = "default",
    axis_value: object = 1,
) -> dict[str, object]:
    return {
        "cell_id": f"{component_id}:{use_id}:{knob_setting}:{axis_value}",
        "component_id": component_id,
        "use_id": use_id,
        "knob_setting": knob_setting,
        "axis_value": axis_value,
        "verdict": verdict,
    }


class TestComponentTreeValidation:
    def test_valid_nested_tree_post_order_and_node_roles(self) -> None:
        comps = [
            {"id": "model", "parent": "", "kind": "model", "order": 0, "seam": {"adapter": "x", "locator": ""}},
            {"id": "encoder", "parent": "model", "kind": "module", "order": 0, "seam": {"adapter": "x", "locator": "enc"}},
            {"id": "proj", "parent": "encoder", "kind": "layer", "order": 0, "seam": {"adapter": "x", "locator": "enc.proj"}},
            {"id": "attn", "parent": "encoder", "kind": "layer", "order": 1, "seam": {"adapter": "x", "locator": "enc.attn"}},
            {"id": "decoder", "parent": "model", "kind": "module", "order": 1, "seam": {"adapter": "x", "locator": "dec"}},
        ]
        tree = validate_component_tree(comps)
        assert tree.execution_order == ("proj", "attn", "encoder", "decoder", "model")
        assert tree.leaf_ids == frozenset({"proj", "attn", "decoder"})
        assert tree.composite_ids == frozenset({"model", "encoder"})

    def test_observed_execution_order_consistent_accepted_and_inconsistent_rejected(self) -> None:
        comps = _chain_components()
        validate_component_tree(
            comps,
            execution_order=["comp_1", "comp_2", "comp_3", "comp_4", "model"],
        )
        # Parent executed before child -> invalid
        with pytest.raises(ComponentTreeError, match="before child"):
            validate_component_tree(
                comps,
                execution_order=["model", "comp_1", "comp_2", "comp_3", "comp_4"],
            )
        # Sibling order inverted -> invalid
        with pytest.raises(ComponentTreeError, match="order"):
            validate_component_tree(
                comps,
                execution_order=["comp_2", "comp_1", "comp_3", "comp_4", "model"],
            )
        # Unknown component -> invalid
        with pytest.raises(ComponentTreeError, match="unknown"):
            validate_component_tree(
                comps,
                execution_order=["comp_1", "ghost", "comp_2", "comp_3", "comp_4", "model"],
            )

    def test_cycle_missing_root_and_duplicate_sibling_order_rejected(self) -> None:
        with pytest.raises(ComponentTreeError, match="root"):
            validate_component_tree(
                [
                    {"id": "a", "parent": "b", "kind": "module", "order": 0, "seam": {"adapter": "x", "locator": "a"}},
                    {"id": "b", "parent": "a", "kind": "module", "order": 0, "seam": {"adapter": "x", "locator": "b"}},
                ]
            )
        with pytest.raises(ComponentTreeError, match="cycle"):
            validate_component_tree(
                [
                    {"id": "root", "parent": "", "kind": "model", "order": 0, "seam": {"adapter": "x", "locator": ""}},
                    {"id": "a", "parent": "b", "kind": "module", "order": 0, "seam": {"adapter": "x", "locator": "a"}},
                    {"id": "b", "parent": "a", "kind": "module", "order": 0, "seam": {"adapter": "x", "locator": "b"}},
                ]
            )
        with pytest.raises(ComponentTreeError, match="duplicate.*order"):
            validate_component_tree(
                [
                    {"id": "model", "parent": "", "kind": "model", "order": 0, "seam": {"adapter": "x", "locator": ""}},
                    {"id": "c1", "parent": "model", "kind": "stage", "order": 0, "seam": {"adapter": "x", "locator": "c1"}},
                    {"id": "c2", "parent": "model", "kind": "stage", "order": 0, "seam": {"adapter": "x", "locator": "c2"}},
                ]
            )


class TestConsistencyFlags:
    def test_masked_divergence_detected_when_parent_passes_and_descendant_fails(self) -> None:
        tree = validate_component_tree(_chain_components())
        cells = [
            _cell("comp_1", "pass"),
            _cell("comp_2", "fail"),
            _cell("comp_3", "pass"),
            _cell("comp_4", "pass"),
            _cell("model", "pass"),
        ]
        flags = detect_consistency_flags(tree, cells)
        assert len(flags) == 1
        assert flags[0].flag == "masked_divergence"
        assert flags[0].component_id == "model"
        assert flags[0].related_components == ("comp_2",)

    def test_unlocated_divergence_detected_when_composite_fails_and_all_children_pass(self) -> None:
        tree = validate_component_tree(_chain_components())
        cells = [
            _cell("comp_1", "pass"),
            _cell("comp_2", "pass"),
            _cell("comp_3", "pass"),
            _cell("comp_4", "pass"),
            _cell("model", "fail"),
        ]
        flags = detect_consistency_flags(tree, cells)
        assert len(flags) == 1
        assert flags[0].flag == "unlocated_divergence"
        assert flags[0].component_id == "model"
        assert set(flags[0].related_components) == {"comp_1", "comp_2", "comp_3", "comp_4"}

    def test_propagated_failure_emits_no_consistency_flags(self) -> None:
        tree = validate_component_tree(_chain_components())
        cells = [
            _cell("comp_1", "pass"),
            _cell("comp_2", "fail"),
            _cell("comp_3", "fail"),
            _cell("comp_4", "fail"),
            _cell("model", "fail"),
        ]
        assert detect_consistency_flags(tree, cells) == []


class TestFirstDivergenceLocator:
    def test_synthetic_4_component_chain_with_planted_perturbation_and_control(self) -> None:
        tree = validate_component_tree(_chain_components())
        control_cells = [
            _cell("comp_1", "pass"),
            _cell("comp_2", "fail"),
            _cell("comp_3", "fail"),
            _cell("comp_4", "fail"),
            _cell("model", "fail"),
        ]
        ctrl = run_localisation_control(tree, control_cells, planted_component="comp_2", use_id="forward")
        assert ctrl.passed is True
        assert ctrl.located_component == "comp_2"

        result = locate_first_divergence(tree, control_cells, localisation_control=ctrl, use_id="forward")
        assert result.status == "located"
        assert result.component_id == "comp_2"
        assert result.localisation_control_passed is True

    def test_nc_locator_without_passed_localisation_control_refuses_not_defined(self) -> None:
        tree = validate_component_tree(_chain_components())
        cells = [
            _cell("comp_1", "pass"),
            _cell("comp_2", "fail"),
            _cell("comp_3", "fail"),
            _cell("comp_4", "fail"),
            _cell("model", "fail"),
        ]
        # No control supplied
        res_missing = locate_first_divergence(tree, cells, localisation_control=None, use_id="forward")
        assert res_missing.status == "not_defined"
        assert res_missing.component_id is None
        assert res_missing.localisation_control_passed is False

        # Failed control supplied (planted at comp_3, but comp_2 failed first -> mismatch)
        bad_ctrl = run_localisation_control(tree, cells, planted_component="comp_3", use_id="forward")
        assert bad_ctrl.passed is False
        res_failed = locate_first_divergence(tree, cells, localisation_control=bad_ctrl, use_id="forward")
        assert res_failed.status == "not_defined"
        assert res_failed.component_id is None
        assert res_failed.localisation_control_passed is False

    def test_no_cells_for_use_returns_not_defined_and_all_pass_returns_none(self) -> None:
        tree = validate_component_tree(_chain_components())
        ctrl = {"status": "pass", "planted_component": "comp_2", "located_component": "comp_2"}
        no_use = locate_first_divergence(tree, [_cell("comp_1", "pass", use_id="other")], localisation_control=ctrl, use_id="forward")
        assert no_use.status == "not_defined"
        assert no_use.component_id is None

        all_pass = locate_first_divergence(
            tree,
            [_cell(c, "pass") for c in ("comp_1", "comp_2", "comp_3", "comp_4", "model")],
            localisation_control=ctrl,
            use_id="forward",
        )
        assert all_pass.status == "none"
        assert all_pass.component_id is None


class TestNondegeneracy:
    def test_nc_zeros_on_both_sides_is_degenerate(self) -> None:
        zeros = np.zeros((2, 4), dtype=np.float32)
        res = check_tensor_nondegeneracy(zeros, zeros.copy())
        assert res.status == "degenerate"
        assert any("all_zero" in r for r in res.reasons)

    def test_nc_constant_nonzero_numel_gt_1_is_degenerate(self) -> None:
        const = np.full((3, 3), 1e8, dtype=np.float32)
        varying = np.arange(9, dtype=np.float32).reshape(3, 3)
        res_both = check_tensor_nondegeneracy(const, const.copy())
        assert res_both.status == "degenerate"
        assert any("constant" in r for r in res_both.reasons)

        res_one = check_tensor_nondegeneracy(const, varying)
        assert res_one.status == "degenerate"

    def test_nc_one_element_scalar_constant_across_distinct_inputs_is_degenerate(self) -> None:
        ours_outs = [np.array([1.25], dtype=np.float32) for _ in range(3)]
        ref_outs = [np.array([1.25], dtype=np.float32) for _ in range(3)]
        res = check_scalar_across_inputs(
            ours_outs,
            ref_outs,
            input_keys=["in-0", "in-1", "in-2"],
        )
        assert res.status == "degenerate"
        assert any("constant_scalar" in r for r in res.reasons)

    def test_varying_scalar_across_distinct_inputs_is_nondegenerate(self) -> None:
        ours_outs = [np.array([float(i)], dtype=np.float32) for i in range(3)]
        ref_outs = [np.array([float(i)], dtype=np.float32) for i in range(3)]
        res = check_scalar_across_inputs(
            ours_outs,
            ref_outs,
            input_keys=["in-0", "in-1", "in-2"],
        )
        assert res.status == "nondegenerate"

    def test_allow_constant_with_matching_expected_value_is_nondegenerate(self) -> None:
        scalar = np.array([42.0], dtype=np.float32)
        res_single = check_tensor_nondegeneracy(
            scalar,
            scalar.copy(),
            allow_constant=True,
            expected_value=42.0,
        )
        assert res_single.status == "nondegenerate"

        res_multi = check_scalar_across_inputs(
            [scalar, scalar],
            [scalar, scalar],
            input_keys=["in-0", "in-1"],
            allow_constant=True,
            expected_value=42.0,
        )
        assert res_multi.status == "nondegenerate"

        # allow_constant without expected_value or with mismatching expected_value stays degenerate
        res_no_expected = check_scalar_across_inputs(
            [scalar, scalar],
            [scalar, scalar],
            input_keys=["in-0", "in-1"],
            allow_constant=True,
            expected_value=None,
        )
        assert res_no_expected.status == "degenerate"

        res_wrong_expected = check_tensor_nondegeneracy(
            scalar,
            scalar.copy(),
            allow_constant=True,
            expected_value=99.0,
        )
        assert res_wrong_expected.status == "degenerate"

    def test_check_cell_nondegeneracy_combines_tensor_and_multi_input_scalar_checks(self) -> None:
        res_deg = check_cell_nondegeneracy(
            ours_batches=[{"loss": np.array([0.5], dtype=np.float32)}, {"loss": np.array([0.5], dtype=np.float32)}],
            ref_batches=[{"loss": np.array([0.5], dtype=np.float32)}, {"loss": np.array([0.5], dtype=np.float32)}],
            input_keys=["a", "b"],
        )
        assert res_deg.status == "degenerate"
        res_ok = check_cell_nondegeneracy(
            ours_batches=[{"loss": np.array([0.5], dtype=np.float32)}, {"loss": np.array([1.5], dtype=np.float32)}],
            ref_batches=[{"loss": np.array([0.5], dtype=np.float32)}, {"loss": np.array([1.5], dtype=np.float32)}],
            input_keys=["a", "b"],
        )
        assert res_ok.status == "nondegenerate"
