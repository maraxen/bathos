"""Smoke and contract tests for the bathos-deterministic-signal-loop skill (#4048)."""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_SKILL_DIR = REPO_ROOT / "agent_assets" / "skills" / "bathos-deterministic-signal-loop"
PLUGIN_SKILL_DIR = REPO_ROOT / "plugin" / "skills" / "bathos-deterministic-signal-loop"
MANIFEST_PATH = REPO_ROOT / ".praxia" / "manifest.toml"
SNAPSHOT_PATH = REPO_ROOT / "src" / "bathos" / "agent_plugin.json"

EXPECTED_REFERENCES = (
    "oracle-probing-and-wlc.md",
    "worked-ledger-picofold.md",
)
REQUIRED_HEADINGS = (
    "## Pre-Loop Setup: Campaign & Claim Framing",
    "## Core Loop (Phases 0–5)",
    "### Phase 0 — Decoupled Caching & Multi-Regime Staging",
    "### Phase 1 — Zero-Parameter Discipline & Clustered Bootstrap Ablation",
    "### Phase 2 — Cross-Dataset Standardized Residual Autopsy",
    "### Phase 3 — Bug-vs-Physics Triage (\"Never Patch Around a Bug\")",
    "### Phase 4 — 3-Second Cached Pre-Check",
    "### Phase 5 — Individual + Cumulative Verdicts, Negative-Result Memory & Postmortems",
    "## Composable 3-Layer Deployment & Trust-Ledger Graduation",
    "## Stopping Criterion & Campaign Conclusion",
    "## Detailed References & Related Skills",
)
REQUIRED_BATHOS_TERMS = (
    "bth campaign create",
    "bth campaign conclude",
    "bth claim scaffold",
    "bth run",
    "bth compact",
    "bth query resolve-pin",
    "bth find",
    "bth sql",
    "bth blast-radius assess",
    "bth postmortem scaffold",
    "bth postmortem validate",
    "bth stepback status",
    "bth gate stamp",
    "bth attestation scaffold",
    "[outcomes.",
    "$BTH_RESULTS_PATH",
    "bathos-literature-parity",
    "bathos-rigor-gates",
    "bathos-trust-ledger",
    "bathos-blast-radius",
    "bathos-campaigns",
    "using-bathos",
    "Target-Distribution",
    "Free-Observable",
    "skew_gap",
    "Prior-Anchored MAP",
    "Fail-Closed",
    "D-optimal",
    "Audit Firewall",
)


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """Parse leading YAML frontmatter and return ``(metadata, body)``."""
    assert text.startswith("---\n") or text.startswith("---\r\n"), (
        "SKILL.md must start with YAML frontmatter delimiter '---'"
    )
    assert "description: >" not in text and 'description: ">"' not in text, (
        "SKILL.md frontmatter must not use folded YAML 'description: >'"
    )
    parts = text.split("---", 2)
    assert len(parts) == 3, "SKILL.md frontmatter must be closed with '---'"
    loaded = yaml.safe_load(parts[1])
    assert isinstance(loaded, dict), "SKILL.md frontmatter must parse to a mapping"
    return loaded, parts[2]


def _validate_skill_tree(skill_dir: Path) -> tuple[dict, str]:
    """Validate SKILL.md frontmatter, sections, terms, and references/ directory."""
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file(), f"Missing SKILL.md at {skill_md}"
    raw = skill_md.read_text(encoding="utf-8")
    assert raw.strip(), f"SKILL.md is empty at {skill_md}"

    fm, body = _split_frontmatter(raw)
    assert fm.get("name") == "bathos-deterministic-signal-loop"
    for key in ("description", "when_to_use"):
        val = fm.get(key)
        assert isinstance(val, str) and val.strip(), f"Missing non-empty frontmatter {key!r}"

    for heading in REQUIRED_HEADINGS:
        assert heading in body, f"SKILL.md missing required section: {heading}"

    for term in REQUIRED_BATHOS_TERMS:
        assert term in body, f"SKILL.md missing required Bathos primitive/term: {term!r}"

    refs_dir = skill_dir / "references"
    assert refs_dir.is_dir(), f"Missing references/ directory at {refs_dir}"
    actual_refs = tuple(sorted(p.name for p in refs_dir.iterdir() if p.is_file()))
    assert actual_refs == EXPECTED_REFERENCES, (
        f"Unexpected references in {refs_dir}: {actual_refs!r} != {EXPECTED_REFERENCES!r}"
    )
    for ref_name in EXPECTED_REFERENCES:
        content = (refs_dir / ref_name).read_text(encoding="utf-8")
        assert content.strip(), f"Reference file {ref_name} is empty"
        assert f"./references/{ref_name}" in body, f"SKILL.md must link ./references/{ref_name}"

    return fm, body


def _validate_cli_references(skill_text: str) -> None:
    """Verify every inline `bth <cmd> [<subcmd>]` invocation in SKILL.md resolves."""
    from bathos.cli_cyclopts import app

    for match in re.finditer(r"`bth ([a-z][a-z0-9-]*(?:\s+[a-z][a-z0-9-]*)?)", skill_text):
        tokens = match.group(1).split()
        assert tokens[0] in app, f"SKILL.md references unknown CLI command 'bth {tokens[0]}'"
        if len(tokens) == 2 and not tokens[1].startswith("-"):
            sub_app = app[tokens[0]]
            if hasattr(sub_app, "_commands") and sub_app._commands:
                assert tokens[1] in sub_app, (
                    f"SKILL.md references unknown CLI subcommand 'bth {' '.join(tokens)}'"
                )


def test_deterministic_signal_loop_skill_structure_and_refs() -> None:
    for skill_dir in (AGENT_SKILL_DIR, PLUGIN_SKILL_DIR):
        _validate_skill_tree(skill_dir)


def test_deterministic_signal_loop_skill_cli_alignment() -> None:
    raw = (AGENT_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    _validate_cli_references(raw)


def test_deterministic_signal_loop_worked_ledger_covers_cycles_7_to_9() -> None:
    ledger = (AGENT_SKILL_DIR / "references" / "worked-ledger-picofold.md").read_text(
        encoding="utf-8"
    )
    for run_prefix in ("4a295b35", "63ebafdf", "e63a5b11"):
        assert run_prefix in ledger, f"Worked ledger missing Cycle 7-9 run {run_prefix}"


def test_deterministic_signal_loop_manifest_plugin_and_snapshot_in_sync() -> None:
    manifest = tomllib.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    skills = manifest.get("plugin", {}).get("skills", [])
    matches = [s for s in skills if s.get("name") == "bathos-deterministic-signal-loop"]
    assert len(matches) == 1
    assert matches[0]["path"] == "agent_assets/skills/bathos-deterministic-signal-loop/SKILL.md"

    agent_fm, agent_body = _split_frontmatter((AGENT_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"))
    plugin_fm, plugin_body = _split_frontmatter(
        (PLUGIN_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    )
    assert agent_fm == plugin_fm
    assert agent_body == plugin_body

    for ref_name in EXPECTED_REFERENCES:
        assert (AGENT_SKILL_DIR / "references" / ref_name).read_bytes() == (
            PLUGIN_SKILL_DIR / "references" / ref_name
        ).read_bytes()

    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    snapshot_skills = {s["name"]: s for s in snapshot["bundle"]["skills"]}
    assert "bathos-deterministic-signal-loop" in snapshot_skills
    assert snapshot_skills["bathos-deterministic-signal-loop"]["body"] == agent_body.lstrip("\n")


def test_deterministic_signal_loop_negative_invariants(tmp_path: Path) -> None:
    copy = tmp_path / "skill"
    shutil.copytree(AGENT_SKILL_DIR, copy)
    skill_md = copy / "SKILL.md"
    bad_yaml = skill_md.read_text(encoding="utf-8").replace(
        "description: Iterate,", "description: >\n  Iterate,"
    )
    skill_md.write_text(bad_yaml, encoding="utf-8")
    with pytest.raises(AssertionError, match="folded YAML"):
        _validate_skill_tree(copy)

    with pytest.raises(AssertionError, match="bogus-subcmd"):
        _validate_cli_references("See `bth campaign bogus-subcmd`.")
