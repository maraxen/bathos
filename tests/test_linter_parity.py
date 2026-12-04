"""Tests for parity rule-card linter checks (PRTY-001..PRTY-003)."""

from __future__ import annotations

from pathlib import Path

from bathos.linter import (
    IssueSeverity,
    check_parity_full_boundary_deliverable,
    check_parity_full_support_regime,
    check_parity_preencoder_feature_diff,
    lint_project,
)


def _write_sidecar(root: Path, subdir: str, stem: str, content: str) -> Path:
    d = root / "scripts" / subdir
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{stem}.py").write_text("# script\n", encoding="utf-8")
    sc = d / f"{stem}.bth.toml"
    sc.write_text(content, encoding="utf-8")
    return sc


# ── PRTY-001: check_parity_full_support_regime ───────────────────────────────


def test_prty001_flags_designable_only_regime(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "score_nll",
        """[experiment]
hypothesis = "Full-sequence NLL parity under fixed-boundary conditioning"
stage_name = "validation"

[parity.regime]
multichain = true
scored_scope = "designable_only"
decoding_order = "explicit"

[outcomes.pass]
condition = "nll_diff < 1e-4"
decision = "proceed"

[result_schema]
nll_diff = "float"
""",
    )
    issues = check_parity_full_support_regime(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.WARNING
    assert "PRTY-001" in issues[0].detail
    assert "designable_only" in issues[0].detail


def test_prty001_flags_missing_explicit_decoding_order(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "score_nll",
        """[experiment]
hypothesis = "Full-sequence NLL parity"
stage_name = "validation"

[parity.regime]
multichain = true
scored_scope = "all"
decoding_order = "arbitrary"

[outcomes.pass]
condition = "nll_diff < 1e-4"
decision = "proceed"

[result_schema]
nll_diff = "float"
""",
    )
    issues = check_parity_full_support_regime(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.WARNING
    assert "PRTY-001" in issues[0].detail


def test_prty001_flags_full_sequence_parity_without_regime_block(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "validation",
        "parity_nll",
        """[validation]
property = "Full-sequence NLL teacher-forced parity (literature_parity)"
reference = "published weights"
tolerance = "1e-4"

[outcomes.pass]
condition = "nll_diff < 1e-4"
decision = "accept"

[result_schema]
nll_diff = "float"
""",
    )
    issues = check_parity_full_support_regime(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.WARNING
    assert "PRTY-001" in issues[0].detail


def test_prty001_flags_claim_reference_parity_regime(tmp_path: Path) -> None:
    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "c.claim.toml").write_text(
        """[claim]
headline = "Teacher-forced NLL matches published baseline"
kill_condition = "NLL diverges"

[[confounds]]
id = "C_baseline"
label = "Reference baseline parity"

[confounds.reference_parity]
reference_paper = "Author 2025"
reference_metric = "full_sequence_nll"
reference_value = 1.5
equivalence_bound = 0.05
parity_run_id = ""

[confounds.reference_parity.regime]
scored_scope = "designable_only"
decoding_order = "explicit"
""",
        encoding="utf-8",
    )
    issues = check_parity_full_support_regime(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.WARNING
    assert "PRTY-001" in issues[0].detail


def test_prty001_clean_full_support_explicit_order(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "score_nll",
        """[experiment]
hypothesis = "Teacher-forced full-sequence NLL parity over fixed and designable positions"
stage_name = "validation"
novel = true

[parity.regime]
multichain = true
scored_scope = "all"
decoding_order = "explicit"
device = "gpu"

[outcomes.pass]
condition = "nll_diff < 1e-4"
decision = "proceed"

[result_schema]
nll_diff = "float"
""",
    )
    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "c.claim.toml").write_text(
        """[claim]
headline = "Teacher-forced NLL matches published baseline"
kill_condition = "NLL diverges"

[[confounds]]
id = "C_baseline"
label = "Reference baseline parity"

[confounds.reference_parity]
reference_paper = "Author 2025"
reference_metric = "full_sequence_nll"
reference_value = 1.5
equivalence_bound = 0.05
parity_run_id = ""

[confounds.reference_parity.regime]
multichain = true
scored_scope = "all"
decoding_order = "explicit"
""",
        encoding="utf-8",
    )
    assert check_parity_full_support_regime(tmp_path) == []


# ── PRTY-002: check_parity_preencoder_feature_diff ───────────────────────────


def test_prty002_emits_info_when_preencoder_diff_missing(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "check_parity",
        """[experiment]
hypothesis = "Compare model output KL against reference"
stage_name = "validation"

[parity.regime]
scored_scope = "all"
decoding_order = "explicit"

[outcomes.pass]
condition = "kl < 0.01"
decision = "accept"

[result_schema]
kl = "float"
""",
    )
    issues = check_parity_preencoder_feature_diff(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.INFO
    assert "PRTY-002" in issues[0].detail


def test_prty002_clean_when_preencoder_diff_documented(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "check_parity",
        """[experiment]
hypothesis = "Compare model output KL against reference"
stage_name = "validation"

[parity.regime]
scored_scope = "all"
decoding_order = "explicit"

[[assumptions]]
claim = "Step 0 pre-encoder tensor diff on (E, V, E_idx) passes (< 1e-6) before activation checks"
source = "tests/test_features.py"
status = "tested"

[outcomes.pass]
condition = "kl < 0.01"
decision = "accept"

[result_schema]
kl = "float"
""",
    )
    assert check_parity_preencoder_feature_diff(tmp_path) == []


def test_prty002_ignores_non_parity_sidecar(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "run_nvt",
        """[experiment]
hypothesis = "NVT stability"

[outcomes.pass]
condition = "temp_std < 5.0"
decision = "proceed"

[result_schema]
temp_std = "float"
""",
    )
    assert check_parity_preencoder_feature_diff(tmp_path) == []


# ── PRTY-003: check_parity_full_boundary_deliverable ─────────────────────────


def test_prty003_flags_cloning_overhang_without_full_boundary_verification(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "validation",
        "check_cloning",
        """[validation]
property = "Golden Gate overhang and flanking codon cloning deliverable check"
reference = "construct design spec"
tolerance = "0 mismatches"

[outcomes.pass]
condition = "interior_ok = true"
decision = "ship"

[result_schema]
interior_ok = "bool"
""",
    )
    issues = check_parity_full_boundary_deliverable(tmp_path)
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.WARNING
    assert "PRTY-003" in issues[0].detail


def test_prty003_clean_when_full_boundary_verification_present(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "validation",
        "check_cloning",
        """[validation]
property = "Golden Gate overhang and flanking codon cloning deliverable check"
reference = "construct design spec"
tolerance = "0 mismatches"

[invariants.full_construct_boundary]
condition = "full_construct_verified = true"
reasoning = "Verify full-boundary construct over flanking codons, linkers, Golden Gate overhangs + interior"

[outcomes.pass]
condition = "full_construct_verified = true"
decision = "ship"

[result_schema]
full_construct_verified = "bool"
""",
    )
    assert check_parity_full_boundary_deliverable(tmp_path) == []


def test_prty003_ignores_non_cloning_validation_sidecar(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "validation",
        "parity_validate",
        """[validation]
property = "Literature-parity grading produces consistent verdict across phases"
reference = "parity.bth.toml configuration and 5-phase evidence assembly"
tolerance = "All ceilings computed correctly"

[outcomes.pass]
condition = "grade IN ('PARITY', 'PARTIAL')"
decision = "accept"

[result_schema]
grade = "str"
""",
    )
    assert check_parity_full_boundary_deliverable(tmp_path) == []


# ── lint_project integration ─────────────────────────────────────────────────


def test_lint_project_wires_all_three_parity_checks(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        "experiments",
        "check_assembly_parity",
        """[experiment]
hypothesis = "Full-sequence NLL parity and Golden Gate overhang cloning check"
stage_name = "validation"
novel = true

[parity.regime]
scored_scope = "designable_only"
decoding_order = "explicit"

[invariants.finite]
condition = "nll_diff >= 0"
reasoning = "sanity"

[outcomes.pass]
condition = "nll_diff < 1e-4"
decision = "go"
adversarial_check = "extra_check > 0"
source = "conventional"

[result_schema]
nll_diff = "float"
extra_check = "float"
""",
    )
    issues = lint_project(tmp_path)
    issue_names = {i.issue for i in issues}
    assert "parity_full_support_regime" in issue_names
    assert "parity_missing_preencoder_feature_diff" in issue_names
    assert "parity_unverified_full_boundary_deliverable" in issue_names
