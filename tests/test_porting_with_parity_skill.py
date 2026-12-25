"""The porting-with-parity skill ships, is linked, and keeps the stages in their required order."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import yaml

from bathos.cli_cyclopts import app
from tests._cyclopts_runner import CyclopticRunner

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "agent_assets" / "skills" / "porting-with-parity"
PLUGIN_DIR = ROOT / "plugin" / "skills" / "porting-with-parity"
SKILL = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_frontmatter_and_manifest_entry() -> None:
    meta = yaml.safe_load(SKILL.split("---", 2)[1])
    assert meta["name"] == "porting-with-parity"
    assert "port" in meta["when_to_use"]
    manifest = tomllib.loads((ROOT / ".praxia" / "manifest.toml").read_text(encoding="utf-8"))
    paths = [s["path"] for s in manifest["plugin"]["skills"] if s["name"] == "porting-with-parity"]
    assert paths == ["agent_assets/skills/porting-with-parity/SKILL.md"]


def test_stages_come_in_order_with_the_port_after_the_evidence() -> None:
    headings = re.findall(r"^## (\d)\. (.+)$", SKILL, flags=re.M)
    assert [int(n) for n, _ in headings] == [1, 2, 3, 4, 5, 6, 7]
    order = [
        "goal and the task with the user",
        "Analyse the reference",
        "Read the documentation",
        "golden evidence",
        "benchmark",
        "Write the port",
        "Report",
    ]
    for (_, title), expected in zip(headings, order, strict=True):
        assert expected in title


def test_references_exist_are_linked_and_ship_in_the_plugin() -> None:
    linked = set(re.findall(r"\]\((references/[^)]+)\)", SKILL))
    on_disk = {f"references/{p.name}" for p in (SKILL_DIR / "references").glob("*.md")}
    assert linked == on_disk
    for name in on_disk:
        assert (PLUGIN_DIR / name).read_bytes() == (SKILL_DIR / name).read_bytes()


def test_other_skills_point_here() -> None:
    for name in ("using-bathos", "parity-report"):
        text = (ROOT / "agent_assets" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        assert "**porting-with-parity**" in text


def test_named_bth_commands_and_flags_exist() -> None:
    texts = [p.read_text(encoding="utf-8") for p in SKILL_DIR.rglob("*.md")]
    texts.append((ROOT / "agent_assets/skills/parity-report/SKILL.md").read_text(encoding="utf-8"))
    spans = [m for text in texts for m in re.findall(r"`(bth [^`]+)`", text)]
    assert spans
    helps: dict[tuple[str, ...], str] = {}
    for span in spans:
        words: list[str] = []
        for word in span.split()[1:]:
            if not re.fullmatch(r"[a-z][a-z-]*", word):
                break
            words.append(word)
        key = tuple(words)
        if key not in helps:
            result = CyclopticRunner().invoke(app, [*words, "--help"])
            assert result.exit_code == 0, span
            helps[key] = result.output
        for flag in re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", span):
            assert re.search(rf"(?<![\w-]){flag}(?![\w-])", helps[key]), (span, flag)


def test_rules_that_must_not_be_lost() -> None:
    flat = " ".join(SKILL.split())
    for rule in (
        "Every stage ends with an adversarial check.",
        "Why it might not be,",
        "Choose metrics and tolerances **before** the port produces any numbers",
        "No stage and no adversarial check is skipped",
        "Never shorten work that will support a claim or a paper.",
        "which architectures and devices the reference's authors recommend or support",
        "NOT TESTED: <device>",
        "Make no comparison with the reference before declaring",
        "have someone other than whoever chose the metric plant a defect",
        "or a resume that mixes in stale results, must not be able to pass",
        "and the reference has been timed",
        # the clean-room paragraph
        "the implementer must not read the reference",
        "generate the **deny policy**",
        "**latch** the implementer session",
        "**you or a person opens the sessions**, never the implementer",
        "the implementer is a **top-level session**, not a subagent",
        "every commit carries a `Session-Id:` **trailer**",
        "**seal** every session",
    ):
        assert rule in flat, rule


def test_rules_in_the_references_that_must_not_be_lost() -> None:
    declaring = (SKILL_DIR / "references" / "declaring-a-port.md").read_text(encoding="utf-8")
    assert "must not be the one who chose the metric" in " ".join(declaring.split())
    order = (SKILL_DIR / "references" / "clean-room-order.md").read_text(encoding="utf-8")
    flat = " ".join(order.split())
    for rule in (
        "**synthetic**",
        "No live Claude Code hook has been exercised.",
        "Do not test the hook with a denied call in the implementer session.",
        "It does not show",
    ):
        assert rule in flat, rule


def test_documented_output_types_match_the_schema() -> None:
    from bathos.parity.schema import OUTPUT_TYPES_BASE

    text = (SKILL_DIR / "references" / "declaring-a-port.md").read_text(encoding="utf-8")
    line = next(row for row in text.splitlines() if row.startswith("- `output_type` takes"))
    assert set(re.findall(r"`([a-z]+)`", line)) == set(OUTPUT_TYPES_BASE)


def test_plugin_copy_carries_the_same_body() -> None:
    shipped = (PLUGIN_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert SKILL.split("---", 2)[2].strip() == shipped.split("---", 2)[2].strip()


def test_negative_control_command_shows_a_valid_actor() -> None:
    from bathos.parity.judgement import parse_actor

    text = (ROOT / "agent_assets/skills/parity-report/SKILL.md").read_text(encoding="utf-8")
    actors = re.findall(r"""\{"kind":"(?:agent|person)"[^}]*\}""", text)
    assert len(actors) == 2
    for actor in actors:
        parse_actor(json.loads(actor.replace("<name>", "reviewer-1").replace("<id>", "ses_1")))
