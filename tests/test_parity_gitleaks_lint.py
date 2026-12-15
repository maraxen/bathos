"""Deterministic regression lint guarding scaffolds/templates against gitleaks generic-api-key patterns (#7207)."""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

from bathos.attestation import scaffold_attestation
from bathos.authoring.render import render_claim
from bathos.authoring.scaffolds import scaffold_claim_payload
from bathos.new_experiment import scaffold_experiment
from bathos.parity.ci_lanes import load_ci_parity_lanes_template
from bathos.parity.gate_ladder import render_gate_mode_state_template
from bathos.parity.judgement import judgement_template_text
from bathos.parity.schema import render_declaration_scaffold
from bathos.postmortem import (
    scaffold_campaign_postmortem_template,
    scaffold_postmortem_template,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Mirrors gitleaks `generic-api-key` for quoted/literal values under sensitive field names,
# plus explicit jdg_* / >=16 hex values under *auth*/*key*/*token*/*secret* keys.
_SENSITIVE_FIELD_LITERAL_RE = re.compile(
    r"""(?i)\b([a-z0-9_]*(?:auth(?!or)|key|token|secret|api_key|passwd|password|credential|creds|access)[a-z0-9_]*)\b\s*(?:=|:)\s*["']([^"'\n]{10,})["']"""
)
_HEX16_RE = re.compile(r"^[0-9a-f]{16,}\Z", re.IGNORECASE)
_PURE_LOWER_SNAKE_RE = re.compile(r"^[a-z]+(?:_[a-z]+){1,4}\Z")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = {ch: text.count(ch) for ch in set(text)}
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _scan_text_for_risky_literals(label: str, content: str) -> list[str]:
    findings: list[str] = []
    for lineno, line in enumerate(content.splitlines(), 1):
        for match in _SENSITIVE_FIELD_LITERAL_RE.finditer(line):
            field_name, value = match.group(1), match.group(2)
            is_jdg = value.startswith("jdg_")
            is_hex16 = bool(_HEX16_RE.fullmatch(value))
            # Ignore low-entropy repeated sentinels (e.g. "0" * 64) and known non-secret identifiers
            if value == "0" * len(value):
                continue
            if value in {
                "metrics.total_step_seconds",
                "git_sha",
                "bathos.code_key",
                "exit_hook_only",
            }:
                continue
            # Only exempt FLAG_* error-flag constants whose value is plain lowercase English snake_case
            if field_name.startswith("FLAG_") and _PURE_LOWER_SNAKE_RE.fullmatch(value):
                continue
            high_entropy = _shannon_entropy(value) > 3.5 and " " not in value and "<" not in value
            if is_jdg or is_hex16 or high_entropy:
                findings.append(
                    f"{label}:{lineno}: field={field_name!r} value={value!r} "
                    f"(jdg={is_jdg}, hex16={is_hex16}, ent={_shannon_entropy(value):.2f})"
                )
    return findings


def test_parity_scaffolds_and_templates_clean_of_gitleaks_patterns() -> None:
    """Static parity modules, templates, and new_experiment must not emit risky secret-like fields."""
    targets = (
        sorted((REPO_ROOT / "src" / "bathos" / "parity").rglob("*.py"))
        + sorted((REPO_ROOT / "src" / "bathos" / "templates").rglob("*"))
        + [REPO_ROOT / "src" / "bathos" / "new_experiment.py"]
    )
    findings: list[str] = []
    for path in targets:
        if path.is_file():
            rel = str(path.relative_to(REPO_ROOT))
            findings.extend(_scan_text_for_risky_literals(rel, path.read_text(encoding="utf-8")))
    assert findings == [], "Risky secret-like literals found:\n" + "\n".join(findings)


def test_rendered_scaffolds_clean_of_gitleaks_patterns(tmp_path: Path) -> None:
    """Rendered parity, experiment (explore/confirm/jax), claim, attestation, and postmortem scaffolds stay clean."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "scripts" / "experiments").mkdir(parents=True)

    scaffold_experiment("demo_explore", project_root=repo, mode="explore")
    scaffold_experiment("demo_confirm", project_root=repo, mode="confirm")
    scaffold_experiment("demo_jax", project_root=repo, mode="explore", workload="jax")

    claim_payload = scaffold_claim_payload()
    att_oracle = scaffold_attestation("oracle_match", repo)
    att_repro = scaffold_attestation("repro_floor", repo)
    pm_run = scaffold_postmortem_template(
        "python scripts/experiments/demo_explore.py", "run-0001", repo
    )
    pm_camp = scaffold_campaign_postmortem_template("camp-0001", repo)

    rendered: dict[str, str] = {
        "render_declaration_scaffold": render_declaration_scaffold("rec-example"),
        "judgement_template_text": judgement_template_text(),
        "render_gate_mode_state_template": render_gate_mode_state_template(
            "feat",
            description="desc",
            enforcer_symbol="mod:fn",
            threshold_basis="basis",
        ),
        "load_ci_parity_lanes_template": load_ci_parity_lanes_template(),
        "claim_scaffold": render_claim(
            claim_payload,
            header="Claim for campaign: Example Campaign\nGenerated via bth claim scaffold",
            guidance=True,
        ),
        "attestation_oracle_match": att_oracle.read_text(encoding="utf-8"),
        "attestation_repro_floor": att_repro.read_text(encoding="utf-8"),
        "postmortem_run": pm_run.read_text(encoding="utf-8"),
        "postmortem_campaign": pm_camp.read_text(encoding="utf-8"),
    }
    for exp_file in sorted((repo / "scripts" / "experiments").glob("*")):
        rendered[exp_file.name] = exp_file.read_text(encoding="utf-8")

    findings: list[str] = []
    for label, text in rendered.items():
        findings.extend(_scan_text_for_risky_literals(label, text))
    assert findings == [], "Rendered scaffold triggered gitleaks lint:\n" + "\n".join(findings)


def test_gitleaks_lint_catches_synthetic_secrets() -> None:
    """Positive-control: synthetic API keys/tokens/jdg_* under sensitive field names trigger the linter."""
    samples = [
        f'token = "{"ghp_"}{"a1b2c3d4e5f6g7h8i9j0"}"',
        f'api_key = "{"sk_"}{"live_99aabbccddeeff001122"}"',
        f'auth_token = "{"jdg_"}{"1234567890abcdef"}"',
        f'secret_key = "{"0123456789abcdef" * 2}"',
    ]
    for sample in samples:
        hits = _scan_text_for_risky_literals("synthetic", sample)
        assert len(hits) == 1, f"Expected synthetic secret to trigger lint: {sample!r}"
