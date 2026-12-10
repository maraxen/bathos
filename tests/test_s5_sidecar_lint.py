"""Tests for Slice S5 (#3989): sidecar lint — derived negation, fail-closed NULLs, plan literals."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from bathos.linter import (
    IssueSeverity,
    check_outcome_derived_negation,
    check_outcome_fail_closed_nulls,
    check_outcome_plan_literals,
    lint_project,
)
from bathos.sidecar import evaluate_outcome, parse_sidecar
from tests._cyclopts_runner import CyclopticRunner


def _write_sidecar(root: Path, subdir: str, stem: str, content: str) -> Path:
    d = root / "scripts" / subdir
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{stem}.py").write_text("# script\n", encoding="utf-8")
    sc = d / f"{stem}.bth.toml"
    sc.write_text(textwrap.dedent(content), encoding="utf-8")
    return sc


# ---------------------------------------------------------------------------
# Rule 1 — Derived negation (_invalid outcomes, DuckDB 3VL-safe)
# ---------------------------------------------------------------------------


class TestDerivedNegation:
    def test_bare_not_valid_trap_is_refused(self, tmp_path: Path) -> None:
        """Planted control: bare NOT (<valid>) fails open to 'unknown' under DuckDB 3VL NULL."""
        sc_path = _write_sidecar(
            tmp_path,
            "experiments",
            "check_grid",
            """
            [experiment]
            hypothesis = "Check campaign grid coverage"

            [outcomes.valid]
            condition = "units_checked >= planned_units_min AND ok = true"
            decision = "accept"
            reasoning = "all units valid"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT (units_checked >= planned_units_min AND ok = true)"
            decision = "reject"
            reasoning = "failed coverage"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            ok = "bool"
            """,
        )

        # Confirm the real runtime DuckDB 3VL trap: partial payload falls through to 'unknown'
        sidecar = parse_sidecar(sc_path)
        assert evaluate_outcome(sidecar, {"refused": True}) == "unknown"

        issues = check_outcome_derived_negation(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_DERIVED_NEGATION"
        assert issues[0].severity == IssueSeverity.ERROR
        assert "NOT (NULL)" in issues[0].detail
        assert "NOT COALESCE" in issues[0].detail

    @pytest.mark.parametrize(
        "invalid_cond",
        [
            "NOT COALESCE(units_checked >= planned_units_min AND ok = true, FALSE)",
            "not coalesce((units_checked >= planned_units_min and ok = true), false)",
            "NOT (COALESCE(units_checked >= planned_units_min AND ok == true, FALSE))",
            "COALESCE(NOT (units_checked >= planned_units_min AND ok = true), TRUE)",
            "COALESCE((NOT (units_checked >= planned_units_min AND ok = true)), true)",
            "NOT COALESCE(\n  units_checked >= planned_units_min\n  AND ok = true,\n  FALSE\n)",
        ],
    )
    def test_clean_3vl_safe_negation_passes(self, tmp_path: Path, invalid_cond: str) -> None:
        sc_path = _write_sidecar(
            tmp_path,
            "experiments",
            "check_grid",
            f"""
            [experiment]
            hypothesis = "Check campaign grid coverage"

            [outcomes.valid]
            condition = "units_checked >= planned_units_min AND ok = true"
            decision = "accept"
            reasoning = "all units valid"
            is_residual = false

            [outcomes.invalid]
            condition = \"\"\"{invalid_cond}\"\"\"
            decision = "reject"
            reasoning = "failed coverage"
            is_residual = false

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            ok = "bool"
            """,
        )

        sidecar = parse_sidecar(sc_path)
        assert evaluate_outcome(sidecar, {"refused": True}) == "invalid"
        assert check_outcome_derived_negation(tmp_path) == []
        assert check_outcome_fail_closed_nulls(tmp_path) == []

    def test_nested_coalesce_and_in_list_inside_valid_matches_cleanly(self, tmp_path: Path) -> None:
        """Commas inside nested SQL expressions (e.g. IN (1, 2)) must split COALESCE args safely."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_nested_sql",
            """
            [experiment]
            hypothesis = "Nested SQL calls inside valid"

            [outcomes.valid]
            condition = "stage IN (1, 2) AND units_checked >= planned_units_min"
            decision = "accept"
            reasoning = "valid stage"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT COALESCE(stage IN (1, 2) AND units_checked >= planned_units_min, FALSE)"
            decision = "reject"
            reasoning = "invalid stage"
            is_residual = true

            [result_schema]
            stage = "int"
            units_checked = "int"
            planned_units_min = "int"
            """,
        )
        assert check_outcome_derived_negation(tmp_path) == []
        assert check_outcome_fail_closed_nulls(tmp_path) == []

    @pytest.mark.parametrize("catchall_cond", ["true", "TRUE", "1 = 1", "1 == 1"])
    def test_clean_residual_catchall_after_valid_passes(
        self, tmp_path: Path, catchall_cond: str
    ) -> None:
        sc_path = _write_sidecar(
            tmp_path,
            "experiments",
            "check_grid",
            f"""
            [experiment]
            hypothesis = "Check campaign grid coverage"

            [outcomes.valid]
            condition = "units_checked >= planned_units_min AND ok = true"
            decision = "accept"
            reasoning = "all units valid"
            is_residual = false

            [outcomes.invalid]
            condition = "{catchall_cond}"
            decision = "reject"
            reasoning = "catch-all invalid"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            ok = "bool"
            """,
        )

        sidecar = parse_sidecar(sc_path)
        assert evaluate_outcome(sidecar, {"refused": True}) == "invalid"
        assert check_outcome_derived_negation(tmp_path) == []
        assert check_outcome_fail_closed_nulls(tmp_path) == []

    def test_prefixed_valid_invalid_pair_enforced(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_cal",
            """
            [experiment]
            hypothesis = "Prefixed valid/invalid pair"

            [outcomes.calibration_valid]
            condition = "err < 0.05 AND ok = true"
            decision = "accept"
            reasoning = "calibrated"
            is_residual = false

            [outcomes.calibration_invalid]
            condition = "NOT (err < 0.05 AND ok = true)"
            decision = "reject"
            reasoning = "not calibrated"
            is_residual = false

            [result_schema]
            err = "float"
            ok = "bool"
            """,
        )
        issues = check_outcome_derived_negation(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_DERIVED_NEGATION"
        assert "calibration_invalid" in issues[0].detail

    def test_multiple_valid_invalid_pairs_checked_independently(self, tmp_path: Path) -> None:
        """Multiple valid/_invalid pairs in one sidecar are each validated independently."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_multi_pairs",
            """
            [experiment]
            hypothesis = "Two valid/invalid pairs in one sidecar"

            [outcomes.valid]
            condition = "a > 0"
            decision = "accept a"
            reasoning = "a ok"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT COALESCE(a > 0, FALSE)"
            decision = "reject a"
            reasoning = "a bad"
            is_residual = false

            [outcomes.pilot_valid]
            condition = "b > 0"
            decision = "accept b"
            reasoning = "b ok"
            is_residual = false

            [outcomes.pilot_invalid]
            condition = "NOT (b > 0)"
            decision = "reject b"
            reasoning = "b bad (bare NOT trap)"
            is_residual = true

            [result_schema]
            a = "float"
            b = "float"
            """,
        )
        issues = check_outcome_derived_negation(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_DERIVED_NEGATION"
        assert "pilot_invalid" in issues[0].detail
        assert "outcomes.invalid" not in issues[0].detail

    def test_residual_catchall_before_valid_is_refused(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_order",
            """
            [experiment]
            hypothesis = "Misordered residual catchall"

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "wrongly before valid"
            is_residual = true

            [outcomes.valid]
            condition = "ok = true"
            decision = "accept"
            reasoning = "never reached"
            is_residual = false

            [result_schema]
            ok = "bool"
            """,
        )
        issues = check_outcome_derived_negation(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_DERIVED_NEGATION"
        assert "before" in issues[0].detail

    @pytest.mark.parametrize(
        "bad_invalid_cond,is_residual",
        [
            # Wrong COALESCE fallback defaults
            ("NOT COALESCE(a > 0 AND b > 0, TRUE)", False),
            ("COALESCE(NOT (a > 0 AND b > 0), FALSE)", False),
            # Drifted expression (drops conjunct `b > 0`)
            ("NOT COALESCE(a > 0, FALSE)", False),
            # Hand-rolled De Morgan negation (even with is_residual=true)
            ("a <= 0 OR b <= 0", True),
            # Unconditional true without is_residual=true
            ("true", False),
        ],
    )
    def test_invalid_negation_variants_refused(
        self, tmp_path: Path, bad_invalid_cond: str, is_residual: bool
    ) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_bad",
            f"""
            [experiment]
            hypothesis = "Invalid negation variant"

            [outcomes.valid]
            condition = "a > 0 AND b > 0"
            decision = "accept"
            reasoning = "valid"
            is_residual = false

            [outcomes.invalid]
            condition = "{bad_invalid_cond}"
            decision = "reject"
            reasoning = "invalid"
            is_residual = {"true" if is_residual else "false"}

            [result_schema]
            a = "float"
            b = "float"
            """,
        )
        issues = check_outcome_derived_negation(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_DERIVED_NEGATION"
        assert issues[0].severity == IssueSeverity.ERROR

    def test_scaffold_placeholder_syntax_has_zero_collision(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "scaffold_stub",
            """
            [experiment]
            hypothesis = "Unfilled scaffold"

            [outcomes.valid]
            condition = "metric < ${THRESHOLD}"
            decision = "accept"
            reasoning = "ok"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT (metric < ${THRESHOLD})"
            decision = "reject"
            reasoning = "bad"
            is_residual = true

            [result_schema]
            metric = "float"
            """,
        )
        assert check_outcome_derived_negation(tmp_path) == []
        assert check_outcome_fail_closed_nulls(tmp_path) == []


# ---------------------------------------------------------------------------
# Rule 2 — Fail-closed absent fields (DuckDB all-NULL + single-column ablation)
# ---------------------------------------------------------------------------


class TestFailClosedAbsentFields:
    def test_pass_truthy_on_all_null_is_error(self, tmp_path: Path) -> None:
        """Planted control: pass condition using COALESCE(metric, 0.0) passes when metric is absent."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "fail_open_all_null",
            """
            [experiment]
            hypothesis = "Fail-open pass on all-NULL"

            [outcomes.valid]
            condition = "COALESCE(metric, 0.0) < 5.0"
            decision = "accept"
            reasoning = "passes even if metric absent"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            metric = "float"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        fail_open = [i for i in issues if i.issue == "OUTCOME_NULL_PASS_FAIL_OPEN"]
        assert len(fail_open) == 1
        assert fail_open[0].severity == IssueSeverity.ERROR
        assert "all-NULL" in fail_open[0].detail

    def test_single_column_null_ablation_catches_partial_fail_open(self, tmp_path: Path) -> None:
        """Planted control: all-NULL is falsy, but ablating optional_ok alone lets valid pass."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "fail_open_ablation",
            """
            [experiment]
            hypothesis = "Fail-open on single absent field"

            [outcomes.valid]
            condition = "units_checked >= planned_units_min AND COALESCE(optional_ok, true)"
            decision = "accept"
            reasoning = "bug: defaults optional_ok to true"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            optional_ok = "bool"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        fail_open = [i for i in issues if i.issue == "OUTCOME_NULL_PASS_FAIL_OPEN"]
        assert len(fail_open) == 1
        assert fail_open[0].severity == IssueSeverity.ERROR
        assert "optional_ok=NULL" in fail_open[0].detail
        assert "all-NULL" not in fail_open[0].detail

    def test_or_clause_true_or_null_fail_open_caught_by_ablation(self, tmp_path: Path) -> None:
        """Under DuckDB 3VL, `TRUE OR NULL` is `TRUE`; single-column ablation catches unguarded OR."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "fail_open_or",
            """
            [experiment]
            hypothesis = "Unguarded OR fails open when one operand is NULL"

            [outcomes.valid]
            condition = "rate >= 0.8 OR gain > 0.0"
            decision = "accept"
            reasoning = "passes if either holds, even when other metric is absent"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            rate = "float"
            gain = "float"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        fail_open = [i for i in issues if i.issue == "OUTCOME_NULL_PASS_FAIL_OPEN"]
        assert len(fail_open) == 1
        assert fail_open[0].severity == IssueSeverity.ERROR
        assert "rate=NULL" in fail_open[0].detail or "gain=NULL" in fail_open[0].detail

    def test_single_column_null_ablation_handles_nested_struct_schema(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "fail_open_nested",
            """
            [experiment]
            hypothesis = "Nested struct fail-open"

            [outcomes.valid]
            condition = "units_checked >= 5 AND COALESCE(metrics.ok, true)"
            decision = "accept"
            reasoning = "bug in nested field"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            [result_schema.metrics]
            ok = "bool"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        fail_open = [i for i in issues if i.issue == "OUTCOME_NULL_PASS_FAIL_OPEN"]
        assert len(fail_open) == 1
        assert "metrics.ok=NULL" in fail_open[0].detail

    def test_bare_not_invalid_falls_through_to_unknown_error(self, tmp_path: Path) -> None:
        """Planted control: bare NOT (<valid>) causes all-NULL & ablated rows to fall through."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "fallthrough_invalid",
            """
            [experiment]
            hypothesis = "Bare NOT falls through to unknown"

            [outcomes.valid]
            condition = "a > 0 AND b > 0"
            decision = "accept"
            reasoning = "valid"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT (a > 0 AND b > 0)"
            decision = "reject"
            reasoning = "broken negation"
            is_residual = true

            [result_schema]
            a = "float"
            b = "float"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        ft = [i for i in issues if i.issue == "OUTCOME_NULL_FALLTHROUGH_UNKNOWN"]
        assert len(ft) == 1
        assert ft[0].severity == IssueSeverity.ERROR
        assert "all-NULL row" in ft[0].detail
        assert "a" in ft[0].detail and "b" in ft[0].detail

    def test_partial_null_fallthrough_caught_even_if_all_null_handled(self, tmp_path: Path) -> None:
        """If _invalid checks `a IS NULL AND b IS NULL`, all-NULL matches but ablating `a` alone fails."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "partial_fallthrough",
            """
            [experiment]
            hypothesis = "Only all-NULL handled"

            [outcomes.valid]
            condition = "a > 0 AND b > 0"
            decision = "accept"
            reasoning = "valid"
            is_residual = false

            [outcomes.invalid]
            condition = "a IS NULL AND b IS NULL"
            decision = "reject"
            reasoning = "misses single-field NULL"
            is_residual = true

            [result_schema]
            a = "float"
            b = "float"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        ft = [i for i in issues if i.issue == "OUTCOME_NULL_FALLTHROUGH_UNKNOWN"]
        assert len(ft) == 1
        assert ft[0].severity == IssueSeverity.ERROR
        assert "all-NULL row" not in ft[0].detail
        assert "single-column NULL ablation" in ft[0].detail

    def test_legacy_non_invalid_residual_fallthrough_is_warning_not_error(
        self, tmp_path: Path
    ) -> None:
        """Legacy [outcomes.fail] with `x <= 0` gets advisory WARNING so existing repos stay green."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "legacy_fail",
            """
            [experiment]
            hypothesis = "Legacy fail branch"

            [outcomes.pass]
            condition = "x > 0"
            decision = "go"
            reasoning = "ok"
            is_residual = false

            [outcomes.fail]
            condition = "x <= 0"
            decision = "stop"
            reasoning = "legacy non-tautology residual"
            is_residual = true

            [result_schema]
            x = "float"
            """,
        )
        issues = check_outcome_fail_closed_nulls(tmp_path)
        assert not any(i.issue == "OUTCOME_NULL_PASS_FAIL_OPEN" for i in issues)
        ft = [i for i in issues if i.issue == "OUTCOME_NULL_FALLTHROUGH_UNKNOWN"]
        assert len(ft) == 1
        assert ft[0].severity == IssueSeverity.WARNING

    def test_witness_search_large_cartesian_with_list_and_dict_columns_no_typeerror(
        self, tmp_path: Path
    ) -> None:
        """Regression (#108): >128 witness sweep with list/dict schema columns must not raise TypeError."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "large_sweep_list_dict",
            """
            [experiment]
            hypothesis = "Many int columns plus list/dict columns trigger bounded sweep"

            [outcomes.valid]
            condition = "a > 10 AND b > 20 AND c > 30 AND d > 40 AND len(tags) > 0 AND meta != ''"
            decision = "accept"
            reasoning = "all thresholds met"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            a = "int"
            b = "int"
            c = "int"
            d = "int"
            tags = "list"
            meta = "dict"
            """,
        )
        assert check_outcome_fail_closed_nulls(tmp_path) == []
        assert [i for i in lint_project(tmp_path) if i.severity == IssueSeverity.ERROR] == []


# ---------------------------------------------------------------------------
# Rule 3 — Plan-file literal lint (planned_* columns)
# ---------------------------------------------------------------------------


class TestPlanFileLiteralLint:
    @pytest.mark.parametrize(
        "bad_cond",
        [
            "units_checked == 72",
            "units_checked = 72",
            "units_checked >= 48 AND units_checked <= 72",
            "72 == units_checked",
            "units_checked BETWEEN 48 AND 72",
            "units_checked IN (36, 72)",
            "units_checked >= planned_units_min AND units_checked <= 72",
            "NOT COALESCE(units_checked == 72 AND ok = true, FALSE)",
            "units_checked == 36 * 2",
            "36 * 2 == units_checked",
        ],
    )
    def test_planted_refined_cell_bare_literals_flagged(
        self, tmp_path: Path, bad_cond: str
    ) -> None:
        """Planted control: bare integer literals on units_checked when planned_* exists."""
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_plan_drift",
            f"""
            [experiment]
            hypothesis = "Campaign cell count check"

            [outcomes.valid]
            condition = "{bad_cond}"
            decision = "accept"
            reasoning = "hardcoded cell count drifts when plan refines"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units = "int"
            planned_units_min = "int"
            planned_units_max = "int"
            ok = "bool"
            """,
        )
        issues = check_outcome_plan_literals(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_PLAN_LITERAL"
        assert issues[0].severity == IssueSeverity.ERROR
        assert "planned_units" in issues[0].detail

    @pytest.mark.parametrize(
        "clean_cond",
        [
            "units_checked == planned_units",
            "units_checked >= planned_units_min AND units_checked <= planned_units_max",
            "units_checked > 0 AND units_checked >= planned_units_min AND units_checked <= planned_units_max",
            "units_checked >= 1 AND units_checked <= planned_units_max",
            "units_checked >= planned_units - 2 AND auroc >= 0.8",
            "units_checked == 2 * planned_units",
            "units_checked <= 2 * planned_units",
            "planned_units - 2 <= units_checked",
            "units_checked == 2 * (planned_units + 1)",
            "units_checked BETWEEN planned_units_min AND 2 * planned_units_max",
            "units_checked == planned_units AND note != 'units_checked == 72'",
        ],
    )
    def test_clean_planned_column_references_pass(self, tmp_path: Path, clean_cond: str) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "check_plan_clean",
            f"""
            [experiment]
            hypothesis = "Plan-bound cell count check"

            [outcomes.valid]
            condition = "{clean_cond}"
            decision = "accept"
            reasoning = "reads planner bounds from plan.json"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units = "int"
            planned_units_min = "int"
            planned_units_max = "int"
            auroc = "float"
            note = "str"
            """,
        )
        assert check_outcome_plan_literals(tmp_path) == []

    def test_no_planned_columns_does_not_flag_units_checked_literal(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "no_plan_cols",
            """
            [experiment]
            hypothesis = "Fixed non-planned check"

            [outcomes.valid]
            condition = "units_checked == 72"
            decision = "accept"
            reasoning = "no planned_* column declared"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            """,
        )
        assert check_outcome_plan_literals(tmp_path) == []

    def test_placeholder_syntax_skipped_by_plan_literal_lint(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "scaffold_plan",
            """
            [experiment]
            hypothesis = "Unfilled placeholder"

            [outcomes.valid]
            condition = "units_checked == ${PLANNED_UNITS}"
            decision = "accept"
            reasoning = "unfilled"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units = "int"
            """,
        )
        assert check_outcome_plan_literals(tmp_path) == []

    def test_adversarial_check_plan_literal_is_warning(self, tmp_path: Path) -> None:
        _write_sidecar(
            tmp_path,
            "experiments",
            "adv_plan_literal",
            """
            [experiment]
            hypothesis = "Adversarial check literal"

            [outcomes.valid]
            condition = "units_checked >= planned_units_min"
            adversarial_check = "units_checked == 72"
            decision = "accept"
            reasoning = "valid"
            is_residual = false

            [outcomes.invalid]
            condition = "true"
            decision = "reject"
            reasoning = "fallback"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            """,
        )
        issues = check_outcome_plan_literals(tmp_path)
        assert len(issues) == 1
        assert issues[0].issue == "OUTCOME_PLAN_LITERAL"
        assert issues[0].severity == IssueSeverity.WARNING


# ---------------------------------------------------------------------------
# End-to-end lint_project + CLI integration
# ---------------------------------------------------------------------------


class TestS5LintProjectIntegration:
    def test_clean_campaign_sidecar_passes_lint_project_and_cli(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        catalog_dir = tmp_path / ".bth" / "catalog"
        catalog_dir.mkdir(parents=True)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

        _write_sidecar(
            tmp_path,
            "experiments",
            "check_campaign",
            """
            [experiment]
            hypothesis = "Campaign calibration passes with plan-bound unit counts"
            stage_name = "exploration"

            [controls]
            positive_outcome = ["valid"]
            negative_outcome = ["invalid"]

            [outcomes.valid]
            condition = "units_checked >= planned_units_min AND units_checked <= planned_units_max AND all_ok = true"
            decision = "proceed to main contrast"
            reasoning = "all planned cells checked and valid"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT COALESCE(units_checked >= planned_units_min AND units_checked <= planned_units_max AND all_ok = true, FALSE)"
            decision = "halt and inspect missing/failed cells"
            reasoning = "fail closed on any failed or absent field"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units_min = "int"
            planned_units_max = "int"
            all_ok = "bool"
            """,
        )

        issues = lint_project(tmp_path)
        s5_codes = {
            "OUTCOME_DERIVED_NEGATION",
            "OUTCOME_NULL_PASS_FAIL_OPEN",
            "OUTCOME_NULL_FALLTHROUGH_UNKNOWN",
            "OUTCOME_PLAN_LITERAL",
        }
        assert [i for i in issues if i.issue in s5_codes] == []
        assert [i for i in issues if i.severity == IssueSeverity.ERROR] == []

        from bathos.cli_cyclopts import app

        res = CyclopticRunner().invoke(app, ["lint", "--project-root", str(tmp_path)])
        assert res.exit_code == 0, res.output

    def test_planted_s5_violations_surface_in_lint_project_and_fail_cli(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        catalog_dir = tmp_path / ".bth" / "catalog"
        catalog_dir.mkdir(parents=True)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

        _write_sidecar(
            tmp_path,
            "experiments",
            "check_campaign_bad",
            """
            [experiment]
            hypothesis = "Planted S5 triple violation"
            stage_name = "exploration"

            [outcomes.valid]
            condition = "units_checked == 72 AND COALESCE(all_ok, true)"
            decision = "proceed"
            reasoning = "bad"
            is_residual = false

            [outcomes.invalid]
            condition = "NOT (units_checked == 72 AND COALESCE(all_ok, true))"
            decision = "halt"
            reasoning = "bad negation"
            is_residual = true

            [result_schema]
            units_checked = "int"
            planned_units = "int"
            all_ok = "bool"
            """,
        )

        issues = lint_project(tmp_path)
        error_codes = {i.issue for i in issues if i.severity == IssueSeverity.ERROR}
        assert "OUTCOME_DERIVED_NEGATION" in error_codes
        assert "OUTCOME_NULL_PASS_FAIL_OPEN" in error_codes
        assert "OUTCOME_NULL_FALLTHROUGH_UNKNOWN" in error_codes
        assert "OUTCOME_PLAN_LITERAL" in error_codes

        from bathos.cli_cyclopts import app

        res = CyclopticRunner().invoke(app, ["lint", "--project-root", str(tmp_path)])
        assert res.exit_code == 1, res.output
