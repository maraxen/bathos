"""Smoke tests for the iterating-deterministic-signals skill and plugin bundle parity."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import duckdb

from bathos.sidecar import Sidecar, parse_sidecar
from bathos.validate import validate_result_against_sidecar, validate_sidecar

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


def _worked_example() -> str:
    return (ASSET / "references" / "worked-example.md").read_text(encoding="utf-8")


def _example_sidecar(tmp_path: Path) -> tuple[Sidecar, Path]:
    (block,) = re.findall(r"```toml\n(.*?)```", _worked_example(), re.S)
    path = tmp_path / "log_flagger_c03.bth.toml"
    path.write_text(block, encoding="utf-8")
    return parse_sidecar(path), path


def _example_result() -> dict[str, object]:
    (block,) = re.findall(r"```python\n(.*?)```", _worked_example(), re.S)
    literal = block.split("result = ", 1)[1].split("\n}", 1)[0] + "\n}"
    return eval(literal, {})  # a dict literal from our own file, with two divisions


def test_worked_example_result_fails_its_outcomes(tmp_path: Path) -> None:
    sidecar, path = _example_sidecar(tmp_path)
    errors, matched = validate_result_against_sidecar(sidecar, _example_result(), path)
    assert not errors, errors
    assert matched == "fail"


def test_worked_example_exactly_one_outcome_holds(tmp_path: Path) -> None:
    sidecar, _ = _example_sidecar(tmp_path)
    # (caught with caught_current = 97, total rate, worst host rate) -> expected outcome
    cases = {
        (100, 0.02, 0.05): "pass",
        (99, 0.02, 0.05): "marginal",
        (97, 0.02, 0.05): "marginal",
        (96, 0.02, 0.05): "fail",
        (110, 0.021, 0.05): "fail",
        (110, 0.02, 0.051): "fail",
    }
    for (caught, rate, worst), expected in cases.items():
        row = (
            f"SELECT {caught} AS caught, 97 AS caught_current, "
            f"{rate}::DOUBLE AS false_alarm_rate, {worst}::DOUBLE AS worst_host_false_alarm_rate"
        )
        held = [
            label
            for label, spec in sidecar.outcomes.items()
            if duckdb.sql(f"SELECT {spec.condition} FROM ({row})").fetchone() == (True,)
        ]
        assert held == [expected], (caught, rate, worst)


def test_worked_example_tables_match_the_result() -> None:
    rows = re.findall(r"^\| ([^|]+?) \| (\d+) \| (\d+) \|$", _worked_example(), re.M)
    assert [(name, int(caught), int(alarms)) for name, caught, alarms in rows] == [
        ("flag nothing", 0, 0),
        ("R0: no timestamp", 66, 150),
        ("R1: R0 + continuation lines", 64, 19),
        ("R0 + brace balance (change 2 alone)", 99, 154),
        ("R2: R1 + brace balance", 97, 23),
        ("R0 + length limit (change 3 alone)", 71, 195),
        ("R3: R2 + length limit", 99, 68),
        ("flag nothing", 0, 0),
        ("R0", 42, 112),
        ("R2 (frozen)", 61, 21),
    ]
    table = {name: (int(caught), int(alarms)) for name, caught, alarms in rows}
    result = _example_result()
    assert result["caught_current"] == table["R2: R1 + brace balance"][0]
    assert result["caught"] == table["R3: R2 + length limit"][0]
    assert result["false_alarm_rate"] == table["R3: R2 + length limit"][1] / 1880


def test_worked_example_sidecar_is_valid(tmp_path: Path) -> None:
    sidecar, path = _example_sidecar(tmp_path)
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
