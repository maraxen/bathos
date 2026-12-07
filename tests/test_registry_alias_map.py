"""Tests for alias map v1 loader, bijection/evidence lints, inert safeguard, and refusal waivers (WP10b)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bathos.parity.schema import WAIVER_REASON_CODES
from bathos.registry.alias_map import (
    EXCLUSION_REASONS,
    lint_alias_map,
    load_alias_map,
    load_deferred_ids,
    load_not_plumbed_allowlist,
    parse_alias_map_toml,
)
from bathos.registry.aminx_adapter import parse_aminx_reference_surfaces
from bathos.registry.models import AliasEntry, KnobEntry, ReferenceSurface

AMINO_SURFACES = Path("/home/marielle/projects/aminx/tests/knob_gate/reference_surfaces.py")
AMINO_ALIAS_MAP = Path("/home/marielle/projects/aminx/tests/knob_gate/alias_map.toml")
AMINO_ALLOWLIST = Path("/home/marielle/projects/aminx/tests/lint/options_plumbing_allowlist.toml")
AMINO_DEFERRED = Path("/home/marielle/projects/aminx/tests/knob_gate/DEFERRED_IDS.txt")


def _surface(*refs: str) -> ReferenceSurface:
    return ReferenceSurface(
        commits={"demo": "a" * 40},
        knobs=tuple(
            KnobEntry(
                repo="demo",
                ref=r,
                type="float",
                default_repr="1.0",
                source="cli.py",
                line=1,
                resolved=True,
            )
            for r in refs
        ),
    )


def test_waiver_reason_codes_include_d5_exclusion_vocabulary() -> None:
    assert {"internal", "no_op", "duplicate", "refused_by_design"} <= WAIVER_REASON_CODES
    assert {
        "io_only",
        "device",
        "checkpoint_derived",
        "visualization",
        "training_only",
        "internal",
        "no_op",
        "duplicate",
    } == EXCLUSION_REASONS


@pytest.mark.skipif(
    not (
        AMINO_SURFACES.is_file()
        and AMINO_ALIAS_MAP.is_file()
        and AMINO_ALLOWLIST.is_file()
        and AMINO_DEFERRED.is_file()
    ),
    reason="aminx fixtures absent on host",
)
def test_real_aminx_load_all_571_vs_strict_lint_d5() -> None:
    surface = parse_aminx_reference_surfaces(AMINO_SURFACES)
    entries = load_alias_map(AMINO_ALIAS_MAP)
    assert len(entries) == 571
    assert len(surface.knobs) == 555

    not_plumbed = load_not_plumbed_allowlist(AMINO_ALLOWLIST)
    deferred_ids = load_deferred_ids(AMINO_DEFERRED)
    assert "emit_dense_hJ" in not_plumbed
    assert "2069" in deferred_ids

    # NC4 / D5: strict lint_alias_map fails on the empty-note rows in aminx
    strict_res = lint_alias_map(
        entries,
        surface=surface,
        not_plumbed=not_plumbed,
        allowlist_scoped_targets=not_plumbed | {"emit_etab"},
        deferred_ids=deferred_ids,
        extension_prefix="__aminx_only__",
    )
    assert strict_res.ok is False
    empty_note_issues = [i for i in strict_res.issues if i.code == "EMPTY_NOTE"]
    assert len(empty_note_issues) == 118

    # When empty notes are explicitly relaxed, bijection, exclusions, extensions, and inert pass
    relaxed_res = lint_alias_map(
        entries,
        surface=surface,
        not_plumbed=not_plumbed,
        allowlist_scoped_targets={"emit_dense_hJ"},
        deferred_ids=deferred_ids,
        extension_prefix="__aminx_only__",
        require_notes=False,
    )
    assert relaxed_res.ok is True, relaxed_res.issues
    assert relaxed_res.missing_upstream_refs == ()
    assert relaxed_res.unexpected_upstream_refs == ()
    assert relaxed_res.shadowed_non_upstream_refs == ()


def test_nc4_empty_note_fails_strict_lint_for_all_equivalences() -> None:
    toml_text = """
[[row]]
ref = "demo__alpha"
targets = ["alpha"]
equivalence = "identical"
parity_test_ids = ["tests/test_k.py::test_knob_semantics_alpha"]
note = ""

[[row]]
ref = "demo__beta"
targets = []
equivalence = "exclusion"
reason = "internal"
parity_test_ids = []
note = "   "
"""
    entries = parse_alias_map_toml(toml_text)
    assert len(entries) == 2  # load succeeds per D5
    res = lint_alias_map(entries, surface=_surface("demo__alpha", "demo__beta"))
    assert res.ok is False
    assert {i.ref for i in res.issues if i.code == "EMPTY_NOTE"} == {"demo__alpha", "demo__beta"}


def test_nc7_bijection_and_non_upstream_disjointness() -> None:
    surf = _surface("demo__a", "demo__b")

    # Missing upstream ref + unexpected upstream ref + shadowed upstream=false ref
    entries = (
        AliasEntry(
            ref="demo__a",
            targets=("a",),
            equivalence="identical",
            parity_test_ids=("tests/t.py::test_knob_semantics_a",),
            note="mapped",
        ),
        AliasEntry(
            ref="demo__extra",
            targets=("extra",),
            equivalence="identical",
            parity_test_ids=("tests/t.py::test_knob_semantics_extra",),
            note="extra",
        ),
        AliasEntry(
            ref="demo__b",
            targets=("b",),
            equivalence="extension",
            upstream=False,
            parity_test_ids=("tests/t.py::test_knob_semantics_b",),
            note="tries to shadow upstream ref",
        ),
    )
    res = lint_alias_map(entries, surface=surf)
    assert res.ok is False
    assert res.missing_upstream_refs == ("demo__b",)
    assert res.unexpected_upstream_refs == ("demo__extra",)
    assert res.shadowed_non_upstream_refs == ("demo__b",)


def test_nc8_exclusion_reasons_and_structural_constraints() -> None:
    entries = [
        AliasEntry(ref=f"demo__{r}", equivalence="exclusion", reason=r, note="valid")
        for r in sorted(EXCLUSION_REASONS)
    ]
    entries.append(
        AliasEntry(ref="demo__def", equivalence="exclusion", reason="deferred:42", note="deferred")
    )
    good = lint_alias_map(entries, deferred_ids={"42"})
    assert good.ok is True

    bad_entries = (
        AliasEntry(ref="demo__bad_reason", equivalence="exclusion", reason="mystery", note="bad"),
        AliasEntry(ref="demo__bad_def", equivalence="exclusion", reason="deferred:99", note="bad"),
        AliasEntry(ref="demo__empty_def", equivalence="exclusion", reason="deferred:", note="bad"),
        AliasEntry(
            ref="demo__with_tgt",
            targets=("x",),
            equivalence="exclusion",
            reason="no_op",
            note="bad",
        ),
        AliasEntry(
            ref="demo__with_test",
            equivalence="exclusion",
            reason="duplicate",
            parity_test_ids=("tests/t.py::test_x",),
            note="bad",
        ),
    )
    bad = lint_alias_map(bad_entries, deferred_ids={"42"})
    assert bad.ok is False
    codes = {i.code for i in bad.issues}
    assert "INVALID_EXCLUSION_REASON" in codes
    assert "EXCLUSION_HAS_TARGETS" in codes
    assert "EXCLUSION_HAS_TESTS" in codes


def test_nc1_nc2_inert_safeguards() -> None:
    # NC1: inert without proving test -> rejected
    no_test = (
        AliasEntry(
            ref="demo__x",
            targets=("x",),
            equivalence="identical",
            kind="inert",
            parity_test_ids=(),
            note="inert without test",
        ),
    )
    res1 = lint_alias_map(no_test, not_plumbed={"x"})
    assert res1.ok is False
    assert any(i.code == "INERT_MISSING_PROVING_TEST" for i in res1.issues)

    # NC2a: inert with test_knob_semantics_* -> rejected
    sem_test = (
        AliasEntry(
            ref="demo__x",
            targets=("x",),
            equivalence="identical",
            kind="inert",
            parity_test_ids=("tests/t.py::test_knob_semantics_x",),
            note="wrong test kind",
        ),
    )
    res2a = lint_alias_map(sem_test, not_plumbed={"x"})
    assert res2a.ok is False
    assert any(i.code == "INERT_WITH_SEMANTICS_TEST" for i in res2a.issues)

    # NC2b: inert missing from not_plumbed allowlist or allowlist omitted -> rejected
    valid_inert = (
        AliasEntry(
            ref="demo__x",
            targets=("x",),
            equivalence="identical",
            kind="inert",
            parity_test_ids=("tests/t.py::test_knob_inert_x",),
            note="proven inert",
        ),
    )
    assert lint_alias_map(valid_inert, not_plumbed=None).ok is False
    assert lint_alias_map(valid_inert, not_plumbed=set()).ok is False
    assert lint_alias_map(valid_inert, not_plumbed={"x"}).ok is True


def test_nc5_nc6_refused_waiver_vs_not_covered() -> None:
    with_test = AliasEntry(
        ref="demo__refused_with_test",
        targets=("refused_opt",),
        equivalence="divergence",
        kind="refused",
        parity_test_ids=("tests/t.py::test_refused_opt_raises",),
        note="raises ValueError when set",
    )
    without_test = AliasEntry(
        ref="demo__refused_no_test",
        targets=(),
        equivalence="divergence",
        kind="refused",
        parity_test_ids=(),
        note="not implemented yet",
    )
    res = lint_alias_map((with_test, without_test))
    assert res.ok is True
    assert len(res.waivers) == 1
    assert res.waivers[0].ref == "demo__refused_with_test"
    assert res.waivers[0].cell_selector == "refused_opt"
    assert res.waivers[0].reason_code == "refused_by_design"
    assert res.waivers[0].label == "refused by design"
    assert res.not_covered == ("demo__refused_no_test",)

    # Failed proving outcome turns a declared refused row into not_covered with no waiver
    failed_res = lint_alias_map(
        (with_test,),
        proving_outcomes={"tests/t.py::test_refused_opt_raises": False},
    )
    assert failed_res.ok is False
    assert failed_res.waivers == ()
    assert failed_res.not_covered == ("demo__refused_with_test",)
