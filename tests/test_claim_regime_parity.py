"""Tests for Wave B (#3831) regime-scoped parity attestation in claim.py."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import add_run_to_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import (
    attest_parity,
    canonicalize_regime,
    check_regime_compatibility,
    parity_confound_check,
    parse_claim,
    register_claim,
    resolve_production_regime,
    validate_claim,
)
from bathos.compact import compact
from bathos.schema import Run


def _make_claim_toml(
    *,
    parity_run_id: str = "",
    reference_regime_toml: str = "",
) -> str:
    parity_block = f'parity_run_id = "{parity_run_id}"\n'
    return f"""[claim]
headline = "Test regime-scoped claim"
kill_condition = "Parity or accuracy regresses"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]

[[confounds]]
id = "C_parity"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
{parity_block}{reference_regime_toml}"""


def _setup_warm_catalog(tmp_path: Path, runs: list[Run]) -> Path:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    for run in runs:
        write_run(run, cat)
    compact(cat)
    return cat


def _make_run(
    *,
    run_id: str,
    timestamp: datetime,
    outcome: str = "pass",
    parity_run_type: str | None = None,
    metadata: dict | None = None,
    output_metadata: dict | None = None,
    claim_discriminates: str = '["H_primary"]',
) -> Run:
    return Run(
        id=run_id,
        project_slug="proj",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        timestamp=timestamp,
        status="completed",
        exit_code=0,
        outcome=outcome,
        parity_run_type=parity_run_type,
        metadata=json.dumps(metadata or {}),
        output_metadata=json.dumps(output_metadata) if output_metadata is not None else None,
        claim_discriminates=claim_discriminates,
    )


def test_canonicalize_regime_synonyms_and_normalization() -> None:
    canon = canonicalize_regime(
        {
            "multichain": True,
            "scored_scope": "Designable_Only",
            "decoding_order": ["Random", "AR"],
            "device": ["CUDA:0", "ROCM:1", "h200"],
            "temperature": 0.1,
        }
    )
    assert canon["multichain"] is True
    assert canon["scored_scope"] == "designable_only"
    assert canon["decoding_order"] == ["ar", "arbitrary"]
    assert canon["device"] == ["gpu", "h200"]
    assert canon["temperature"] == 0.1

    canon_exp = canonicalize_regime({"decoding_order": ["fixed", "deterministic", "unconstrained"]})
    assert canon_exp["decoding_order"] == ["arbitrary", "explicit"]


def test_check_regime_compatibility_subsumption_and_fail_closed() -> None:
    # Parity covers wider scope ("all", ["random", "autoregressive"], "gpu") -> compatible with narrower prod
    ok, mismatches = check_regime_compatibility(
        {
            "multichain": True,
            "scored_scope": "designable_only",
            "decoding_order": "random",
            "device": "cuda:0",
        },
        {
            "multichain": True,
            "scored_scope": "all",
            "decoding_order": ["ar", "random"],
            "device": "gpu",
        },
    )
    assert ok is True
    assert mismatches == []

    # Parity missing a boolean capability required by production -> fails closed
    ok2, mismatches2 = check_regime_compatibility(
        {"multichain": True},
        {"scored_scope": "all"},
    )
    assert ok2 is False
    assert any("multichain" in m for m in mismatches2)

    # Boolean False is non-constraining for backward compatibility when parity omits it
    ok3, mismatches3 = check_regime_compatibility(
        {"multichain": False},
        {"scored_scope": "all"},
    )
    assert ok3 is True
    assert mismatches3 == []

    # Parity only scored_scope="designable_only" cannot cover prod="all"
    ok4, mismatches4 = check_regime_compatibility(
        {"scored_scope": "all"},
        {"scored_scope": "designable_only"},
    )
    assert ok4 is False
    assert any("scored_scope" in m for m in mismatches4)

    # Generic gpu does not subsume specific h200 requirement
    ok5, mismatches5 = check_regime_compatibility(
        {"device": "h200"},
        {"device": "gpu"},
    )
    assert ok5 is False
    assert any("device" in m for m in mismatches5)


def test_resolve_production_regime_merges_campaign_runs_and_excludes_nonverdicts(
    tmp_path: Path,
) -> None:
    t0 = datetime.now(UTC) + timedelta(minutes=1)
    runs = [
        _make_run(
            run_id="prod_run_1",
            timestamp=t0 + timedelta(minutes=1),
            outcome="pass",
            metadata={"parity_regime": {"multichain": False, "scored_scope": "designable_only", "device": "cuda:0"}},
        ),
        _make_run(
            run_id="prod_run_2",
            timestamp=t0 + timedelta(minutes=2),
            outcome="fail",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all", "decoding_order": "random"}},
        ),
        # Non-verdict outcome, parity run, and hidden run must all be excluded
        _make_run(
            run_id="non_verdict",
            timestamp=t0 + timedelta(minutes=3),
            outcome="unknown",
            metadata={"parity_regime": {"custom_axis": "should_ignore"}},
        ),
        _make_run(
            run_id="parity_ref",
            timestamp=t0 + timedelta(minutes=3),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"custom_axis": "parity_ignore"}},
        ),
        _make_run(
            run_id="hidden_run",
            timestamp=t0 + timedelta(minutes=3),
            outcome="pass",
            metadata={"parity_regime": {"custom_axis": "hidden_ignore"}},
        ),
        # Run missing parity_regime creates partial_coverage
        _make_run(
            run_id="prod_no_regime",
            timestamp=t0 + timedelta(minutes=4),
            outcome="pass",
            metadata={},
        ),
    ]
    cat = _setup_warm_catalog(tmp_path, runs)
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        from bathos.index import SUPERSESSION_EDGES_DDL

        camp = create_campaign(db, name="c1", project_slug="proj", mode="confirmation")
        for r in runs:
            add_run_to_campaign(db, camp.id, r.id)
        db.execute(SUPERSESSION_EDGES_DDL)
        db.execute(
            "INSERT INTO supersession_edges VALUES (?, 'run', 'hidden_run', 'run', 'prod_run_2', 'test', 'tester', ?)",
            ["sup_hidden_1", datetime.now(UTC).isoformat()],
        )

        coverage_info: dict[str, object] = {}
        resolved = resolve_production_regime(
            {"reference_parity": {"regime": {"decoding_order": ["ar"], "seed_budget": 10}}},
            db=db,
            catalog_dir=cat,
            campaign_id=camp.id,
            coverage_info=coverage_info,
        )
        assert resolved["multichain"] is True
        assert resolved["scored_scope"] == "all"
        assert resolved["device"] == "gpu"
        assert resolved["decoding_order"] == ["ar", "arbitrary"]
        assert resolved["seed_budget"] == 10
        assert "custom_axis" not in resolved
        assert coverage_info["partial_coverage"] is True
        assert set(coverage_info["runs_with_regime"]) == {"prod_run_1", "prod_run_2"}  # type: ignore[arg-type]
        assert coverage_info["runs_without_regime"] == ["prod_no_regime"]
    finally:
        db.close()


def test_attest_parity_and_confound_check_enforce_regime_and_ambiguous_prefix(
    tmp_path: Path,
) -> None:
    t0 = datetime.now(UTC) + timedelta(minutes=1)
    runs = [
        _make_run(
            run_id="prod_001",
            timestamp=t0 + timedelta(minutes=1),
            outcome="pass",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="parity_narrow_1234",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": False, "scored_scope": "designable_only"}},
        ),
        _make_run(
            run_id="parity_wide_1234",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="ambig_prefix_a",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="ambig_prefix_b",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="lit_100%_exact",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="lit_100abc_exact",
            timestamp=t0 + timedelta(minutes=2),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": False}},
        ),
    ]
    cat = _setup_warm_catalog(tmp_path, runs)
    ws = tmp_path / "ws"
    ws.mkdir()
    claim_path = ws / "study.claim.toml"
    claim_path.write_text(
        _make_claim_toml(
            parity_run_id="",
            reference_regime_toml="[confounds.reference_parity.regime]\nmultichain = true\n",
        )
    )

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, name="camp_regime", project_slug="proj", mode="confirmation")
        add_run_to_campaign(db, camp.id, "prod_001")
        register_claim(claim_path, camp.id, db, ws)

        # F4 attest_parity fails closed on regime mismatch
        with pytest.raises(ValueError, match=r"regime mismatch \(scope-differs\)"):
            attest_parity(camp.id, "parity_narrow_1234", db, ws, catalog_dir=cat)

        # Ambiguous prefix fails closed in attest_parity
        with pytest.raises(ValueError, match=r"(?i)ambiguous"):
            attest_parity(camp.id, "ambig_prefix", db, ws, catalog_dir=cat)

        # Literal % in run_id must NOT wildcard-match lit_100abc_exact
        attest_parity(camp.id, "lit_100%_exact", db, ws, catalog_dir=cat)

        # Reset parity_run_id to "" and re-attest compatible run parity_wide_1234
        claim_path.write_text(
            _make_claim_toml(
                parity_run_id="",
                reference_regime_toml="[confounds.reference_parity.regime]\nmultichain = true\n",
            )
        )
        register_claim(claim_path, camp.id, db, ws, force=True)
        attest_parity(camp.id, "parity_wide_1234", db, ws, catalog_dir=cat)

        # F2 parity_confound_check on narrow parity_run_id downgrades to uncontrolled + scope-differs
        claim_path.write_text(
            _make_claim_toml(
                parity_run_id="parity_narrow_1234",
                reference_regime_toml="[confounds.reference_parity.regime]\nmultichain = true\n",
            )
        )
        register_claim(claim_path, camp.id, db, ws, force=True)
        check_bad = parity_confound_check(claim_path, db=db, campaign_id=camp.id)["confounds"][0]
        assert check_bad["status"] == "uncontrolled"
        assert check_bad["regime_status"] == "scope-differs"
        assert check_bad["regime_mismatches"]

        # Update claim to wide parity_run_id and re-register
        claim_path.write_text(
            _make_claim_toml(
                parity_run_id="parity_wide_1234",
                reference_regime_toml="[confounds.reference_parity.regime]\nmultichain = true\n",
            )
        )
        register_claim(claim_path, camp.id, db, ws, force=True)
        check_ok = parity_confound_check(claim_path, db=db, campaign_id=camp.id)["confounds"][0]
        assert check_ok["status"] == "controlled"
        assert check_ok["regime_status"] == "compatible"
        assert check_ok["regime_mismatches"] == []
    finally:
        db.close()


def test_validate_claim_regime_without_parity_run_id_and_explicit_campaign_id(
    tmp_path: Path,
) -> None:
    t0 = datetime.now(UTC) + timedelta(minutes=1)
    runs = [
        _make_run(
            run_id="p_wide",
            timestamp=t0 + timedelta(minutes=1),
            outcome="pass",
            parity_run_type="literature_parity",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
        _make_run(
            run_id="c1_prod",
            timestamp=t0 + timedelta(minutes=1),
            outcome="pass",
            metadata={"parity_regime": {"device": "h200", "scored_scope": "designable_only"}},
        ),
        _make_run(
            run_id="c2_prod",
            timestamp=t0 + timedelta(minutes=1),
            outcome="pass",
            metadata={"parity_regime": {"multichain": True, "scored_scope": "all"}},
        ),
    ]
    cat = _setup_warm_catalog(tmp_path, runs)
    ws = tmp_path / "ws2"
    ws.mkdir()

    # Empty parity_run_id still validates [confounds.reference_parity.regime] shape.
    bad_claim_path = ws / "bad_regime.claim.toml"
    bad_claim_path.write_text(
        _make_claim_toml(
            parity_run_id="",
            reference_regime_toml='[confounds.reference_parity.regime]\nscored_scope = "bad"\n',
        )
    )
    bad_res = validate_claim(parse_claim(bad_claim_path), workspace_root=ws)
    assert bad_res.ok is False
    assert any("scored_scope" in str(e.message) or "scored_scope" in str(e.field) for e in bad_res.errors)

    # Disambiguate two campaigns sharing the same claim_path via explicit campaign_id.
    shared_claim = ws / "shared.claim.toml"
    shared_claim.write_text(
        _make_claim_toml(
            parity_run_id="p_wide",
            reference_regime_toml='[confounds.reference_parity.regime]\nscored_scope = "all"\n',
        )
    )

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp_a = create_campaign(db, name="camp_a", project_slug="proj", mode="confirmation")
        camp_b = create_campaign(db, name="camp_b", project_slug="proj", mode="confirmation")
        add_run_to_campaign(db, camp_a.id, "c1_prod")
        add_run_to_campaign(db, camp_b.id, "c2_prod")
        register_claim(shared_claim, camp_a.id, db, ws)
        register_claim(shared_claim, camp_b.id, db, ws)

        # camp_a requires device="h200" (missing from p_wide) -> fails
        res_a = validate_claim(
            parse_claim(shared_claim),
            db=db,
            workspace_root=ws,
            catalog_dir=cat,
            campaign_id=camp_a.id,
        )
        assert res_a.ok is False

        # camp_b matches p_wide -> passes
        res_b = validate_claim(
            parse_claim(shared_claim),
            db=db,
            workspace_root=ws,
            catalog_dir=cat,
            campaign_id=camp_b.id,
        )
        assert res_b.ok is True
    finally:
        db.close()
