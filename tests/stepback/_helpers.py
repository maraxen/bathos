"""Shared fixtures for the step-back lifecycle / engine-state tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from bathos.campaigns import add_run_to_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.schema import Run

BASE = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)


def catalog_with_runs(tmp_catalog: Path, outcomes: list[str]) -> list[str]:
    """Write one cool run per outcome (hourly, oldest first) and compact them warm."""
    init_catalog(tmp_catalog)
    ids: list[str] = []
    for i, outcome in enumerate(outcomes):
        run = Run(
            project_slug="proj",
            command=f"python r{i}.py",
            argv=["python", f"r{i}.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=BASE + timedelta(hours=i),
            status="completed",
            exit_code=0,
            outcome=outcome,
        )
        write_run(run, tmp_catalog)
        ids.append(run.id)
    compact(tmp_catalog)
    return ids


def open_db(catalog: Path):
    return duckdb.connect(str(catalog / "bathos.db"))


def campaign_with_runs(
    catalog: Path, outcomes: list[str], *, mode: str = "exploration"
) -> tuple[str, list[str]]:
    """A campaign whose members are the given runs (linked without trigger side effects)."""
    ids = catalog_with_runs(catalog, outcomes)
    db = open_db(catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode=mode)
        for rid in ids:
            add_run_to_campaign(db, camp.id, rid)  # no catalog_dir: no lifecycle hook
        db.commit()
        return camp.id, ids
    finally:
        db.close()
