import textwrap
from pathlib import Path

import pytest


def _write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "run_test.bth.toml"
    p.write_text(textwrap.dedent(content))
    return p


def test_parse_experiment_sidecar(tmp_path):
    from bathos.sidecar import SidecarKind, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "NVT maintains ±5K over 50ps"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Temperature within tolerance"
        [outcomes.fail]
        condition = "temp_std >= 5"
        decision = "debug"
        reasoning = "Temperature stability issue"
        is_residual = true
        [result_schema]
        temp_std = "float"
    """,
    )
    s = parse_sidecar(path)
    assert s.kind == SidecarKind.EXPERIMENT
    assert s.hypothesis == "NVT maintains ±5K over 50ps"
    assert "pass" in s.outcomes
    assert s.outcomes["pass"].condition == "temp_std < 5"
    assert s.result_schema == {"temp_std": "float"}


def test_parse_benchmark_sidecar(tmp_path):
    from bathos.sidecar import SidecarKind, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [benchmark]
        baseline_ref = "run_abc123"
        metric = "ns_per_day"
        regression_threshold = 0.05
        target = "> 50 ns/day"
        [result_schema]
        ns_per_day = "float"
    """,
    )
    s = parse_sidecar(path)
    assert s.kind == SidecarKind.BENCHMARK
    assert s.baseline_ref == "run_abc123"
    assert s.regression_threshold == 0.05


def test_parse_sidecar_invalid_toml(tmp_path):
    from bathos.sidecar import SidecarError

    path = tmp_path / "run_test.bth.toml"
    path.write_text("not valid toml ][[[")
    with pytest.raises(SidecarError, match="Failed to parse"):
        from bathos.sidecar import parse_sidecar

        parse_sidecar(path)


def test_find_sidecar_found(tmp_path):
    from bathos.sidecar import find_sidecar

    script = tmp_path / "run_nvt.py"
    script.touch()
    sidecar = tmp_path / "run_nvt.bth.toml"
    sidecar.write_text("[experiment]\nhypothesis='h'\n[result_schema]\n")
    assert find_sidecar(script) == sidecar


def test_find_sidecar_missing(tmp_path):
    from bathos.sidecar import find_sidecar

    script = tmp_path / "run_nvt.py"
    script.touch()
    assert find_sidecar(script) is None


def test_is_in_enforced_dir_true(tmp_path):
    from bathos.sidecar import is_in_enforced_dir

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    assert is_in_enforced_dir(script) is True


def test_is_in_enforced_dir_false(tmp_path):
    from bathos.sidecar import is_in_enforced_dir

    script = tmp_path / "scripts" / "scratch" / "explore_data.py"
    script.parent.mkdir(parents=True)
    script.touch()
    assert is_in_enforced_dir(script) is False


def test_evaluate_outcome_pass(tmp_path):
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Good stability"
        [outcomes.fail]
        condition = "temp_std >= 5"
        decision = "debug"
        reasoning = "Poor stability"
        is_residual = true
        [result_schema]
        temp_std = "float"
    """,
    )
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"temp_std": 2.1})
    assert label == "pass"


def test_evaluate_outcome_no_match(tmp_path):
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all for unclassified results"
        is_residual = true
        [result_schema]
        temp_std = "float"
    """,
    )
    s = parse_sidecar(path)
    # value that matches no condition (shouldn't happen in well-formed sidecars, but be safe)
    label = evaluate_outcome(s, {})
    assert label == "unknown"


def test_evaluate_outcome_bool_result(tmp_path):
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [debug]
        symptom = "NaN forces"
        suspected_cause = "PME grid"
        verification = "compare box sizes"
        [outcomes.reproduced]
        condition = "reproduced = TRUE"
        decision = "confirmed bug"
        reasoning = "Issue reproducible with smaller box"
        [outcomes.not_reproduced]
        condition = "reproduced = FALSE"
        decision = "environment issue"
        reasoning = "Cannot reproduce with current setup"
        is_residual = true
        [verdict_schema]
        reproduced = "bool"
    """,
    )
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"reproduced": True})
    assert label == "reproduced"


def test_evaluate_outcome_none_field_does_not_crash(tmp_path):
    """A None-valued result field must not crash evaluation (regression: debt #478)."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all"
        is_residual = true
        [result_schema]
        temp_std = "float"
        seed_override = "int"
    """,
    )
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"temp_std": 2.1, "seed_override": None})
    assert label == "pass"


def test_evaluate_outcome_nested_dict_field_does_not_crash(tmp_path):
    """A nested-dict result field (e.g. an 'args' blob) must not crash evaluation (regression: debt #478)."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all"
        is_residual = true
        [result_schema]
        temp_std = "float"
    """,
    )
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"temp_std": 2.1, "args": {"accuracy": 0.9, "loss": None}})
    assert label == "pass"


def test_evaluate_outcome_string_with_apostrophe_does_not_crash(tmp_path):
    """A string result field containing an apostrophe must not break the generated SQL literal."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all"
        is_residual = true
        [result_schema]
        temp_std = "float"
        note = "str"
    """,
    )
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"temp_std": 2.1, "note": "it's fine"})
    assert label == "pass"


def _outcome_toml_for_x():
    return """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "x < 5"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fail]
        condition = "x >= 5"
        decision = "debug"
        reasoning = "Bad"
        is_residual = true
        [result_schema]
        x = "float"
    """


def test_evaluate_outcome_positive_infinity_is_false_not_error(tmp_path):
    """A bare `inf` result field must not crash SQL generation into an 'error' outcome
    (regression: debt #1941). inf < 5 is false under IEEE 754, so the outcome is 'fail'."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(tmp_path, _outcome_toml_for_x())
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"x": float("inf")})
    assert label == "fail"


def test_evaluate_outcome_negative_infinity_is_true(tmp_path):
    """-inf < 5 is true under IEEE 754, so the outcome is 'pass' (regression: debt #1941)."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(tmp_path, _outcome_toml_for_x())
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"x": float("-inf")})
    assert label == "pass"


def test_evaluate_outcome_nan_is_deterministic_not_error(tmp_path):
    """A NaN result field must evaluate deterministically rather than raising or landing on
    'error' (regression: debt #1941). NaN is projected as NULL, so no comparison matches and
    the outcome is 'unknown' -- never a pass or fail it did not earn."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(tmp_path, _outcome_toml_for_x())
    s = parse_sidecar(path)
    label = evaluate_outcome(s, {"x": float("nan")})
    assert label == "unknown"


def test_evaluate_outcome_nan_never_passes_greater_than(tmp_path):
    """Negative control: DuckDB orders 'nan'::DOUBLE above +inf, so a NaN rendered as a
    DOUBLE would satisfy `x > 0.9`. A broken measurement must not record 'pass'."""
    from bathos.sidecar import evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        '[experiment]\nhypothesis = "h"\n\n'
        '[outcomes.pass]\ncondition = "x > 0.9"\ndecision = "d"\n\n'
        '[outcomes.fail]\ncondition = "x <= 0.9"\ndecision = "d"\n\n'
        '[result_schema]\nx = "float"\n',
    )
    s = parse_sidecar(path)
    assert evaluate_outcome(s, {"x": float("nan")}) == "unknown"
    assert evaluate_outcome(s, {"x": 0.95}) == "pass"


def test_sidecar_agent_mode_parsed(tmp_path):
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        agent_mode = "autonomous"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good value"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.agent_mode == "autonomous"


def test_sidecar_agent_mode_default(tmp_path):
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.agent_mode == ""


def test_evaluate_outcome_raises_sidecar_error_on_bad_sql(tmp_path):
    """When outcome condition has invalid SQL, evaluate_outcome raises SidecarError."""
    from bathos.sidecar import SidecarError, evaluate_outcome, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "test"
        [outcomes.bad]
        condition = "INVALID SQL ][["
        decision = "bad"
        reasoning = "This condition has invalid SQL"
        is_residual = true
        [result_schema]
        x = "float"
    """,
    )
    s = parse_sidecar(path)
    # Should raise SidecarError because SQL is invalid
    with pytest.raises(SidecarError):
        evaluate_outcome(s, {"x": 1.0})


def test_parse_experiment_sidecar_with_stage_name(tmp_path):
    """Parse stage_name from [experiment] block."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        stage_name = "validation"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good value"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.stage_name == "validation"


def test_parse_experiment_sidecar_stage_name_default(tmp_path):
    """When stage_name absent, default to 'exploration'."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.stage_name == "exploration"


def test_parse_experiment_sidecar_stage_name_invalid_coerces_to_exploration(tmp_path, caplog):
    """Invalid stage_name coerces to 'exploration' with warning."""
    import logging

    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        stage_name = "invalid-stage-with-numbers-123"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )

    with caplog.at_level(logging.WARNING, logger="bathos.sidecar"):
        sidecar = parse_sidecar(path)

    # Should coerce to exploration
    assert sidecar.stage_name == "exploration"

    # Assert warning was logged
    assert any("invalid-stage-with-numbers-123" in record.message for record in caplog.records)


def test_parse_experiment_sidecar_with_novel(tmp_path):
    """Parse novel field from [experiment] block."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        novel = true
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.novel is True


def test_parse_experiment_sidecar_novel_default(tmp_path):
    """When novel absent, default to False."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.novel is False


def test_parse_experiment_sidecar_with_reproduction_block(tmp_path):
    """Parse [reproduction] block with all four fields."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [reproduction]
        reproduces_paper = "10.1234/example.doi"
        reproduces_run = "12345678-1234-5678-1234-567812345678"
        tolerance_pct = 5.0
        requires_pass_stem = "baseline_run"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.reproduction is not None
    assert sidecar.reproduction.reproduces_paper == "10.1234/example.doi"
    assert sidecar.reproduction.reproduces_run == "12345678-1234-5678-1234-567812345678"
    assert sidecar.reproduction.tolerance_pct == 5.0
    assert sidecar.reproduction.requires_pass_stem == "baseline_run"


def test_parse_experiment_sidecar_reproduction_block_partial(tmp_path):
    """[reproduction] block with only some fields set."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [reproduction]
        reproduces_paper = "Smith et al. 2023"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.reproduction is not None
    assert sidecar.reproduction.reproduces_paper == "Smith et al. 2023"
    assert sidecar.reproduction.reproduces_run == ""
    assert sidecar.reproduction.tolerance_pct is None
    assert sidecar.reproduction.requires_pass_stem == ""


def test_parse_experiment_sidecar_reproduction_block_absent(tmp_path):
    """When [reproduction] absent, reproduction is None."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.reproduction is None


def test_parse_experiment_sidecar_reproduction_block_unknown_key_warning(tmp_path, caplog):
    """Unknown keys in [reproduction] emit WARNING."""
    import logging

    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [reproduction]
        reproduces_paper = "test"
        unknown_field = "should warn"
    """,
    )
    with caplog.at_level(logging.WARNING, logger="bathos.sidecar"):
        sidecar = parse_sidecar(path)

    assert sidecar.reproduction is not None
    assert any("Unknown key in [reproduction]" in record.message for record in caplog.records)


def test_parse_experiment_sidecar_controls_block(tmp_path):
    """[controls] block with positive_outcome and negative_outcome is parsed correctly."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.ctrl_pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.ctrl_fail]
        condition = "value <= 0"
        decision = "debug"
        reasoning = "Bad"
        is_residual = true
        [result_schema]
        value = "float"
        [controls]
        positive_outcome = ["ctrl_pass"]
        negative_outcome = ["ctrl_fail"]
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.controls is not None
    assert sidecar.controls.positive_outcome == ["ctrl_pass"]
    assert sidecar.controls.negative_outcome == ["ctrl_fail"]


def test_parse_experiment_sidecar_controls_block_absent(tmp_path):
    """When [controls] absent, controls is None."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.controls is None


def test_parse_experiment_sidecar_controls_block_empty(tmp_path):
    """Empty [controls] block creates ControlsBlock with empty lists."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [controls]
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.controls is not None
    assert sidecar.controls.positive_outcome == []
    assert sidecar.controls.negative_outcome == []


def test_parse_experiment_sidecar_controls_block_unknown_key_warning(tmp_path, caplog):
    """Unknown keys in [controls] emit WARNING."""
    import logging

    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.ctrl_pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [controls]
        positive_outcome = ["ctrl_pass"]
        unknown_field = "should warn"
    """,
    )
    with caplog.at_level(logging.WARNING, logger="bathos.sidecar"):
        sidecar = parse_sidecar(path)

    assert sidecar.controls is not None
    assert any("Unknown key in [controls]" in record.message for record in caplog.records)


def test_parse_experiment_sidecar_differential_block(tmp_path):
    """[differential] block with all fields is parsed correctly (debt #1071)."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "signal > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        signal = "float"
        [differential]
        knob = "sidechain_conditioning"
        off = "0.0"
        on = "1.0"
        expect = "differs"
        metric = "signal"
        min_effect = 0.05
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.differential is not None
    assert sidecar.differential.knob == "sidechain_conditioning"
    assert sidecar.differential.off == "0.0"
    assert sidecar.differential.on == "1.0"
    assert sidecar.differential.expect == "differs"
    assert sidecar.differential.metric == "signal"
    assert sidecar.differential.min_effect == 0.05


def test_parse_experiment_sidecar_differential_block_absent(tmp_path):
    """When [differential] absent, differential is None."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.differential is None


def test_parse_experiment_sidecar_differential_block_defaults(tmp_path):
    """[differential] with only knob/off/on set defaults expect='differs', no metric/min_effect."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [differential]
        knob = "some_knob"
        off = "0"
        on = "1"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.differential is not None
    assert sidecar.differential.expect == "differs"
    assert sidecar.differential.metric == ""
    assert sidecar.differential.min_effect is None


def test_parse_experiment_sidecar_differential_block_unknown_key_warning(tmp_path, caplog):
    """Unknown keys in [differential] emit WARNING."""
    import logging

    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [differential]
        knob = "some_knob"
        off = "0"
        on = "1"
        unknown_field = "should warn"
    """,
    )
    with caplog.at_level(logging.WARNING, logger="bathos.sidecar"):
        sidecar = parse_sidecar(path)

    assert sidecar.differential is not None
    assert any("Unknown key in [differential]" in record.message for record in caplog.records)


def test_parse_experiment_sidecar_status_block(tmp_path):
    """[status] block with stale/stale_reason/superseded_by is parsed correctly."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [status]
        stale = true
        stale_reason = "wt-summary-json default points at a mismatched input"
        superseded_by = "run_abc123"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.status is not None
    assert sidecar.status.stale is True
    assert sidecar.status.stale_reason == ("wt-summary-json default points at a mismatched input")
    assert sidecar.status.superseded_by == "run_abc123"


def test_parse_experiment_sidecar_status_block_absent(tmp_path):
    """When [status] absent, status is None."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.status is None


def test_parse_experiment_sidecar_status_block_defaults(tmp_path):
    """[status] present but empty defaults stale=False and empty strings."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [status]
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.status is not None
    assert sidecar.status.stale is False
    assert sidecar.status.stale_reason == ""
    assert sidecar.status.superseded_by == ""


def test_parse_experiment_sidecar_status_block_unknown_key_warning(tmp_path, caplog):
    """Unknown keys in [status] emit WARNING."""
    import logging

    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
        [status]
        stale = true
        unknown_field = "should warn"
    """,
    )
    with caplog.at_level(logging.WARNING, logger="bathos.sidecar"):
        sidecar = parse_sidecar(path)

    assert sidecar.status is not None
    assert any("Unknown key in [status]" in record.message for record in caplog.records)


def test_parse_benchmark_sidecar_status_block(tmp_path):
    """[status] applies to non-experiment sidecar kinds too (e.g. benchmark)."""
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [benchmark]
        baseline_ref = "run_xyz"
        metric = "ns_per_day"
        [result_schema]
        ns_per_day = "float"
        [status]
        stale = true
        stale_reason = "baseline script superseded"
    """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.status is not None
    assert sidecar.status.stale is True
    assert sidecar.status.stale_reason == "baseline script superseded"


def test_parse_question_observe_calibrate_blocks(tmp_path):
    from bathos.sidecar import CalibrateBlock, ObserveBlock, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        stage_name = "exploration"
        question = "How does MI distribute across the loop?"
        [observe]
        outputs = ["mi_heatmap.png", "per_residue_mi.csv"]
        looking_for = "hubs and asymmetry"
        sanity = ["n_frames_pooled > 0"]
        planned_tests = 2
        [result_schema]
        n_frames_pooled = "int"
    """,
    )
    s = parse_sidecar(path)
    assert s.question == "How does MI distribute across the loop?"
    assert s.observe == ObserveBlock(
        outputs=["mi_heatmap.png", "per_residue_mi.csv"],
        looking_for="hubs and asymmetry",
        sanity=["n_frames_pooled > 0"],
        planned_tests=2,
    )
    assert s.calibrate is None
    assert s.stage_name_declared is True
    assert s.stage_name_raw == "exploration"

    (tmp_path / "cal").mkdir()
    cal_path = _write_toml(
        tmp_path / "cal",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "noise floor of mean MI"
        [result_schema]
        mi_noise = "float"
    """,
    )
    c = parse_sidecar(cal_path)
    assert c.calibrate == CalibrateBlock(quantity="noise floor of mean MI")
    assert c.observe is None


def test_parse_stage_name_absent_is_not_declared(tmp_path):
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "legacy"
        [outcomes.pass]
        condition = "x > 0"
        decision = "ok"
        [result_schema]
        x = "float"
    """,
    )
    s = parse_sidecar(path)
    assert s.stage_name_declared is False
    assert s.stage_name_raw is None
    assert s.stage_name == "exploration"  # back-compat coercion default is unchanged


def test_parse_non_canonical_stage_name_keeps_raw_and_coerces(tmp_path):
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        stage_name = "validaton"
        [result_schema]
        x = "float"
    """,
    )
    s = parse_sidecar(path)
    # Other modules still see the coerced value, but the literal survives for class resolution.
    assert s.stage_name == "exploration"
    assert s.stage_name_declared is True
    assert s.stage_name_raw == "validaton"



def test_stoichiometry_and_reagents_parse_success_on_experiment(tmp_path: Path) -> None:
    from bathos.sidecar import SidecarKind, parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Parse stoichiometry and reagents cleanly"
        [outcomes.pass]
        condition = "metric > 0"
        decision = "go"
        is_residual = true
        [result_schema]
        metric = "float"

        [stoichiometry]
        schema_version = 1
        barcoding_mode = "primer_pcr"
        min_group_size = 100

        [[stoichiometry.stages]]
        name = "dna_in"
        kind = "input_molecules"
        molecules = 1e8
        species = ["methylated_circular_vector"]

        [stoichiometry.subpools.main_pool]
        weight = 1.0

        [reagents.gibson_mix]
        pack_rxns = 96
        experiment_rxns = 100
        pack_cost_usd = 120.0
        max_total_cost_usd = 240.0
        """,
    )
    sidecar = parse_sidecar(path)
    assert sidecar.kind == SidecarKind.EXPERIMENT
    assert sidecar.stoichiometry is not None
    assert sidecar.stoichiometry.stages[0].name == "dna_in"
    assert sidecar.stoichiometry.subpools["main_pool"].weight == 1.0
    assert sidecar.reagents["gibson_mix"].pack_rxns == 96
    assert sidecar.reagents["gibson_mix"].experiment_rxns == 100


@pytest.mark.parametrize("kind_header", ["[benchmark]", "[validation]", "[debug]"])
@pytest.mark.parametrize(
    "block_toml",
    [
        """
        [stoichiometry]
        [[stoichiometry.stages]]
        name = "dna_in"
        kind = "input_molecules"
        molecules = 1e6
        """,
        """
        [reagents.kit_a]
        pack_rxns = 10
        experiment_rxns = 5
        """,
    ],
)
def test_stoichiometry_and_reagents_rejected_on_non_experiment_kinds(
    tmp_path: Path, kind_header: str, block_toml: str
) -> None:
    from bathos.sidecar import SidecarError, parse_sidecar

    path = _write_toml(
        tmp_path,
        f"""
        {kind_header}
        [result_schema]
        x = "float"
        {block_toml}
        """,
    )
    with pytest.raises(SidecarError, match=r"only allowed on \[experiment\]"):
        parse_sidecar(path)


@pytest.mark.parametrize(
    "bad_block",
    [
        "[stoichiometry]\n",
        "[stoichiometry]\nstages = []\n",
        "[stoichiometry]\nunknown_field = 1\n[[stoichiometry.stages]]\nname = 'inp'\nkind = 'input_molecules'\nmolecules = 100\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname = 'inp'\nkind = 'input_molecules'\nmolecules = 100\nextra_key = 1\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname = 'inp'\nkind = 'input_molecules'\nmolecules = 100\n[stoichiometry.subpools]\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname = 'inp'\nkind = 'input_molecules'\nmolecules = 100\n[stoichiometry.subpools.main]\nweight = 1.0\nbogus = 2\n",
        "[reagents]\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = 5\nbogus = 1\n",
    ],
)
def test_stoichiometry_and_reagents_reject_unknown_keys_and_empty_tables(
    tmp_path: Path, bad_block: str
) -> None:
    from bathos.sidecar import SidecarError, parse_sidecar

    path = _write_toml(
        tmp_path,
        f"""
        [experiment]
        hypothesis = "Reject bad structure"
        [result_schema]
        x = "float"
        {bad_block}
        """,
    )
    with pytest.raises(SidecarError):
        parse_sidecar(path)


@pytest.mark.parametrize(
    "bad_stoich_or_reagent",
    [
        "[stoichiometry]\nschema_version = 2\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\nschema_version = true\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\nbarcoding_mode = 'bad_mode'\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\nmax_collision_prob = 1.0\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\nmin_consensus_reads = true\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\ntarget_reads = 10.5\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='BadName'\nkind='input_molecules'\nmolecules=10\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='unknown_kind'\nmolecules=10\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=nan\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=inf\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\nmolecules=-1.0\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='input_molecules'\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='colony_cfu'\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='colony_cfu'\ncolony_cfu=10\nefficiency=0.5\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='barcode_collision'\nbarcode_diversity=10.5\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='founder_inoculum'\nsampling_fraction=0.5\ninoculum_cells=100\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='a'\nkind='phix_adjusted_net_reads'\nraw_reads=100\nphix_fraction=1.0\n",
        "[stoichiometry]\n[[stoichiometry.stages]]\nname='dup'\nkind='input_molecules'\nmolecules=10\n[[stoichiometry.stages]]\nname='dup'\nkind='input_molecules'\nmolecules=20\n",
        "[reagents.kit]\npack_rxns = 0.4\nexperiment_rxns = 1\n",
        "[reagents.kit]\npack_rxns = true\nexperiment_rxns = 1\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = 0\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = inf\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = 5\npack_cost_usd = -1.0\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = 5\nmax_waste_fraction = 1.0\n",
        "[reagents.kit]\npack_rxns = 10\nexperiment_rxns = 5\nmax_unused_rxns = -0.1\n",
    ],
)
def test_stoichiometry_and_reagents_boundary_errors(
    tmp_path: Path, bad_stoich_or_reagent: str
) -> None:
    from bathos.sidecar import SidecarError, parse_sidecar

    path = _write_toml(
        tmp_path,
        f"""
        [experiment]
        hypothesis = "Boundary validation"
        [result_schema]
        x = "float"
        {bad_stoich_or_reagent}
        """,
    )
    with pytest.raises(SidecarError):
        parse_sidecar(path)


def test_sql_reserved_keywords_quoted_in_projections_and_evaluate_outcome(tmp_path):
    """#6645: DuckDB reserved keywords (case, order, group, select) must be quoted in projections."""
    from bathos.sidecar import (
        SidecarError,
        _struct_row_projection,
        evaluate_outcome,
        parse_sidecar,
        single_row_projection,
    )

    row = {"case": "edge", "order": 2, "group": "g1", "select": 0.5, 'weird"col': 1}
    proj = single_row_projection(row)
    assert 'AS "case"' in proj
    assert 'AS "order"' in proj
    assert 'AS "group"' in proj
    assert 'AS "select"' in proj
    assert 'AS "weird""col"' in proj

    nested_row = {"case": "edge", "nested": {"order": 2}}
    sproj = _struct_row_projection(nested_row)
    assert 'AS "case"' in sproj
    assert 'AS "nested"' in sproj

    sidecar_path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "Reserved keyword column in result JSON"
        [outcomes.pass]
        condition = "temp_std < 5 AND \\"case\\" = 'edge'"
        decision = "go"
        reasoning = "ok"
        [outcomes.fail]
        condition = "TRUE"
        decision = "stop"
        reasoning = "fallback"
        is_residual = true
        [result_schema]
        temp_std = "float"
        case = "str"
        """,
    )
    sc = parse_sidecar(sidecar_path)
    assert evaluate_outcome(sc, {"case": "edge", "order": 1, "temp_std": 2.0}) == "pass"
    assert evaluate_outcome(sc, {"case": "other", "order": 1, "temp_std": 2.0}) == "fail"

    # Negative control: genuinely invalid SQL still raises SidecarError
    bad_path = tmp_path / "bad_kw.bth.toml"
    bad_path.write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "nonexistent_col > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "TRUE"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\ntemp_std = "float"\n'
    )
    with pytest.raises(SidecarError):
        evaluate_outcome(parse_sidecar(bad_path), {"case": "edge", "temp_std": 1.0})


# ── Scope premises (#3711) ────────────────────────────────────────────────────


def test_parse_premises_array_and_keyed_tables_across_all_kinds(tmp_path):
    """D1/FR-1: both [[premises]] and [premises.<id>] parse across all 4 SidecarKinds."""
    from bathos.sidecar import PremiseDecidedBy, PremiseSpec, SidecarKind, parse_sidecar

    assert PremiseDecidedBy == frozenset({"owner_ruling", "agent_default", "inherited", "unverified"})

    # 1. EXPERIMENT with [[premises]], [outcomes.<label>].premises, [invariants.<name>].premises
    exp_path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "x > 0"
        decision = "go"
        reasoning = "ok"
        premises = ["owner_cap"]
        [outcomes.fail]
        condition = "TRUE"
        decision = "stop"
        reasoning = "fallback"
        is_residual = true
        [invariants.bounded]
        condition = "x < 100"
        reasoning = "physical"
        premises = ["agent_cap"]
        [result_schema]
        x = "float"

        [[premises]]
        id = "owner_cap"
        exclusion = "Excluded x <= 0"
        scope_restriction = "Positive regime only"
        reason = "Physically meaningless below zero"
        consequence = "Claim covers x > 0 only"
        decided_by = "owner_ruling"
        quote = "Restrict analysis to x > 0."
        date = "2026-11-30"
        assumes_premises = ["agent_cap"]

        [[premises]]
        id = "agent_cap"
        scope_restriction = "Sampled first 100 steps"
        reason = "Compute budget"
        consequence = "Long-horizon drift untested"
        decided_by = "agent_default"
        sensitivity_check = "not run"
        """,
    )
    sc_exp = parse_sidecar(exp_path)
    assert sc_exp.kind == SidecarKind.EXPERIMENT
    assert len(sc_exp.premises) == 2
    assert isinstance(sc_exp.premises[0], PremiseSpec)
    assert sc_exp.premises[0].id == "owner_cap"
    assert sc_exp.premises[0].assumes_premises == ("agent_cap",)
    assert sc_exp.outcomes["pass"].premises == ("owner_cap",)
    assert sc_exp.invariants["bounded"].premises == ("agent_cap",)

    # 2. BENCHMARK, VALIDATION, DEBUG with [premises.<id>] keyed syntax
    for idx, (fname, header, schema_blk) in enumerate(
        [
            (
                "bench.bth.toml",
                '[benchmark]\nbaseline_ref = "r1"\nmetric = "ns_per_day"\nregression_threshold = 0.05\n',
                '[result_schema]\nns_per_day = "float"\n',
            ),
            (
                "val.bth.toml",
                '[validation]\nproperty = "energy"\nreference = "amber"\ntolerance = "1e-4"\n',
                '[result_schema]\nerr = "float"\n',
            ),
            (
                "dbg.bth.toml",
                '[debug]\nsymptom = "nan"\nsuspected_cause = "overflow"\nverification = "clamp"\n',
                '[verdict_schema]\nreproduced = "bool"\n',
            ),
        ]
    ):
        p = tmp_path / fname
        p.write_text(
            f"{header}"
            '[outcomes.pass]\ncondition = "1 = 1"\ndecision = "go"\nreasoning = "r"\nis_residual = true\n'
            f"{schema_blk}"
            f"[premises.p_{idx}]\n"
            'scope_restriction = "Single GPU"\n'
            'reason = "Hardware availability"\n'
            'consequence = "Multi-GPU scaling untested"\n'
            'decided_by = "unverified"\n',
            encoding="utf-8",
        )
        sc = parse_sidecar(p)
        assert len(sc.premises) == 1
        assert sc.premises[0].id == f"p_{idx}"
        assert sc.premises[0].decided_by == "unverified"


@pytest.mark.parametrize(
    "premises_toml",
    [
        # Empty [[premises]] / [premises]
        "premises = []\n",
        "[premises]\n",
        # Mixed scalar under [premises]
        '[premises]\nid = "bad"\n',
        # Non-table entry
        'premises = ["not_a_table"]\n',
        # Unknown key
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\nunknown_k = 1\n',
        # Missing id in [[premises]]
        '[[premises]]\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Mismatched id inside [premises.<id>]
        '[premises.a]\nid = "b"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Duplicate id
        '[[premises]]\nid = "dup"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n'
        '[[premises]]\nid = "dup"\nexclusion = "e2"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Invalid id format
        '[[premises]]\nid = "-bad"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Missing both exclusion and scope_restriction
        '[[premises]]\nid = "p1"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Blank exclusion
        '[[premises]]\nid = "p1"\nexclusion = "   "\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\n',
        # Missing reason / consequence
        '[[premises]]\nid = "p1"\nexclusion = "e"\nconsequence = "c"\ndecided_by = "unverified"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\ndecided_by = "unverified"\n',
        # Invalid decided_by
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "guessed"\n',
        # owner_ruling missing quote or date or invalid calendar date
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "owner_ruling"\ndate = "2026-11-30"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "owner_ruling"\nquote = "q"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "owner_ruling"\nquote = "q"\ndate = "2026-02-30"\n',
        # Anti-laundering: quote or date disallowed on agent_default, unverified, inherited
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\nquote = "fake"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "unverified"\ndate = "2026-11-30"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "inherited"\nsource = "run:r1:p1"\nquote = "laundered"\n',
        # inherited missing source or bad source syntax
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "inherited"\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "inherited"\nsource = "bad:ref"\n',
        # Blank sensitivity_check
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\nsensitivity_check = "   "\n',
        # Self-reference / duplicate in assumes_premises
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\nassumes_premises = ["p1"]\n',
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\nassumes_premises = ["p2", "p2"]\n',
    ],
)
def test_parse_premises_rejects_invalid_schema_and_provenance(tmp_path, premises_toml):
    from bathos.sidecar import SidecarError, parse_sidecar

    path = _write_toml(
        tmp_path,
        premises_toml
        + '\n[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n',
    )
    with pytest.raises(SidecarError):
        parse_sidecar(path)


def test_premises_rejected_in_project_config_and_non_sidecar_artifacts_allowed_in_dir_sidecar(
    tmp_path,
):
    from bathos.attestation import parse_attestation
    from bathos.claim import parse_claim
    from bathos.config import load_project_config
    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.stoichiometry import PROJECT_CONFIG_TABLES

    assert "campaign" in PROJECT_CONFIG_TABLES
    assert "branch_awareness" in PROJECT_CONFIG_TABLES

    proj_cfg = tmp_path / ".bth.toml"
    proj_cfg.write_text(
        '[project]\nslug = "p"\nroot = "."\n'
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="forbidden in project .bth.toml"):
        load_project_config(proj_cfg)
    with pytest.raises(SidecarError):
        parse_sidecar(proj_cfg)

    claim_toml = tmp_path / "claim.bth.toml"
    claim_toml.write_text(
        '[claim]\nheadline = "H"\nkill_condition = "K"\n'
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="forbidden in claim.bth.toml"):
        parse_claim(claim_toml)

    att_toml = tmp_path / "x.attestation.bth.toml"
    att_toml.write_text(
        '[attestation]\nkind = "oracle_match"\nverdict = "PASS"\n'
        '[[premises]]\nid = "p1"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="forbidden in attestation"):
        parse_attestation(att_toml)

    # Directory-level scripts/experiments/.bth.toml sidecar without [project] parses cleanly
    dir_sc = tmp_path / "scripts" / "experiments" / ".bth.toml"
    dir_sc.parent.mkdir(parents=True, exist_ok=True)
    dir_sc.write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
        '[[premises]]\nid = "dir_p"\nscope_restriction = "Dir scope"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    parsed_dir = parse_sidecar(dir_sc)
    assert len(parsed_dir.premises) == 1
    assert parsed_dir.premises[0].id == "dir_p"


def test_excluded_levels_composition_helper(tmp_path):
    from bathos.sidecar import parse_sidecar, unbacked_excluded_levels

    unbacked_path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        [factors.declared_levels]
        temp = ["300K", "400K"]
        [factors.excluded_levels]
        "temp.400K" = "unstable"
        [outcomes.pass]
        condition = "x > 0"
        decision = "go"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        """,
    )
    assert unbacked_excluded_levels(parse_sidecar(unbacked_path)) == [("temp.400K", "unstable")]

    backed_path = tmp_path / "backed.bth.toml"
    backed_path.write_text(
        unbacked_path.read_text()
        + '\n[[premises]]\nid = "temp.400K"\nexclusion = "Excluded temp 400K"\n'
        'reason = "unstable"\nconsequence = "restricted to 300K"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    assert unbacked_excluded_levels(parse_sidecar(backed_path)) == []
