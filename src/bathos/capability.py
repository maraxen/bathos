"""Capability probe (B2-06, #2181, AC-20) and parity capability/skew checks (#6928).

Grounding: B2-06's gate text asks for "a machine-checkable endpoint reporting whether Run.seed +
the stats battery are live (not a hand-maintained attestation)", so a loop controller (T2-27,
xtrax-side, not yet built) can "probe live-capability before confirmatory start" rather than
trusting a static doc/flag that could drift from reality.

"Live" here means infrastructure readiness, not data presence -- deliberately checked BEFORE any
campaign work happens (a not-yet-started confirmatory campaign has no seed data recorded yet, so a
data-presence check would always read "not live" and be useless for its own stated purpose):

- `seed_live`: whether the CURRENT catalog's warm `runs` table actually has the B2-02 columns
  (`seed`, `baseline_hpo_trials`, `baseline_hpo_compute_budget`).
- `stats_battery_live`: whether scipy (the `bathos[stats]` extra, B2-01) is importable in the
  current environment.
- `#6928`: identity & parity capability checks (`check_capability_requirements`) short-circuit via
  ``bathos.runtime_info.get_bathos_identity()`` without importing ``bathos.index`` or opening
  ``bathos.db`` so SLURM wrappers never touch DuckDB.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.errors import RESOLUTION_HINTS, BathosErrorCode
from bathos.runtime_info import (
    PARITY_CAPABILITIES,
    PARITY_RING,
    check_identity_requirements,
    get_bathos_identity,
)

SEED_COLUMNS = ("seed", "baseline_hpo_trials", "baseline_hpo_compute_budget")


@dataclass(frozen=True, slots=True)
class CapabilityReport:
    """The composed B2-06 + #6928 probe result."""

    seed_live: bool
    missing_seed_columns: tuple[str, ...]
    stats_battery_live: bool
    stats_unavailable_reason: str
    bathos_version: str = ""
    bathos_commit: str | None = None
    commit_dirty: bool | None = None
    commit_source: str = ""
    parity_ring: int = PARITY_RING
    capabilities: tuple[str, ...] = PARITY_CAPABILITIES
    warnings: tuple[str, ...] = ()


_BATHOS_PIN_RE = re.compile(r"^bathos==([A-Za-z0-9_.+-]+)$")


def _mcp_config_paths(home: Path) -> list[Path]:
    paths = [
        home / ".gemini" / "config" / "plugins" / "bathos" / "mcp_config.json",
        home / ".claude.json",
    ]
    plugins = home / ".claude" / "plugins"
    if plugins.is_dir():
        paths.extend(sorted(plugins.rglob("mcp*.json")))
    return paths


def _pinned_bathos_versions(config_path: Path) -> list[str]:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return []
    pinned: list[str] = []
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        args = server.get("args") or []
        if not isinstance(args, list):
            continue
        for arg in args:
            match = _BATHOS_PIN_RE.match(str(arg))
            if match:
                pinned.append(match.group(1))
        command = str(server.get("command") or "")
        match = _BATHOS_PIN_RE.match(command)
        if match:
            pinned.append(match.group(1))
    return pinned


def detect_mcp_version_skew(
    *,
    home: Path | None = None,
    installed_version: str | None = None,
) -> list[dict[str, str]]:
    """Return exported MCP configs whose ``bathos==<ver>`` pin differs from this install."""
    root = Path.home() if home is None else Path(home)
    installed = installed_version or get_bathos_identity().version
    findings: list[dict[str, str]] = []
    for path in _mcp_config_paths(root):
        if not path.is_file():
            continue
        for pinned in _pinned_bathos_versions(path):
            if pinned != installed:
                findings.append(
                    {
                        "path": str(path),
                        "pinned_version": pinned,
                        "installed_version": installed,
                    }
                )
    return findings


def _warm_runs_columns(catalog_dir: Path) -> set[str] | None:
    """The actual column names on the warm `runs` table, or None if no warm DB exists yet
    (catalog is cool-tier only -- `bth compact` has never run)."""
    from bathos.index import catalog_readable, connect_read

    if not catalog_readable(catalog_dir):
        return None
    con = connect_read(catalog_dir, read_only=True)
    try:
        rows = con.execute("PRAGMA table_info('runs')").fetchall()
        return {row[1] for row in rows}
    finally:
        con.close()


def check_seed_live(catalog_dir: Path) -> tuple[bool, tuple[str, ...]]:
    """Whether this catalog's warm `runs` table has all of `SEED_COLUMNS`.

    Returns:
        `(True, ())` if all three B2-02 columns are present. `(False, missing)` otherwise --
        `missing` names exactly which columns are absent (including all three if no warm DB
        exists yet at all).
    """
    columns = _warm_runs_columns(catalog_dir)
    if columns is None:
        return False, SEED_COLUMNS
    missing = tuple(c for c in SEED_COLUMNS if c not in columns)
    return (len(missing) == 0, missing)


def check_stats_battery_live() -> tuple[bool, str]:
    """Whether scipy (the `bathos[stats]` extra) is importable right now.

    Returns:
        `(True, "")` if scipy imports cleanly. `(False, reason)` otherwise, naming the install
        command -- the same message `bathos.stats_gates.ScipyUnavailableError` raises, kept in
        sync by intent (both name `bathos[stats]`) rather than by importing that module's
        private `_require_scipy` helper.
    """
    try:
        import scipy.stats  # noqa: F401
    except ImportError:
        return False, "scipy is not installed. Install with: uv tool install 'bathos[stats]'"
    return True, ""


def probe_capabilities(catalog_dir: Path) -> CapabilityReport:
    """The composed B2-06 probe: `seed_live`, `stats_battery_live`, and bathos identity."""
    seed_live, missing = check_seed_live(catalog_dir)
    stats_live, reason = check_stats_battery_live()
    identity = get_bathos_identity()
    warnings: list[str] = []
    try:
        for item in detect_mcp_version_skew(installed_version=identity.version):
            warnings.append(
                "MCP version skew: "
                f"{item['path']} pins bathos=={item['pinned_version']} "
                f"but installed bathos is {item['installed_version']}"
            )
    except OSError:
        pass
    return CapabilityReport(
        seed_live=seed_live,
        missing_seed_columns=missing,
        stats_battery_live=stats_live,
        stats_unavailable_reason=reason,
        bathos_version=identity.version,
        bathos_commit=identity.commit,
        commit_dirty=identity.commit_dirty,
        commit_source=identity.commit_source,
        parity_ring=identity.parity_ring,
        capabilities=identity.capabilities,
        warnings=tuple(warnings),
    )


def check_capability_requirements(
    *,
    require_parity_ring: int | None = None,
    require_capabilities: Sequence[str] | str = (),
    require_commit: str | None = None,
) -> dict[str, Any]:
    """Check running bathos identity against ring, capability, and commit requirements.

    Strictly DuckDB-free: never imports ``bathos.index`` or opens ``bathos.db``.
    """
    identity = get_bathos_identity()
    failures, missing_caps = check_identity_requirements(
        identity,
        min_parity_ring=require_parity_ring,
        required_capabilities=require_capabilities,
        required_commit=require_commit,
    )
    ok = len(failures) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "bathos_version": identity.version,
        "bathos_commit": identity.commit,
        "commit_dirty": identity.commit_dirty,
        "commit_source": identity.commit_source,
        "parity_ring": identity.parity_ring,
        "capabilities": list(identity.capabilities),
        "missing_capabilities": missing_caps,
        "errors": failures,
    }
    if not ok:
        payload["error_code"] = BathosErrorCode.CAPABILITY_SKEW.value
        payload["error"] = "; ".join(failures)
        payload["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode.CAPABILITY_SKEW]
    return payload


__all__ = [
    "SEED_COLUMNS",
    "CapabilityReport",
    "check_capability_requirements",
    "check_seed_live",
    "check_stats_battery_live",
    "detect_mcp_version_skew",
    "probe_capabilities",
]
