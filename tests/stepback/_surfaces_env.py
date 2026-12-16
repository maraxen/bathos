"""Shared catalog/workspace builder for the step-back MCP/CLI surface tests.

Builds a legacy-mode catalog (``bathos.db`` plus cool-tier JSON) holding one confirmation
campaign with member runs whose sidecars exist on disk, and a *separate* workspace directory with
its own ``.bth.toml``. Keeping the workspace apart from both the catalog and the process cwd is
what lets the parity tests tell ``workspace_root`` forwarding apart from cwd/env drift.

The stepback warm tables are deliberately NOT pre-created: the engine's own
``ingest_stepback_fragments`` creates them with the real schema.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import create_campaign

AGENT_ENV_VARS = (
    "BTH_AGENT_MODE",
    "CLAUDE_AGENT",
    "CLAUDE_AGENT_ID",
    "AGENT_NAME",
    "SUBAGENT_ID",
    "ANTIGRAVITY_AGENT",
    "BTH_WORKSPACE_ROOT",
    "BTH_STEP_BACK_ENFORCE",
)

RUBRIC_DIMS = (
    "question_validity",
    "empirical_progress",
    "theoretical_grounding",
    "resource_efficiency",
    "risk_confound_surface",
)

DEFAULT_BTH_TOML = '[project]\nslug = "testproj"\n\n[stepback]\nagent_hold_discharge = "agentic"\n'


@dataclass
class SurfaceEnv:
    tmp_path: Path
    catalog_dir: Path
    workspace_root: Path
    campaign_id: str
    run_ids: list[str]
    elsewhere: Path

    @property
    def cat(self) -> str:
        return str(self.catalog_dir)

    @property
    def ws(self) -> str:
        return str(self.workspace_root)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rubric_scores(value: int = 5) -> dict[str, int]:
    return dict.fromkeys(RUBRIC_DIMS, value)


def rubric_rationales(prefix: str = "Reviewed primary records") -> dict[str, str]:
    return {dim: f"{prefix} for {dim}" for dim in RUBRIC_DIMS}


def build_surface_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    n_runs: int = 3,
    bth_toml: str = DEFAULT_BTH_TOML,
    mode: str = "confirmation",
) -> SurfaceEnv:
    for var in AGENT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir(parents=True)
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".bth.toml").write_text(bth_toml, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    # A process cwd with no .bth.toml: anything that resolves config from cwd falls over here.
    monkeypatch.chdir(elsewhere)

    con = duckdb.connect(str(cat_dir / "bathos.db"))
    con.execute(
        """
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY, project_slug TEXT, name TEXT, mode TEXT, question TEXT,
            hypothesis TEXT, status TEXT, started_at TEXT, concluded_at TEXT, conclusion TEXT,
            outcome_label TEXT, parent_campaign_id TEXT, stopping_threshold REAL,
            negative_check TEXT, claim_path TEXT, claim_sha256 TEXT, claim_mode TEXT
        );
        CREATE TABLE campaign_runs (campaign_id TEXT, run_id TEXT);
        CREATE TABLE runs (
            id TEXT PRIMARY KEY, started_at TEXT, status TEXT, author TEXT, agent_mode TEXT,
            outcome TEXT, tentative_outcome TEXT, sidecar_path TEXT, sidecar_sha256 TEXT,
            metadata TEXT
        );
        """
    )
    camp = create_campaign(
        con,
        "camp_surfaces",
        mode=mode,
        question="Do the step-back surfaces agree?",
        hypothesis="They do",
        project_slug="testproj",
        catalog_dir=cat_dir,
    )
    run_ids = [f"run_srf_{i + 1}" for i in range(n_runs)]
    for i, rid in enumerate(run_ids):
        sidecar = cat_dir / f"{rid}.bth.toml"
        sidecar.write_text('[experiment]\nhypothesis = "fixture"\n', encoding="utf-8")
        con.execute(
            "INSERT INTO runs (id, started_at, status, author, agent_mode, outcome, tentative_outcome,"
            " sidecar_path, sidecar_sha256, metadata) VALUES (?, ?, 'completed', 'exp_author', '', 'pass',"
            " NULL, ?, ?, '{\"author\": \"exp_author\"}')",
            [rid, f"2026-10-27T{10 + i:02d}:00:00Z", str(sidecar), _sha256_file(sidecar)],
        )
        con.execute("INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [camp.id, rid])
    con.commit()
    con.close()

    return SurfaceEnv(
        tmp_path=tmp_path,
        catalog_dir=cat_dir,
        workspace_root=ws,
        campaign_id=camp.id,
        run_ids=run_ids,
        elsewhere=elsewhere,
    )
