"""Smoke tests for the iterating-deterministic-signals skill and plugin bundle parity."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from bathos.sidecar import parse_sidecar
from bathos.validate import validate_sidecar

ROOT = Path(__file__).resolve().parents[1]
NAME = "iterating-deterministic-signals"
ASSET = ROOT / "agent_assets" / "skills" / NAME
PLUGIN = ROOT / "plugin" / "skills" / NAME
REFERENCES = (
    "principles.md",
    "cycle-ledger-template.md",
    "exit-dossier-template.md",
    "worked-example.md",
)


def test_frontmatter_sections_and_references() -> None:
    text = (ASSET / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith(f"---\nname: {NAME}\n")
    frontmatter = text.split("\n---\n", 1)[0]
    # cisternal does not fold YAML block scalars, so the description must be one line.
    assert re.search(r"^description: [A-Za-z].+$", frontmatter, re.M)
    assert re.search(r"^when_to_use: 'Triggers: .+'$", frontmatter, re.M)

    for heading in (
        "## When to use it",
        "## When not to use it",
        "## The cycle",
        "## Stop rules",
        "## How a cycle maps to bathos",
    ):
        assert heading in text, f"Missing required section: {heading}"
    for ref in REFERENCES:
        assert f"references/{ref}" in text
        assert (ASSET / "references" / ref).is_file()


def test_worked_example_sidecar_is_valid(tmp_path: Path) -> None:
    text = (ASSET / "references" / "worked-example.md").read_text(encoding="utf-8")
    (block,) = re.findall(r"```toml\n(.*?)```", text, re.S)
    path = tmp_path / "log_flagger_c03.bth.toml"
    path.write_text(block, encoding="utf-8")

    sidecar = parse_sidecar(path)
    checked = validate_sidecar(sidecar, path, gate_ready=True, enforce_stat005=True)
    assert checked.ok, checked.errors
    assert sidecar.stage_name == "validation"
    assert set(sidecar.outcomes) == {"pass", "marginal", "fail"}


def test_registered_and_synced_in_bundle() -> None:
    manifest = tomllib.loads((ROOT / ".praxia" / "manifest.toml").read_text(encoding="utf-8"))
    assert {
        "name": NAME,
        "path": f"agent_assets/skills/{NAME}/SKILL.md",
    } in manifest["plugin"]["skills"]

    # The bundle re-quotes the frontmatter of SKILL.md, so compare that file by its body.
    body = (ASSET / "SKILL.md").read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert (PLUGIN / "SKILL.md").read_text(encoding="utf-8").split("\n---\n", 1)[1] == body
    for ref in REFERENCES:
        assert (PLUGIN / "references" / ref).read_bytes() == (
            ASSET / "references" / ref
        ).read_bytes()

    snapshot = json.loads((ROOT / "src" / "bathos" / "agent_plugin.json").read_text("utf-8"))
    assert NAME in {skill["name"] for skill in snapshot["bundle"]["skills"]}
