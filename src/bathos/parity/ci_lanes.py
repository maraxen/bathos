"""Evidence-tier CI lane definitions, template loader, and separation validator (WP48).

Implements Spec 261123 §3.15.6 and §12.2 WP48:
- Fast lane: ``smoke`` and ``toy`` tiers on every ``pull_request``.
- Heavy lane: ``production_shape`` tier on ``schedule`` or manual ``workflow_dispatch``
  on the gate host.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from bathos.parity.schema import DATA_TIERS

FAST_LANE_TIERS: tuple[str, ...] = ("smoke", "toy")
HEAVY_LANE_TIERS: tuple[str, ...] = ("production_shape",)
FAST_LANE_TRIGGERS: tuple[str, ...] = ("pull_request",)
HEAVY_LANE_TRIGGERS: tuple[str, ...] = ("schedule", "workflow_dispatch")

LANE_TIERS: dict[str, tuple[str, ...]] = {
    "fast": FAST_LANE_TIERS,
    "heavy": HEAVY_LANE_TIERS,
}
LANE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "fast": FAST_LANE_TRIGGERS,
    "heavy": HEAVY_LANE_TRIGGERS,
}

_TEMPLATE_NAME = "ci_parity_lanes.yml"


@dataclass(frozen=True, slots=True)
class LaneSpec:
    """Configuration contract for one evidence-tier CI lane."""

    name: str
    tiers: tuple[str, ...]
    triggers: tuple[str, ...]
    runs_on: str
    gate_host: bool = False


def default_lane_specs() -> dict[str, LaneSpec]:
    """Return the canonical fast and heavy WP48 CI lane specifications."""
    return {
        "fast": LaneSpec(
            name="fast",
            tiers=FAST_LANE_TIERS,
            triggers=FAST_LANE_TRIGGERS,
            runs_on="ubuntu-latest",
            gate_host=False,
        ),
        "heavy": LaneSpec(
            name="heavy",
            tiers=HEAVY_LANE_TIERS,
            triggers=HEAVY_LANE_TRIGGERS,
            runs_on="${{ vars.BTH_PARITY_GATE_HOST_RUNNER || 'ubuntu-latest' }}",
            gate_host=True,
        ),
    }


def lane_for_tier(tier: str) -> str:
    """Return ``'fast'`` for ``smoke``/``toy`` or ``'heavy'`` for ``production_shape``."""
    norm = tier.strip()
    if norm in FAST_LANE_TIERS:
        return "fast"
    if norm in HEAVY_LANE_TIERS:
        return "heavy"
    valid = ", ".join(sorted(DATA_TIERS))
    raise ValueError(f"unknown evidence tier {tier!r}; expected one of: {valid}")


def tier_allowed_in_lane(tier: str, lane: str) -> bool:
    """Return whether *tier* is permitted to execute in *lane* (``'fast'`` or ``'heavy'``)."""
    allowed = LANE_TIERS.get(lane.strip())
    if allowed is None:
        raise ValueError(f"unknown CI lane {lane!r}; expected 'fast' or 'heavy'")
    return tier.strip() in allowed


def load_ci_parity_lanes_template() -> str:
    """Load the packaged ``ci_parity_lanes.yml`` GitHub Actions workflow template."""
    try:
        tmpl = resources.files("bathos.templates").joinpath(_TEMPLATE_NAME)
        if tmpl.is_file():
            return tmpl.read_text(encoding="utf-8")
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass
    fallback = Path(__file__).resolve().parents[1] / "templates" / _TEMPLATE_NAME
    return fallback.read_text(encoding="utf-8")


def _load_workflow_mapping(workflow: Mapping[Any, Any] | str | Path) -> dict[Any, Any]:
    if isinstance(workflow, Mapping):
        return dict(workflow)
    raw = workflow.read_text(encoding="utf-8") if isinstance(workflow, Path) else workflow
    parsed = yaml.safe_load(raw)
    if not isinstance(parsed, Mapping):
        raise ValueError("workflow YAML must parse to a mapping")
    return dict(parsed)


def parse_ci_parity_lanes_workflow(source: str | Path | None = None) -> dict[Any, Any]:
    """Parse *source* (or the bundled template when omitted) as a workflow YAML mapping."""
    if source is None:
        return _load_workflow_mapping(load_ci_parity_lanes_template())
    return _load_workflow_mapping(source)


def _extract_triggers(doc: Mapping[Any, Any]) -> Mapping[str, Any] | None:
    # PyYAML (YAML 1.1) parses an unquoted top-level `on:` key as boolean True.
    raw = doc["on"] if "on" in doc else doc.get(True)
    return raw if isinstance(raw, Mapping) else None


def _parse_tier_list(raw_tiers: Any) -> list[str]:
    if isinstance(raw_tiers, str):
        return [tok.strip() for tok in raw_tiers.split(",") if tok.strip()]
    if isinstance(raw_tiers, (list, tuple)):
        return [str(tok).strip() for tok in raw_tiers if str(tok).strip()]
    return []


def validate_ci_parity_lanes_workflow(workflow: Mapping[Any, Any] | str | Path) -> list[str]:
    """Validate that a workflow YAML enforces WP48 fast/heavy trigger and tier separation."""
    errors: list[str] = []
    try:
        doc = _load_workflow_mapping(workflow)
    except (ValueError, yaml.YAMLError) as exc:
        return [f"invalid workflow YAML: {exc}"]

    triggers = _extract_triggers(doc)
    if triggers is None:
        errors.append("workflow missing 'on' triggers mapping")
    else:
        for req_trigger in (*FAST_LANE_TRIGGERS, *HEAVY_LANE_TRIGGERS):
            if req_trigger not in triggers:
                errors.append(f"workflow missing required trigger {req_trigger!r}")

    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        errors.append("workflow missing 'jobs' mapping")
        return errors

    fast_job = jobs.get("parity-fast")
    if not isinstance(fast_job, Mapping):
        errors.append("workflow missing 'parity-fast' job")
    else:
        fast_env = fast_job.get("env")
        if not isinstance(fast_env, Mapping):
            errors.append("parity-fast job missing 'env' mapping")
        else:
            if fast_env.get("BTH_PARITY_LANE") != "fast":
                errors.append("parity-fast env.BTH_PARITY_LANE must be 'fast'")
            fast_tiers = _parse_tier_list(fast_env.get("BTH_PARITY_TIERS"))
            if not fast_tiers:
                errors.append("parity-fast env.BTH_PARITY_TIERS must list fast tiers ('smoke,toy')")
            if "production_shape" in fast_tiers:
                errors.append("parity-fast must not run 'production_shape'")
            bad_fast = [t for t in fast_tiers if t not in FAST_LANE_TIERS]
            if bad_fast:
                errors.append(f"parity-fast has invalid tier(s) for fast lane: {bad_fast!r}")
        fast_if = str(fast_job.get("if") or "")
        if "pull_request" not in fast_if:
            errors.append("parity-fast 'if' must target 'pull_request'")

    heavy_job = jobs.get("parity-heavy")
    if not isinstance(heavy_job, Mapping):
        errors.append("workflow missing 'parity-heavy' job")
    else:
        heavy_env = heavy_job.get("env")
        if not isinstance(heavy_env, Mapping):
            errors.append("parity-heavy job missing 'env' mapping")
        else:
            if heavy_env.get("BTH_PARITY_LANE") != "heavy":
                errors.append("parity-heavy env.BTH_PARITY_LANE must be 'heavy'")
            heavy_tiers = _parse_tier_list(heavy_env.get("BTH_PARITY_TIERS"))
            if heavy_tiers != list(HEAVY_LANE_TIERS):
                errors.append(
                    f"parity-heavy env.BTH_PARITY_TIERS must be ['production_shape'], got {heavy_tiers!r}"
                )
        heavy_if = str(heavy_job.get("if") or "")
        if "pull_request" in heavy_if:
            errors.append("parity-heavy 'if' must not run on 'pull_request'")
        if "schedule" not in heavy_if or "workflow_dispatch" not in heavy_if:
            errors.append("parity-heavy 'if' must require 'schedule' or 'workflow_dispatch'")

    return errors


def assert_valid_ci_parity_lanes_workflow(workflow: Mapping[Any, Any] | str | Path) -> None:
    """Raise ``ValueError`` if *workflow* violates WP48 fast/heavy lane separation."""
    errors = validate_ci_parity_lanes_workflow(workflow)
    if errors:
        raise ValueError("; ".join(errors))


def render_ci_parity_lanes_workflow(
    *,
    name: str = "Parity Evidence Lanes",
    fast_command: str = 'uv run pytest -m "parity_fast" --tb=short -v --junitxml=parity-fast-report.xml',
    heavy_command: str = 'uv run pytest -m "parity_heavy" --tb=short -v --junitxml=parity-heavy-report.xml',
    heavy_runner: str | None = None,
    schedule_cron: str = "0 5 * * 1",
) -> str:
    """Render a customized WP48 CI workflow from the bundled template and validate it."""
    doc = parse_ci_parity_lanes_workflow()
    # Normalize YAML-1.1 boolean key `True` back to `"on"` before dumping.
    if True in doc and "on" not in doc:
        on_val = doc.pop(True)
        normalized: dict[str, Any] = {"name": name, "on": on_val}
        for k, v in doc.items():
            if k == "name":
                continue
            normalized[str(k)] = v
        doc = normalized
    else:
        doc["name"] = name

    triggers = doc.get("on")
    if isinstance(triggers, dict):
        triggers["schedule"] = [{"cron": schedule_cron}]

    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        fast_job = jobs.get("parity-fast")
        if isinstance(fast_job, dict):
            for step in fast_job.get("steps", ()):
                if isinstance(step, dict) and "Run fast-lane parity checks" in str(step.get("name", "")):
                    step["run"] = fast_command
        heavy_job = jobs.get("parity-heavy")
        if isinstance(heavy_job, dict):
            if heavy_runner is not None:
                heavy_job["runs-on"] = heavy_runner
            for step in heavy_job.get("steps", ()):
                if isinstance(step, dict) and "Run heavy-lane parity checks" in str(step.get("name", "")):
                    step["run"] = heavy_command

    assert_valid_ci_parity_lanes_workflow(doc)
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)
