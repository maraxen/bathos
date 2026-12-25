"""G05 (owner ruling 2026-12-01): confirmatory class AND a confirmatory stored stage.

A run is evidence only if ``epistemic_class == "confirmatory"`` and its stored ``stage_name`` is one of
validation, ablation, production. The ``confirmation`` case goes through the real sidecar parse, so the
test pins the coercion (class confirmatory, stored stage exploration), not a hand-built Run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from bathos.parity.grader_core import (
    FLAG_NON_CONFIRMATORY,
    FLAG_STAGE_NOT_CONFIRMATORY,
    classify_run,
)
from bathos.schema import Run
from bathos.sidecar import parse_sidecar, resolve_epistemic_class

_SHA = "a" * 64
_ENTRIES = {_SHA: SimpleNamespace(appended_at="2026-01-01T00:00:00+00:00", payload="{}")}


def _run(epistemic_class: str | None, stage_name: str | None) -> Run:
    return Run(
        project_slug="demo",
        command="c",
        argv=[],
        git_hash="0" * 40,
        git_branch="main",
        git_dirty=False,
        id="r",
        timestamp=datetime(2026, 6, 1, tzinfo=UTC),
        declaration_blob_sha256=_SHA,
        epistemic_class=epistemic_class,
        stage_name=stage_name,
    )


def _flags(run: Run) -> tuple[str, ...]:
    return classify_run(run, _ENTRIES).flags  # type: ignore[arg-type]


@pytest.mark.parametrize("stage", ["validation", "ablation", "production"])
def test_confirmatory_class_with_a_confirmatory_stage_is_evidence(stage: str) -> None:
    assert _flags(_run("confirmatory", stage)) == ()


def test_legacy_class_is_not_evidence() -> None:
    assert _flags(_run("legacy", "validation")) == (FLAG_NON_CONFIRMATORY,)


def test_confirmatory_class_with_stored_stage_exploration_is_not_evidence() -> None:
    assert _flags(_run("confirmatory", "exploration")) == (FLAG_STAGE_NOT_CONFIRMATORY,)


def test_null_stage_is_not_evidence() -> None:
    assert _flags(_run("confirmatory", None)) == (FLAG_STAGE_NOT_CONFIRMATORY,)


def _parsed_run(tmp_path: Path, stage_line: str) -> Run:
    """A Run built the way the runner builds it: class from resolve_epistemic_class, stage from the parse."""
    path = tmp_path / "s.bth.toml"
    path.write_text(
        "[experiment]\n"
        f"{stage_line}\n"
        'hypothesis = "g05 fixture"\n\n'
        "[outcomes.ok]\n"
        'condition = "score > 0"\n'
        'decision = "keep"\n',
        encoding="utf-8",
    )
    sidecar = parse_sidecar(path)
    cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=False)
    return _run(cls, sidecar.stage_name)


def test_unrecognised_stage_confirmation_resolves_confirmatory_class_but_is_stored_exploration(
    tmp_path: Path,
) -> None:
    run = _parsed_run(tmp_path, 'stage_name = "confirmation"')
    assert run.epistemic_class == "confirmatory"  # the class fails closed to confirmatory
    assert run.stage_name == "exploration"  # the stored stage is coerced
    assert _flags(run) == (FLAG_STAGE_NOT_CONFIRMATORY,)


def test_alias_confirmatory_is_stored_as_validation_and_is_evidence(tmp_path: Path) -> None:
    run = _parsed_run(tmp_path, 'stage_name = "confirmatory"')
    assert run.epistemic_class == "confirmatory"
    assert run.stage_name == "validation"
    assert _flags(run) == ()


def test_declared_validation_through_the_sidecar_is_evidence(tmp_path: Path) -> None:
    run = _parsed_run(tmp_path, 'stage_name = "validation"')
    assert _flags(run) == ()
