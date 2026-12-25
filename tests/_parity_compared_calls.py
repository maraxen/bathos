"""Compared-call records for cell-evidence fixtures, built by the real ``compared_call`` API (WP12c).

``cell_evidence.v1`` requires a record for each side that runs. Fixtures get them the way a script
does: a call through ``compared_call`` on each side. They do not share digests with the arrays the
fixture stores. G25 (WP05c) compares digests, so fixtures that need a mismatch set it up there.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np

from bathos.parity.compared_call import compared_call


def _entry(x: Any) -> Any:
    return x


def both_sides() -> list[dict[str, Any]]:
    """One record per side, as ``ours`` and ``reference`` would write them."""
    records: list[dict[str, Any]] = []
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["none"]) as cc:
            cc.call(_entry, 0)
        records.extend(cc.records)
    return records


def matching_both_sides(
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Real compared-call records whose output_sha256 matches the provided arrays."""
    records: list[dict[str, Any]] = []
    with compared_call(side="ours", frameworks=["none"]) as cc_o:
        arg_o = next(iter(ours_arrays.values())) if len(ours_arrays) == 1 else dict(ours_arrays)
        cc_o.call(_entry, arg_o)
    records.extend(cc_o.records)
    if ref_arrays is not None:
        with compared_call(side="reference", frameworks=["none"]) as cc_r:
            arg_r = next(iter(ref_arrays.values())) if len(ref_arrays) == 1 else dict(ref_arrays)
            cc_r.call(_entry, arg_r)
        records.extend(cc_r.records)
    return records


def seed_passing_nc(
    store: Path | Any,
    cat: Path,
    record_id: str,
    use_id: str = "score-main",
    *,
    nc_run_id: str | None = None,
    project_slug: str = "demo",
    decl_sha: str | None = None,
    ours_arr: Any | None = None,
    ref_arr: Any | None = None,
    per_input: Mapping[str, Any] | None = None,
    array_key: str = "scores",
) -> None:
    """Seed a terminal, discriminating negative-control run for G23."""
    from datetime import UTC, datetime, timedelta

    from bathos.catalog import init_catalog, write_run
    from bathos.parity.grader_kinds import write_negative_control_evidence
    from bathos.parity.store import ParityStore
    from bathos.schema import Run

    if not cat.exists():
        init_catalog(cat)
    rid = nc_run_id or f"nc-{record_id}-{use_id}"
    store_root = store.root if isinstance(store, ParityStore) else Path(store)
    if (
        nc_run_id is None
        and decl_sha is None
        and ours_arr is None
        and ref_arr is None
        and per_input is None
        and (store_root / "negative_controls" / record_id / f"{use_id}.{rid}.json").exists()
    ):
        return
    write_run(
        Run(
            id=rid,
            project_slug=project_slug,
            command="bth run nc.py",
            argv=["bth", "run", "nc.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=datetime.now(UTC) + timedelta(minutes=2),
        ),
        cat,
    )
    actor = {
        "kind": "agent",
        "name": "nc-runner-independent",
        "model": "claude-model-x",
        "session_id": "sess-nc",
        "dispatch_id": "dsp_0000000000000099",
        "agent_id": "agt-nc",
    }
    if per_input is not None:
        write_negative_control_evidence(
            store=store,
            record_id=record_id,
            use_id=use_id,
            run_id=rid,
            actor=actor,
            per_input=per_input,
            compared_calls=matching_both_sides({"v": np.zeros(1)}, {"v": np.ones(1)}),
            n_crashed=0,
            defect_location="implementation",
        )
    else:
        oa = ours_arr if ours_arr is not None else np.array([7.0, 8.0, 9.0], dtype=np.float32)
        ra = ref_arr if ref_arr is not None else np.array([10.0, 20.0, 30.0], dtype=np.float32)
        write_negative_control_evidence(
            store=store,
            record_id=record_id,
            use_id=use_id,
            run_id=rid,
            actor=actor,
            ours_arrays=(om := dict(oa) if isinstance(oa, Mapping) else {array_key: oa}),
            reference_arrays=(rm := dict(ra) if isinstance(ra, Mapping) else {array_key: ra}),
            compared_calls=matching_both_sides(om, rm),
            n_crashed=0,
            defect_location="implementation",
        )
