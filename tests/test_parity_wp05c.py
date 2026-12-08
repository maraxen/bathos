"""Comprehensive WP05c tests: A102, G10, G11, G12, G23, G25, corpus verdicts, precision_amplification."""

from __future__ import annotations

import hashlib
import math
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.parity.axes import ACTIVE_G_CODES, RING3_WAVE2_ACTIVE_G_CODES
from bathos.parity.compared_call import compared_call
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import (
    clopper_pearson_ci,
    write_negative_control_evidence,
)
from bathos.parity.judgement import append_judgement
from bathos.parity.npy_stdlib import StringArray
from bathos.parity.report import build_parity_report
from bathos.parity.schema import ParityValidationError, compute_cell_id
from bathos.parity.sealed_dump_writer import sealed_dump_arm, write_sealed_dump
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import (
    SCAFFOLD_USE_JUDGEMENT,
    install_declare_seed,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_default_test_registry

_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-runner-independent",
    "model": "claude-model-x",
    "session_id": "sess-wp05c-nc",
    "dispatch_id": "dsp_0000000000000002",
    "agent_id": "agt-wp05c-nc",
}
_ACTOR_SAME_AS_SCAFFOLD: dict[str, Any] = {
    "kind": "agent",
    "name": "specification-specialist",
    "model": "claude-model-x",
    "session_id": "sess-1",
    "dispatch_id": "dsp_a1b2c3d4e5f60001",
    "agent_id": "agt-1",
}
_REF_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"


def _init_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "impl.py").write_text("def run(x):\n    return x\n", encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml", "impl.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"], c["use_id"], c["knob_setting"], c["axis_value"], c["data_tier"], c["pairing"]
    )


def _matching_calls(
    ours_arrays: dict[str, Any],
    ref_arrays: dict[str, Any] | None = None,
    *,
    store: Path,
    run_id: str,
    package: str = "aminx",
) -> list[dict[str, Any]]:
    from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files

    rows = [{"module": package, "sha256": "a" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, [package])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )

    def _entry_ours(x: Any) -> Any:
        return x

    def _entry_ref(x: Any) -> Any:
        return x

    records: list[dict[str, Any]] = []
    with compared_call(side="ours", frameworks=["none"]) as cc_o:
        arg_o = next(iter(ours_arrays.values())) if len(ours_arrays) == 1 else ours_arrays
        cc_o.call(_entry_ours, arg_o)
    rec_o = dict(cc_o.records[0])
    rec_o["code_key"] = {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": package,
    }
    records.append(rec_o)

    if ref_arrays is not None:
        with compared_call(side="reference", frameworks=["none"]) as cc_r:
            arg_r = next(iter(ref_arrays.values())) if len(ref_arrays) == 1 else ref_arrays
            cc_r.call(_entry_ref, arg_r)
        records.append(dict(cc_r.records[0]))
    return records


def _write_terminal_run(
    cat: Path,
    decl_path: Path,
    run_id: str,
    *,
    timestamp: datetime | None = None,
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    ts = timestamp or (datetime.now(UTC) + timedelta(minutes=1))
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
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
            timestamp=ts,
        ),
        cat,
    )


def _seed_passing_nc(
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    use_id: str,
    *,
    nc_run_id: str = "run-nc-1",
    ours_arr: Any | None = None,
    ref_arr: Any | None = None,
    actor: dict[str, Any] | None = None,
    defect_location: str = "implementation",
    per_input: dict[str, Any] | None = None,
) -> None:
    _write_terminal_run(cat, decl_path, nc_run_id, timestamp=datetime.now(UTC) + timedelta(minutes=2))
    if per_input is None:
        o_arr = ours_arr if ours_arr is not None else np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        r_arr = ref_arr if ref_arr is not None else np.array([10.0, 20.0, 30.0, 40.0], dtype=np.float32)
        calls = _matching_calls({"scores": o_arr}, {"scores": r_arr}, store=store, run_id=nc_run_id)
        write_negative_control_evidence(
            store=store,
            record_id=record_id,
            use_id=use_id,
            run_id=nc_run_id,
            actor=actor or _ACTOR_NC,
            ours_arrays={"scores": o_arr},
            reference_arrays={"scores": r_arr},
            compared_calls=calls,
            n_crashed=0,
            defect_location=defect_location,
        )
    else:
        write_negative_control_evidence(
            store=store,
            record_id=record_id,
            use_id=use_id,
            run_id=nc_run_id,
            actor=actor or _ACTOR_NC,
            per_input=per_input,
            n_crashed=0,
            defect_location=defect_location,
        )


def _make_base_upstream_decl(
    repo: Path,
    _store: Path,
    *,
    record_id: str,
    extra_toml: str = "",
    use_override: str | None = None,
    tol_override: str | None = None,
    cell_override: str | None = None,
) -> Path:
    raw = without_declared_frameworks(
        render_test_declaration(record_id, impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            f'identity = {{ repo = "https://bathos-tests.invalid/u", commit = "{_REF_COMMIT}" }}',
        )
    )
    raw = raw.replace('data_tier = "production_shape"', 'data_tier = "toy"')
    raw = raw.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
    if use_override is not None:
        start = raw.index("[[use]]")
        end = raw.index("[[tolerance]]")
        raw = raw[:start] + use_override.rstrip() + "\n\n" + raw[end:]
    if tol_override is not None:
        start = raw.index("[[tolerance]]")
        end = raw.index("[[cell_plan]]")
        raw = raw[:start] + (tol_override.rstrip() + "\n\n" if tol_override else "") + raw[end:]
    if cell_override is not None:
        start = raw.index("[[cell_plan]]")
        end = raw.index("[environment]")
        raw = raw[:start] + cell_override.rstrip() + "\n\n" + raw[end:]
    if extra_toml:
        raw = raw + "\n" + extra_toml
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    return decl_path


def _sample_decision_sign(arr: Any) -> Any:
    a = np.asarray(arr)
    return tuple(bool(x > 0.0) for x in a.ravel().tolist())


def _sample_decision_str_prefix(arr: Any) -> Any:
    if isinstance(arr, StringArray):
        return tuple(s[:1] for s in arr.to_list())
    return tuple(str(x)[:1] for x in np.asarray(arr).ravel().tolist())


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


# ---------------------------------------------------------------------------
# A102: Pure-Python Exact Clopper-Pearson Binomial CI
# ---------------------------------------------------------------------------


class TestA102ClopperPearson:
    def test_exact_values_and_no_scipy_imported(self) -> None:
        had_scipy = "scipy" in sys.modules
        lo_196, hi_196 = clopper_pearson_ci(196, 200, alpha=0.05)
        assert lo_196 == pytest.approx(0.94958639, abs=1e-5)
        assert hi_196 == pytest.approx(0.99452443, abs=1e-5)
        assert lo_196 >= 0.94
        assert lo_196 < 0.95

        lo_190, hi_190 = clopper_pearson_ci(190, 200, alpha=0.05)
        assert lo_190 == pytest.approx(0.90997246, abs=1e-5)
        assert hi_190 == pytest.approx(0.97576583, abs=1e-5)
        assert hi_190 < 0.99

        if not had_scipy:
            assert "scipy" not in sys.modules

    def test_boundaries_and_matches_direct_binomial_sum(self) -> None:
        assert clopper_pearson_ci(0, 10, alpha=0.05)[0] == 0.0
        assert clopper_pearson_ci(10, 10, alpha=0.05)[1] == 1.0
        lo, hi = clopper_pearson_ci(1, 1, alpha=0.05)
        assert lo == pytest.approx(0.025, abs=1e-12)
        assert hi == 1.0

        # Cross-check against direct log-pmf binomial tail summation
        k, n, alpha = 17, 25, 0.01
        lo2, hi2 = clopper_pearson_ci(k, n, alpha=alpha)
        upper_tail = sum(
            math.exp(
                math.lgamma(n + 1)
                - math.lgamma(i + 1)
                - math.lgamma(n - i + 1)
                + i * math.log(lo2)
                + (n - i) * math.log1p(-lo2)
            )
            for i in range(k, n + 1)
        )
        lower_tail = sum(
            math.exp(
                math.lgamma(n + 1)
                - math.lgamma(i + 1)
                - math.lgamma(n - i + 1)
                + i * math.log(hi2)
                + (n - i) * math.log1p(-hi2)
            )
            for i in range(0, k + 1)
        )
        assert upper_tail == pytest.approx(alpha / 2.0, abs=1e-10)
        assert lower_tail == pytest.approx(alpha / 2.0, abs=1e-10)

    def test_invalid_inputs_rejected(self) -> None:
        for bad in ((-1, 10, 0.05), (11, 10, 0.05), (0, 0, 0.05), (5, 10, 0.0), (5, 10, 1.0), (5, 10, float("nan"))):
            with pytest.raises((ValueError, ParityValidationError)):
                clopper_pearson_ci(*bad)


# ---------------------------------------------------------------------------
# Gate count activation check
# ---------------------------------------------------------------------------


def test_ring3_wave2_active_g_codes_count() -> None:
    assert {"G10", "G11", "G12", "G23", "G25"} <= RING3_WAVE2_ACTIVE_G_CODES
    assert ACTIVE_G_CODES == RING3_WAVE2_ACTIVE_G_CODES
    assert len(ACTIVE_G_CODES) == 18


# ---------------------------------------------------------------------------
# G10 & Carry-Forward Numeric Guards
# ---------------------------------------------------------------------------


class TestG10KindChecksAndNCs:
    def test_nc_spearman_on_behavioural_is_validation_error(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        use_toml = (
            "[[use]]\n"
            'id = "score-main"\n'
            'purpose = "rank check"\n'
            'output_type = "scores"\n'
            'quantity = "scores"\n'
            'parity_kind = "behavioural"\n'
            'decision_function = "tests.test_parity_wp05c:_sample_decision_sign"\n'
            "threshold = 0.9\n"
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "spearman", impl = "bathos.parity.metrics:compare_spearman" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        decl_path = _make_base_upstream_decl(
            repo,
            store,
            record_id="g10-spear-beh-v1",
            use_override=use_toml,
            tol_override="",
            cell_override=(
                "[[cell_plan]]\n"
                'use_id = "score-main"\n'
                'component_id = "model"\n'
                "knob_setting = {}\n"
                'axis_value = "a"\n'
                'data_tier = "toy"\n'
                'pairing = "fixture"\n'
                'pooling_rule = "all_runs"\n'
            ),
        )
        with pytest.raises(ParityValidationError, match="G10_CORRELATION_REQUIRES_ASSOCIATION"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_nc_bitwise_result_on_within_tolerance_cell_passes(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        decl_path = _make_base_upstream_decl(repo, store, record_id="g10-bw-tol-v1")
        declare_parity_record(decl_path, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        _write_terminal_run(cat, decl_path, "r-bw")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g10-bw-tol-v1",
            cell_id=cid,
            run_id="r-bw",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr.copy()},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id="r-bw"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, decl_path, "g10-bw-tol-v1", "score-main")
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        cell = graded.result["cells"][0]
        assert cell["verdict"] == "pass"
        assert cell["achieved_kinds"] == ["bitwise", "within_tolerance"]
        assert graded.result["clauses"][0]["axes"]["assurance"]["pending_count"] == 6

    def test_nc_association_identical_fail_all_tied_and_holm_ten_cells(self, tmp_path: Path) -> None:
        # 1. Identical non-constant outputs -> pass; all-tied -> inconclusive(statistic_undefined); below threshold -> fail
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        use_toml = (
            "[[use]]\n"
            'id = "assoc-u"\n'
            'purpose = "rank agreement"\n'
            'output_type = "scores"\n'
            'quantity = "scores"\n'
            'parity_kind = "association"\n'
            'pairing_unit = "items"\n'
            "min_n = 5\n"
            'interval = "fisher_z"\n'
            "threshold = 0.8\n"
            'multiplicity = "none"\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "spearman", impl = "bathos.parity.metrics:compare_spearman" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        cells_toml = "\n".join(
            [
                "[[cell_plan]]\n"
                'use_id = "assoc-u"\ncomponent_id = "model"\n'
                f'knob_setting = {{ case = "{label}" }}\naxis_value = "{label}"\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
                for label in ("identical", "tied", "below")
            ]
        )
        decl_path = _make_base_upstream_decl(
            repo,
            store,
            record_id="g10-assoc-v1",
            use_override=use_toml,
            tol_override="",
            cell_override=cells_toml,
        )
        declare_parity_record(decl_path, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        env_sha = complete_reference_env_blob(store)

        x_id = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dtype=np.float32)
        x_tied = np.array([3.0, 3.0, 3.0, 3.0, 3.0, 3.0], dtype=np.float32)
        y_tied = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dtype=np.float32)
        x_neg = np.array([6.0, 5.0, 4.0, 3.0, 2.0, 1.0], dtype=np.float32)
        y_neg = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dtype=np.float32)

        for idx, (rid, oa, ra) in enumerate(
            [("r-id", x_id, x_id), ("r-tied", x_tied, y_tied), ("r-neg", x_neg, y_neg)]
        ):
            _write_terminal_run(cat, decl_path, rid)
            write_cell_evidence(
                store=store,
                record_id="g10-assoc-v1",
                cell_id=_cell_id(decl, idx),
                run_id=rid,
                ours_arrays={"scores": oa},
                reference_arrays={"scores": ra},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=_matching_calls({"scores": oa}, {"scores": ra}, store=store, run_id=rid),
                witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
                ref_env_blob_sha256=env_sha,
            )
        _seed_passing_nc(
            store,
            cat,
            decl_path,
            "g10-assoc-v1",
            "assoc-u",
            ours_arr=x_neg,
            ref_arr=y_neg,
        )
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        by_axis = {c["axis_value"]: c for c in graded.result["cells"]}
        assert by_axis["identical"]["verdict"] == "pass"
        assert by_axis["identical"]["achieved_kinds"] == ["association"]
        assert by_axis["tied"]["verdict"] == "inconclusive"
        assert "statistic_undefined" in by_axis["tied"]["flags"]
        assert by_axis["below"]["verdict"] == "fail"
        assert "kind_shortfall" in by_axis["below"]["flags"]

        # 2. Ten association cells with multiplicity="holm": marginal unadjusted interval becomes inconclusive
        # at its Holm-adjusted level (8 strong, 1 marginal that passes at 0.05 but fails at 0.025, 1 failing).
        use_holm = use_toml.replace('multiplicity = "none"', 'multiplicity = "holm"').replace(
            "threshold = 0.8", "threshold = 0.5"
        )
        cells_10 = "\n".join(
            [
                "[[cell_plan]]\n"
                'use_id = "assoc-u"\ncomponent_id = "model"\n'
                f'knob_setting = {{ idx = {i} }}\naxis_value = "c{i}"\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
                for i in range(10)
            ]
        )
        repo2 = tmp_path / "repo2"
        _init_repo(repo2)
        store2 = tmp_path / "store2"
        cat2 = tmp_path / "cat2"
        init_catalog(cat2)
        decl_path2 = _make_base_upstream_decl(
            repo2,
            store2,
            record_id="g10-holm10-v1",
            use_override=use_holm,
            tol_override="",
            cell_override=cells_10,
        )
        declare_parity_record(decl_path2, parity_store=store2)
        seed_default_test_registry(store2)
        decl2 = tomllib.loads(decl_path2.read_text(encoding="utf-8"))
        env_sha2 = complete_reference_env_blob(store2)

        # Build deterministic arrays:
        # - 8 strong cells (r ~ 0.99, n=40 -> p << 0.005)
        # - 1 marginal cell (r ~ 0.72, n=25 -> 95% CI_low > 0.5, 97.5% CI_low < 0.5!)
        # - 1 weak/failing cell (r < 0.0)
        rng = np.random.default_rng(7)
        x_s = np.linspace(0.0, 10.0, 40, dtype=np.float32)
        y_s = x_s + 0.05 * rng.normal(size=40).astype(np.float32)

        # Find exact marginal pair with n=25 where unadjusted 0.05 passes threshold=0.5, Holm 0.025 inconclusive
        from bathos.parity.metrics import compare_pearson

        x_m = np.linspace(0.0, 1.0, 25, dtype=np.float32)
        # Construct y_m with Pearson r around 0.75 (n=25: atanh(0.75)=0.973, se=1/sqrt(22)=0.2132;
        # z_0.025*se=0.418 -> atanh(lo)=0.555 -> lo=0.504 > 0.5!
        # z_0.0125*se=2.2414*0.2132=0.478 -> atanh(lo)=0.495 -> lo=0.458 < 0.5!)
        x_m0 = x_m - np.mean(x_m)
        x_m0 = x_m0 / np.linalg.norm(x_m0)
        orth = rng.normal(size=25).astype(np.float64)
        orth = orth - np.dot(orth, x_m0) * x_m0
        orth = orth / np.linalg.norm(orth)
        r_target = 0.75
        y_m = (r_target * x_m0 + math.sqrt(1.0 - r_target**2) * orth).astype(np.float32)
        x_m = x_m0.astype(np.float32)
        unadj = compare_pearson(x_m, y_m, alpha=0.05, threshold=0.5)
        assert unadj.ci_low is not None and unadj.ci_low >= 0.5

        use_holm_p = use_holm.replace("spearman", "pearson")
        decl_path2 = _make_base_upstream_decl(
            repo2,
            store2,
            record_id="g10-holm10-v1",
            use_override=use_holm_p,
            tol_override="",
            cell_override=cells_10,
        )
        declare_parity_record(decl_path2, parity_store=store2)
        decl2 = tomllib.loads(decl_path2.read_text(encoding="utf-8"))

        for i in range(10):
            rid = f"rh-{i}"
            if i < 8:
                oa, ra = x_s, y_s
            elif i == 8:
                oa, ra = x_m, y_m
            else:
                oa, ra = x_s, -x_s
            _write_terminal_run(cat2, decl_path2, rid)
            write_cell_evidence(
                store=store2,
                record_id="g10-holm10-v1",
                cell_id=_cell_id(decl2, i),
                run_id=rid,
                ours_arrays={"scores": oa},
                reference_arrays={"scores": ra},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=_matching_calls({"scores": oa}, {"scores": ra}, store=store2, run_id=rid),
                witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
                ref_env_blob_sha256=env_sha2,
            )
        _seed_passing_nc(store2, cat2, decl_path2, "g10-holm10-v1", "assoc-u", ours_arr=x_s, ref_arr=-x_s)
        g_holm = grade_parity_record(decl_path2, parity_store=store2, catalog_dir=cat2, track_run=False)
        by_ax2 = {c["axis_value"]: c for c in g_holm.result["cells"]}
        assert by_ax2["c0"]["verdict"] == "pass"
        assert by_ax2["c8"]["verdict"] == "inconclusive"
        assert by_ax2["c8"]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)
        assert by_ax2["c9"]["verdict"] == "fail"

    def test_nc_distributional_three_way_and_mde(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        use_toml = (
            "[[use]]\n"
            'id = "dist-u"\n'
            'purpose = "distributional equivalence"\n'
            'output_type = "samples"\n'
            'quantity = "samples"\n'
            'parity_kind = "distributional"\n'
            "delta = 0.2\n"
            'independent_unit = "sample"\n'
            'procedure = "ci_within_margin"\n'
            "alpha = 0.05\n"
            'multiplicity = "none"\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "ci_within_margin", impl = "bathos.parity.metrics:compare_ci_within_margin" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        cells_toml = "\n".join(
            [
                "[[cell_plan]]\n"
                'use_id = "dist-u"\ncomponent_id = "model"\n'
                f'knob_setting = {{ case = "{lbl}" }}\naxis_value = "{lbl}"\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
                for lbl in ("pass", "outside_big_mde", "straddle")
            ]
        )
        decl_path = _make_base_upstream_decl(
            repo,
            store,
            record_id="g10-dist-v1",
            use_override=use_toml,
            tol_override="",
            cell_override=cells_toml,
        )
        declare_parity_record(decl_path, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        env_sha = complete_reference_env_blob(store)

        rng = np.random.default_rng(11)
        pass_o = rng.normal(0.0, 0.1, size=200).astype(np.float32)
        pass_r = rng.normal(0.0, 0.1, size=200).astype(np.float32)
        # Wholly outside margin [-0.2, 0.2], with huge variance (MDE > 0.2): MUST still FAIL!
        out_o = np.array([1.0, 5.0, 9.0, 13.0, 17.0], dtype=np.float32)
        out_r = np.array([-10.0, -6.0, -2.0, -8.0, -12.0], dtype=np.float32)
        # Straddling margin [-0.2, 0.2]
        str_o = np.array([0.1, 0.2, 0.3, 0.15, 0.25, 0.1, 0.2, 0.3, 0.15, 0.25], dtype=np.float32)
        str_r = np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32)

        for idx, (rid, oa, ra) in enumerate(
            [("rd-pass", pass_o, pass_r), ("rd-out", out_o, out_r), ("rd-str", str_o, str_r)]
        ):
            _write_terminal_run(cat, decl_path, rid)
            write_cell_evidence(
                store=store,
                record_id="g10-dist-v1",
                cell_id=_cell_id(decl, idx),
                run_id=rid,
                ours_arrays={"samples": oa},
                reference_arrays={"samples": ra},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=_matching_calls({"samples": oa}, {"samples": ra}, store=store, run_id=rid),
                witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
                ref_env_blob_sha256=env_sha,
            )
        _seed_passing_nc(store, cat, decl_path, "g10-dist-v1", "dist-u", ours_arr=out_o, ref_arr=out_r)
        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        by_ax = {c["axis_value"]: c for c in graded.result["cells"]}
        assert by_ax["pass"]["verdict"] == "pass"
        assert by_ax["pass"]["achieved_kinds"] == ["distributional"]
        assert by_ax["outside_big_mde"]["verdict"] == "fail"
        assert by_ax["outside_big_mde"]["metric_values"]["mde"] > 0.2
        assert by_ax["straddle"]["verdict"] == "inconclusive"

    def test_nc_fallback_declared_after_results_rejected(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        decl_path = _make_base_upstream_decl(repo, store, record_id="g10-late-fb-v1")
        declare_parity_record(decl_path, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        arr = np.array([1.0, 2.0], dtype=np.float32)
        _write_terminal_run(cat, decl_path, "r-before", timestamp=datetime.now(UTC) + timedelta(seconds=10))
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g10-late-fb-v1",
            cell_id=cid,
            run_id="r-before",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id="r-before"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        # Amend after results adding an incompatibility fallback_use -> G10 validation error
        from bathos.parity.amend import amend_parity_record

        append_judgement(
            store,
            {
                "id": "jdg_abcd000000000001",
                "step": "amend",
                "subject": "record:g10-late-fb-v1",
                "choice": "add fallback after results",
                "rationale": "trying late fallback",
                "alternatives": [{"option": "keep", "why_set_aside": "test"}],
                "observed": ["obs_1"],
                "evidence": [{"observation_id": "obs_1", "bears_on": ["cell:0"]}],
                "why_original_wrong": "test",
                "actor": _ACTOR_NC,
                "created_at": "2026-11-30T10:00:00+00:00",
            },
        )
        fb_toml = (
            '\nincompatibility = { class = "float_precision", evidence = "r-before", '
            'fallback_use = { id = "fb", purpose = "fb", output_type = "scores", quantity = "s", '
            'parity_kind = "distributional", delta = 0.5, independent_unit = "s", '
            'procedure = "ci_within_margin", alpha = 0.05, multiplicity = "none", '
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}", '
            'metric = { id = "ci_within_margin", impl = "bathos.parity.metrics:compare_ci_within_margin" }, '
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }, '
            'precedent = { followed = [], departure_reason = "fb" } } }\n'
        )
        txt = decl_path.read_text(encoding="utf-8")
        decl_path.write_text(txt.replace("[environment]", fb_toml + "\n[environment]"), encoding="utf-8")
        amend_parity_record(
            decl_path,
            judgement_id="jdg_abcd000000000001",
            parity_store=store,
            catalog_dir=cat,
        )
        with pytest.raises(ParityValidationError, match="G10_FALLBACK_AFTER_RESULTS"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    def test_nc_nan_inf_numeric_guards_and_non_float_dtypes(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)

        # NaN delta / threshold rejected at validation
        for bad_line in ("delta = nan", "delta = inf"):
            use_toml = (
                "[[use]]\n"
                'id = "d-nan"\n'
                'purpose = "p"\noutput_type = "scores"\nquantity = "s"\n'
                'parity_kind = "distributional"\n'
                f"{bad_line}\n"
                'independent_unit = "s"\nprocedure = "ci_within_margin"\nalpha = 0.05\nmultiplicity = "none"\n'
                f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
                'metric = { id = "ci_within_margin", impl = "bathos.parity.metrics:compare_ci_within_margin" }\n'
                'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
                'precedent = { followed = [], departure_reason = "first" }\n'
            )
            dpath = _make_base_upstream_decl(
                repo, store, record_id="g10-nan-delta-v1", use_override=use_toml, tol_override=""
            )
            with pytest.raises(ParityValidationError):
                grade_parity_record(dpath, parity_store=store, catalog_dir=cat, track_run=False)

        # String array under within_tolerance -> validation error
        decl_str = _make_base_upstream_decl(repo, store, record_id="g10-str-tol-v1")
        declare_parity_record(decl_str, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(decl_str.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        s_arr = StringArray.from_sequence(["A", "B"])
        _write_terminal_run(cat, decl_str, "r-str")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g10-str-tol-v1",
            cell_id=cid,
            run_id="r-str",
            ours_arrays={"scores": s_arr},
            reference_arrays={"scores": s_arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": s_arr}, {"scores": s_arr}, store=store, run_id="r-str"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
            grade_parity_record(decl_str, parity_store=store, catalog_dir=cat, track_run=False)


# ---------------------------------------------------------------------------
# Corpus Cells (§3.4 + WP59) & T1 Tolerated Failing Inputs
# ---------------------------------------------------------------------------


class TestWP05cCorpusCells:
    def _build_corpus_case(
        self,
        tmp_path: Path,
        name: str,
        *,
        parity_kind: str,
        n_total: int,
        n_agree: int,
        min_n: int = 1,
        threshold: float = 1.0,
        multiplicity: str | None = None,
        drop_missing_count: int = 0,
        n_cells: int = 1,
        shared_first_input: bool = False,
        second_cell_deviation: bool = False,
    ) -> tuple[Path, Path, Path]:
        repo = tmp_path / f"repo_{name}"
        _init_repo(repo)
        store = tmp_path / f"store_{name}"
        cat = tmp_path / f"cat_{name}"
        init_catalog(cat)
        store_obj = ParityStore(store)

        inputs_a = sorted([hashlib.sha256(f"{name}-a-{i}".encode()).hexdigest() for i in range(n_total)])
        csha_a = store_corpus_list(store_obj, inputs_a)
        if n_cells > 1:
            if shared_first_input:
                inputs_list = [sorted(inputs_a)]
                for ci in range(1, n_cells):
                    others = [hashlib.sha256(f"{name}-c{ci}-{j}".encode()).hexdigest() for j in range(1, n_total)]
                    inputs_list.append(sorted([inputs_a[0], *others]))
            else:
                inputs_list = [sorted(inputs_a)]
                for ci in range(1, n_cells):
                    inputs_list.append(
                        sorted([hashlib.sha256(f"{name}-c{ci}-{j}".encode()).hexdigest() for j in range(n_total)])
                    )
            csha_list = [store_corpus_list(store_obj, lst) for lst in inputs_list]
        else:
            inputs_list = [sorted(inputs_a)]
            csha_list = [csha_a]

        mult_line = f'multiplicity = "{multiplicity}"\n' if multiplicity is not None else ""
        if parity_kind == "behavioural":
            use_toml = (
                "[[use]]\n"
                'id = "u-corp"\n'
                'purpose = "corpus decision"\n'
                'output_type = "scores"\nquantity = "decisions"\n'
                'parity_kind = "behavioural"\n'
                'decision_function = "tests.test_parity_wp05c:_sample_decision_sign"\n'
                f"threshold = {threshold}\n"
                f"min_n = {min_n}\n"
                'interval = "clopper_pearson"\n'
                f"{mult_line}"
                f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
                'metric = { id = "decision_rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
                'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
                'precedent = { followed = [], departure_reason = "first" }\n'
            )
            tol_override = ""
            tol_id_line = ""
        else:
            use_toml = (
                "[[use]]\n"
                'id = "u-corp"\n'
                'purpose = "corpus exact/tol"\n'
                'output_type = "scores"\nquantity = "scores"\n'
                f'parity_kind = "{parity_kind}"\n'
                f"min_n = {min_n}\n"
                f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
                'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:compare_within_tolerance" }\n'
                'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
                'precedent = { followed = [], departure_reason = "first" }\n'
            )
            tol_override = None
            tol_id_line = 'tolerance_id = "f32-owner"\n'

        cells_parts: list[str] = []
        for ci, csha in enumerate(csha_list):
            dev_line = ""
            if ci == 1 and second_cell_deviation:
                dev_line = 'discrepancy_id = "D-01"\n'
            cells_parts.append(
                "[[cell_plan]]\n"
                'use_id = "u-corp"\ncomponent_id = "model"\n'
                f"knob_setting = {{ cell = {ci} }}\n"
                f'axis_value = "cell_{ci}"\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "per_input"\n'
                f'corpus_sha256 = "{csha}"\n'
                f"{tol_id_line}"
                f"{dev_line}"
            )
        extra_toml = ""
        if tol_override is None:
            # ensure tolerance applies_to covers model
            pass
        if second_cell_deviation:
            disc_path = repo / "demo.discrepancies.bth.toml"
            disc_path.write_text(
                '[[discrepancy]]\nid = "D-01"\nkind = "code_defect"\nwe_follow = "ours"\n'
                'reason = "known defect"\n'
                '[discrepancy.effect]\nmeasured = true\n',
                encoding="utf-8",
            )
        decl_path = _make_base_upstream_decl(
            repo,
            store,
            record_id=f"corp-{name}-v1",
            use_override=use_toml,
            tol_override=tol_override,
            cell_override="\n".join(cells_parts),
            extra_toml=extra_toml,
        )
        # If shared_first_input, declare directly into store (bypassing declare disjointness check so grader catches it!)
        if shared_first_input:
            raw_b = decl_path.read_bytes()
            sha = store_obj.put_bytes(raw_b)
            from bathos.parity.declare import load_parsed_declaration
            from bathos.parity.ledger import (
                append_declaration_once,
                pair_identity_key,
                pair_key_string,
            )
            from bathos.parity.store import atomic_write_json
            from tests._parity_judgements import seed_scaffold_judgements

            _, parsed = load_parsed_declaration(decl_path)
            decl_dir = store / "declarations" / f"corp-{name}-v1"
            decl_dir.mkdir(parents=True, exist_ok=True)
            meta = {"declaration_sha256": sha, "head_commit": "0" * 40}
            atomic_write_json(decl_dir / "first.json", meta)
            atomic_write_json(decl_dir / f"{sha}.json", meta)
            append_declaration_once(
                store,
                record_id=f"corp-{name}-v1",
                declaration_sha256=sha,
                pair_key=pair_key_string(pair_identity_key(parsed)),
                payload=meta,
                store=store_obj,
            )
            seed_scaffold_judgements(store)
            seed_default_test_registry(store)
        else:
            declare_parity_record(decl_path, parity_store=store)
            seed_default_test_registry(store)

        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        env_sha = complete_reference_env_blob(store)

        for ci, inp_list in enumerate(inputs_list):
            rid = f"r-{name}-{ci}"
            _write_terminal_run(cat, decl_path, rid)
            per_input: dict[str, Any] = {}
            calls: list[dict[str, Any]] = []
            # drop_missing_count failing inputs omitted from per_input
            present_count = len(inp_list) - drop_missing_count
            for idx_i, inp_sha in enumerate(inp_list[:present_count]):
                agrees = idx_i < n_agree
                oa = np.array([1.0, 2.0], dtype=np.float32)
                ra = np.array([1.0, 2.0], dtype=np.float32) if agrees else np.array([-1.0, -2.0], dtype=np.float32)
                per_input[inp_sha] = {
                    "ours": {"status": "accepted", "arrays": {"scores": oa}},
                    "reference": {"status": "accepted", "arrays": {"scores": ra}},
                }
            # Matching compared_calls per side covering all stored arrays
            def _eo(x: Any) -> Any:
                return x

            def _er(x: Any) -> Any:
                return x

            from bathos.parity.exit_shim import (
                MERGED_SCHEMA,
                file_hash_code_keys,
                store_loaded_files,
            )

            rows = [{"module": "aminx", "sha256": "a" * 64}]
            store_loaded_files(
                run_id=rid,
                merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
                cwd=store,
                environ={"BTH_PARITY_STORE": str(store)},
            )
            for inp_sha, side_map in per_input.items():
                with compared_call(side="ours", frameworks=["none"]) as cco:
                    cco.call(_eo, side_map["ours"]["arrays"]["scores"])
                ro = dict(cco.records[0])
                ro["input_sha256"] = inp_sha
                ro["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
                calls.append(ro)
                with compared_call(side="reference", frameworks=["none"]) as ccr:
                    ccr.call(_er, side_map["reference"]["arrays"]["scores"])
                rr = dict(ccr.records[0])
                rr["input_sha256"] = inp_sha
                calls.append(rr)

            write_cell_evidence(
                store=store,
                record_id=f"corp-{name}-v1",
                cell_id=_cell_id(decl, ci),
                run_id=rid,
                input_sha256={"ours": inp_list, "reference": inp_list},
                per_input=per_input,
                compared_calls=calls,
                corpus_sha256=csha_list[ci],
                witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
                ref_env_blob_sha256=env_sha,
            )

        _seed_passing_nc(
            store,
            cat,
            decl_path,
            f"corp-{name}-v1",
            "u-corp",
            ours_arr=np.array([1.0, 2.0], dtype=np.float32),
            ref_arr=np.array([-1.0, -2.0], dtype=np.float32),
        )
        return decl_path, store, cat

    def test_within_tolerance_one_failing_input_fails_never_rate(self, tmp_path: Path) -> None:
        dp, st, ct = self._build_corpus_case(
            tmp_path, "tol100", parity_kind="within_tolerance", n_total=100, n_agree=99, min_n=10
        )
        g = grade_parity_record(dp, parity_store=st, catalog_dir=ct, track_run=False)
        cell = g.result["cells"][0]
        assert cell["verdict"] == "fail"
        assert "kind_shortfall" in cell["flags"]

    def test_behavioural_threshold_one_with_one_disagreeing_fails(self, tmp_path: Path) -> None:
        dp, st, ct = self._build_corpus_case(
            tmp_path, "beh1", parity_kind="behavioural", n_total=10, n_agree=9, min_n=5, threshold=1.0
        )
        g = grade_parity_record(dp, parity_store=st, catalog_dir=ct, track_run=False)
        cell = g.result["cells"][0]
        assert cell["verdict"] == "fail"
        assert "kind_shortfall" in cell["flags"]

    def test_behavioural_clopper_pearson_pass_inconclusive_fail_and_badge_tolerated(self, tmp_path: Path) -> None:
        # 196/200 @ 0.94 -> pass (lower bound ~0.9496), T1 shows tolerated failing inputs (4 of 200), T0 does NOT
        dp_p, st_p, ct_p = self._build_corpus_case(
            tmp_path,
            "beh196p",
            parity_kind="behavioural",
            n_total=200,
            n_agree=196,
            min_n=100,
            threshold=0.94,
            multiplicity="none",
        )
        gp = grade_parity_record(dp_p, parity_store=st_p, catalog_dir=ct_p, track_run=False)
        cell_p = gp.result["cells"][0]
        assert cell_p["verdict"] == "pass"
        assert cell_p["metric_values"]["ci_low"] == pytest.approx(0.949586, abs=1e-4)
        assert gp.result["cell_counts"]["tolerated_failing"] == 4
        assert gp.result["cell_counts"]["tolerated_total"] == 200
        _, rep_p = build_parity_report(gp.result_path, decl_path=dp_p, parity_store=st_p, catalog_dir=ct_p)
        assert "tolerated failing inputs (4 of 200)" in rep_p["badge"]["t1"]
        assert "tolerated failing inputs" not in rep_p["badge"]["t0"]

        # 196/200 @ 0.95 -> inconclusive
        dp_i, st_i, ct_i = self._build_corpus_case(
            tmp_path,
            "beh196i",
            parity_kind="behavioural",
            n_total=200,
            n_agree=196,
            min_n=100,
            threshold=0.95,
            multiplicity="none",
        )
        gi = grade_parity_record(dp_i, parity_store=st_i, catalog_dir=ct_i, track_run=False)
        assert gi.result["cells"][0]["verdict"] == "inconclusive"

        # 190/200 @ 0.99 -> fail (upper bound ~0.976 < 0.99)
        dp_f, st_f, ct_f = self._build_corpus_case(
            tmp_path,
            "beh190f",
            parity_kind="behavioural",
            n_total=200,
            n_agree=190,
            min_n=100,
            threshold=0.99,
            multiplicity="none",
        )
        gf = grade_parity_record(dp_f, parity_store=st_f, catalog_dir=ct_f, track_run=False)
        assert gf.result["cells"][0]["verdict"] == "fail"
        assert gf.result["cells"][0]["metric_values"]["ci_high"] == pytest.approx(0.975765, abs=1e-4)

    def test_behavioural_holm_ten_cells_and_shared_input_dedup(self, tmp_path: Path) -> None:
        # 196/200 with multiplicity="holm" across 10 cells -> wider interval (alpha/10=0.005, lo ~0.937 < 0.94 -> inconclusive!)
        dp_h, st_h, ct_h = self._build_corpus_case(
            tmp_path,
            "holm10",
            parity_kind="behavioural",
            n_total=200,
            n_agree=196,
            min_n=100,
            threshold=0.94,
            multiplicity="holm",
            n_cells=10,
        )
        gh = grade_parity_record(dp_h, parity_store=st_h, catalog_dir=ct_h, track_run=False)
        for c in gh.result["cells"]:
            assert c["verdict"] == "inconclusive"
            assert c["metric_values"]["alpha_adjusted"] == pytest.approx(0.005)
            assert c["metric_values"]["ci_low"] < 0.94

        # Two passing behavioural cells sharing a failing input -> counted ONCE in f and T!
        # Here we test distinct uses sharing an input (same use sharing an input is input_mismatch per §3.4).
        repo = tmp_path / "repo_dedup"
        _init_repo(repo)
        store = tmp_path / "store_dedup"
        cat = tmp_path / "cat_dedup"
        init_catalog(cat)
        store_obj = ParityStore(store)
        inputs_1 = sorted([hashlib.sha256(f"d1-{i}".encode()).hexdigest() for i in range(200)])
        # Share the 4 failing inputs (indices 196..199) in inputs_2 too!
        inputs_2 = sorted([*inputs_1[196:], *[hashlib.sha256(f"d2-{i}".encode()).hexdigest() for i in range(196)]])
        csha1 = store_corpus_list(store_obj, inputs_1)
        csha2 = store_corpus_list(store_obj, inputs_2)
        uses_toml = (
            "[[use]]\n"
            'id = "u1"\npurpose = "d1"\noutput_type = "scores"\nquantity = "d"\n'
            'parity_kind = "behavioural"\ndecision_function = "tests.test_parity_wp05c:_sample_decision_sign"\n'
            'threshold = 0.94\nmin_n = 100\ninterval = "clopper_pearson"\nmultiplicity = "none"\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n\n'
            "[[use]]\n"
            'id = "u2"\npurpose = "d2"\noutput_type = "scores"\nquantity = "d"\n'
            'parity_kind = "behavioural"\ndecision_function = "tests.test_parity_wp05c:_sample_decision_sign"\n'
            'threshold = 0.94\nmin_n = 100\ninterval = "clopper_pearson"\nmultiplicity = "none"\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        cells_toml = (
            '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "model"\nknob_setting = {}\naxis_value = "a"\n'
            f'data_tier = "toy"\npairing = "fixture"\npooling_rule = "per_input"\ncorpus_sha256 = "{csha1}"\n\n'
            '[[cell_plan]]\nuse_id = "u2"\ncomponent_id = "model"\nknob_setting = {}\naxis_value = "b"\n'
            f'data_tier = "toy"\npairing = "fixture"\npooling_rule = "per_input"\ncorpus_sha256 = "{csha2}"\n'
        )
        dp_d = _make_base_upstream_decl(
            repo, store, record_id="corp-dedup-v1", use_override=uses_toml, tol_override="", cell_override=cells_toml
        )
        declare_parity_record(dp_d, parity_store=store)
        seed_default_test_registry(store)
        decl_d = tomllib.loads(dp_d.read_text(encoding="utf-8"))
        env_sha = complete_reference_env_blob(store)
        failing_set = set(inputs_1[196:])
        from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files

        for ci, (rid, csha, inp_lst) in enumerate([("r-d1", csha1, inputs_1), ("r-d2", csha2, inputs_2)]):
            _write_terminal_run(cat, dp_d, rid)
            rows = [{"module": "aminx", "sha256": "a" * 64}]
            store_loaded_files(
                run_id=rid,
                merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
                cwd=store,
                environ={"BTH_PARITY_STORE": str(store)},
            )
            pi: dict[str, Any] = {}
            calls: list[dict[str, Any]] = []
            for inp_sha in inp_lst:
                ag = inp_sha not in failing_set
                oa = np.array([1.0], dtype=np.float32)
                ra = np.array([1.0], dtype=np.float32) if ag else np.array([-1.0], dtype=np.float32)
                pi[inp_sha] = {
                    "ours": {"status": "accepted", "arrays": {"scores": oa}},
                    "reference": {"status": "accepted", "arrays": {"scores": ra}},
                }
                with compared_call(side="ours", frameworks=["none"]) as cco:
                    cco.call(lambda x: x, oa)
                ro = dict(cco.records[0])
                ro["input_sha256"] = inp_sha
                ro["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
                calls.append(ro)
                with compared_call(side="reference", frameworks=["none"]) as ccr:
                    ccr.call(lambda x: x, ra)
                rr = dict(ccr.records[0])
                rr["input_sha256"] = inp_sha
                calls.append(rr)
            write_cell_evidence(
                store=store,
                record_id="corp-dedup-v1",
                cell_id=_cell_id(decl_d, ci),
                run_id=rid,
                input_sha256={"ours": inp_lst, "reference": inp_lst},
                per_input=pi,
                compared_calls=calls,
                corpus_sha256=csha,
                witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
                ref_env_blob_sha256=env_sha,
            )
        _seed_passing_nc(store, cat, dp_d, "corp-dedup-v1", "u1", nc_run_id="nc-1", ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([-1.0], dtype=np.float32))
        _seed_passing_nc(store, cat, dp_d, "corp-dedup-v1", "u2", nc_run_id="nc-2", ours_arr=np.array([1.0], dtype=np.float32), ref_arr=np.array([-1.0], dtype=np.float32))
        gd = grade_parity_record(dp_d, parity_store=store, catalog_dir=cat, track_run=False)
        assert gd.result["cell_counts"]["tolerated_failing"] == 4
        assert gd.result["cell_counts"]["tolerated_total"] == 396  # 200 + 200 - 4 shared!
        _, rep_d = build_parity_report(gd.result_path, decl_path=dp_d, parity_store=store, catalog_dir=cat)
        assert "tolerated failing inputs (4 of 396)" in rep_d["badge"]["t1"]

    def test_fewer_than_min_n_missing_input_extra_input_and_shared_input(self, tmp_path: Path) -> None:
        # 1. Fewer than min_n -> inconclusive(statistic_undefined) even for bitwise!
        dp_m, st_m, ct_m = self._build_corpus_case(
            tmp_path, "min_n_bw", parity_kind="bitwise", n_total=3, n_agree=3, min_n=5
        )
        gm = grade_parity_record(dp_m, parity_store=st_m, catalog_dir=ct_m, track_run=False)
        assert gm.result["cells"][0]["verdict"] == "inconclusive"
        assert "statistic_undefined" in gm.result["cells"][0]["flags"]

        # 2. Missing input from corpus_sha256 counts as not agreeing (drops failing input -> still lowers rate / fails!)
        dp_drop, st_drop, ct_drop = self._build_corpus_case(
            tmp_path, "drop_fail", parity_kind="behavioural", n_total=10, n_agree=9, min_n=5, threshold=1.0, drop_missing_count=1
        )
        gdrop = grade_parity_record(dp_drop, parity_store=st_drop, catalog_dir=ct_drop, track_run=False)
        assert gdrop.result["cells"][0]["verdict"] == "fail"
        assert gdrop.result["cells"][0]["input_counts"]["missing"] == 1
        assert gdrop.result["cells"][0]["input_counts"]["agreeing"] == 9

        # 3. Shared input across two corpus cells of one use -> inconclusive(input_mismatch) on both
        dp_sh, st_sh, ct_sh = self._build_corpus_case(
            tmp_path, "shared", parity_kind="bitwise", n_total=4, n_agree=4, min_n=1, n_cells=2, shared_first_input=True
        )
        gsh = grade_parity_record(dp_sh, parity_store=st_sh, catalog_dir=ct_sh, track_run=False)
        assert all(c["verdict"] == "inconclusive" and "input_mismatch" in c["flags"] for c in gsh.result["cells"])


# ---------------------------------------------------------------------------
# G11 & Precision Amplification
# ---------------------------------------------------------------------------


class TestG11AndPrecisionAmplification:
    def _make_sealed_f32_f64_dump(
        self,
        tmp_path: Path,
        store: ParityStore,
        *,
        out_32: np.ndarray,
        out_64: np.ndarray,
        include_f64: bool = True,
    ) -> str:
        script_p = tmp_path / "dump_script.py"
        script_p.write_text("# ref\n", encoding="utf-8")
        x_32 = np.array([0.25, -0.5, 1.25], dtype=np.float32)
        if include_f64:
            x_64 = x_32.astype(np.float64)
            with sealed_dump_arm("f32", frameworks=["none"]) as arm32:
                pass
            with sealed_dump_arm("f64", frameworks=["none"]) as arm64:
                pass
            res = write_sealed_dump(
                store=store,
                upstream_repo="org/ref",
                upstream_commit=_REF_COMMIT,
                producer_script=script_p,
                producer_run_id="run-basis-dump",
                cases={
                    "case1": {
                        "f32_x": x_32,
                        "f64_x": x_64,
                        "f32_scores": out_32,
                        "f64_scores": out_64,
                    }
                },
                arm_runtimes={"f32": arm32, "f64": arm64},
                input_pairs=[{"case": "case1", "lower_key": "f32_x", "higher_key": "f64_x"}],
                out_dir=tmp_path / f"dump_{id(out_32)}",
            )
            return res.dump_sha256
        # Single-arm f32-only sealed_dump.v1 (no float64 arm!)
        with sealed_dump_arm("f32", frameworks=["none"]) as arm32:
            pass
        res = write_sealed_dump(
            store=store,
            upstream_repo="org/ref",
            upstream_commit=_REF_COMMIT,
            producer_script=script_p,
            producer_run_id="run-basis-f32only",
            cases={"case1": {"f32_x": x_32, "f32_scores": out_32}},
            arm_runtimes={"f32": arm32},
            out_dir=tmp_path / f"dump_f32_{id(out_32)}",
        )
        return res.dump_sha256

    def test_g11_floor_from_ref_only_eps_floor_and_exceeding_refusal(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store_dir = tmp_path / "store"
        store = ParityStore(store_dir)
        cat = tmp_path / "cat"
        init_catalog(cat)

        # Zero reference floor + atol=1e-7 on float32 -> allowed through eps_f32 (~1.19e-7)
        out_32 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        out_64 = np.array([1.0, 2.0, 3.0], dtype=np.float64)
        dump_sha = self._make_sealed_f32_f64_dump(tmp_path, store, out_32=out_32, out_64=out_64)

        def _write_tol_decl(rec_id: str, atol: float, rtol: float, *, use_fm: float | None = None, tier_basis: str = "toy", shape_val: list[int] | None = None) -> Path:
            shape_list = shape_val if shape_val is not None else [3]
            use_fm_line = f"floor_multiple = {use_fm}\n" if use_fm is not None else ""
            raw = without_declared_frameworks(
                render_test_declaration(rec_id, impl_name="aminx").replace(
                    "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180",
                    dump_sha,
                )
            )
            raw = raw.replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
                'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
            )
            raw = raw.replace('producer_run_id = "run_prod_71c2"', 'producer_run_id = "run-basis-dump"')
            if use_fm_line:
                raw = raw.replace('parity_kind = "within_tolerance"\n', f'parity_kind = "within_tolerance"\n{use_fm_line}')
            tol_block = (
                "[[tolerance]]\n"
                'id = "f32-owner"\n'
                'dtype = "float32"\n'
                'applies_to = ["model"]\n'
                f"atol = {atol}\n"
                f"rtol = {rtol}\n"
                'basis = "decomposition_floor"\n'
                "floor_multiple = 4.0\n"
                "[tolerance.basis_evidence]\n"
                'run_id = "run-basis-dump"\n'
                f'data_tier = "{tier_basis}"\n'
                f"shapes = {{ scores = {shape_list} }}\n"
                'dtypes = { scores = "float32" }\n'
                f'dump_sha256 = "{dump_sha}"\n'
                'case = "case1"\n'
            )
            start = raw.index("[[tolerance]]")
            end = raw.index("[[cell_plan]]")
            raw = raw[:start] + tol_block + "\n" + raw[end:]
            raw = raw.replace(
                'tolerance_id = "f32-owner"',
                'tolerance_id = "f32-owner"\nreference_members = { scores = "case1/f32_scores" }',
            )
            dp = repo / f"{rec_id}.parity.bth.toml"
            dp.write_text(raw, encoding="utf-8")
            return dp

        dp_ok = _write_tol_decl("g11-eps-ok-v1", atol=1e-7, rtol=1e-7)
        declare_parity_record(dp_ok, parity_store=store_dir)
        seed_default_test_registry(store_dir)
        decl_ok = tomllib.loads(dp_ok.read_text(encoding="utf-8"))
        cid_ok = _cell_id(decl_ok)
        # Inflate ours-arm error slightly (within 1e-7) or huge error on ours (must NOT change ref floor!)
        ours_ok = np.array([1.0 + 5e-8, 2.0, 3.0], dtype=np.float32)
        _write_terminal_run(cat, dp_ok, "r-g11-ok")
        write_cell_evidence(
            store=store_dir,
            record_id="g11-eps-ok-v1",
            cell_id=cid_ok,
            run_id="r-g11-ok",
            ours_arrays={"scores": ours_ok},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": ours_ok}, None, store=store_dir, run_id="r-g11-ok"),
        )
        _seed_passing_nc(store_dir, cat, dp_ok, "g11-eps-ok-v1", "score-main")
        g_ok = grade_parity_record(dp_ok, parity_store=store_dir, catalog_dir=cat, track_run=False)
        assert g_ok.result["cells"][0]["verdict"] == "pass"

        # Inflated ours-arm error (1e-2) with atol=1e-2 -> ref floor is still 0, so atol=1e-2 > 4*eps -> validation error!
        dp_bad_atol = _write_tol_decl("g11-bad-atol-v1", atol=1e-2, rtol=1e-7)
        declare_parity_record(dp_bad_atol, parity_store=store_dir)
        decl_ba = tomllib.loads(dp_bad_atol.read_text(encoding="utf-8"))
        ours_inf = np.array([1.01, 2.0, 3.0], dtype=np.float32)
        _write_terminal_run(cat, dp_bad_atol, "r-g11-ba")
        write_cell_evidence(
            store=store_dir,
            record_id="g11-bad-atol-v1",
            cell_id=_cell_id(decl_ba),
            run_id="r-g11-ba",
            ours_arrays={"scores": ours_inf},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": ours_inf}, None, store=store_dir, run_id="r-g11-ba"),
        )
        _seed_passing_nc(store_dir, cat, dp_bad_atol, "g11-bad-atol-v1", "score-main", nc_run_id="nc-ba")
        with pytest.raises(ParityValidationError, match="G11_TOLERANCE_EXCEEDS_FLOOR"):
            grade_parity_record(dp_bad_atol, parity_store=store_dir, catalog_dir=cat, track_run=False)

        # Basis at lower tier ("smoke" < "toy") -> fail(basis_insufficient)
        dp_tier = _write_tol_decl("g11-tier-v1", atol=1e-7, rtol=1e-7, tier_basis="smoke")
        declare_parity_record(dp_tier, parity_store=store_dir)
        decl_t = tomllib.loads(dp_tier.read_text(encoding="utf-8"))
        _write_terminal_run(cat, dp_tier, "r-g11-t")
        write_cell_evidence(
            store=store_dir,
            record_id="g11-tier-v1",
            cell_id=_cell_id(decl_t),
            run_id="r-g11-t",
            ours_arrays={"scores": out_32},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": out_32}, None, store=store_dir, run_id="r-g11-t"),
        )
        _seed_passing_nc(store_dir, cat, dp_tier, "g11-tier-v1", "score-main", nc_run_id="nc-t")
        gt = grade_parity_record(dp_tier, parity_store=store_dir, catalog_dir=cat, track_run=False)
        assert gt.result["cells"][0]["verdict"] == "fail"
        assert "basis_insufficient" in gt.result["cells"][0]["flags"]

        # Basis not covering citing cell's shape class -> fail(basis_insufficient)
        dp_shp = _write_tol_decl("g11-shape-v1", atol=1e-7, rtol=1e-7, shape_val=[99])
        declare_parity_record(dp_shp, parity_store=store_dir)
        decl_s = tomllib.loads(dp_shp.read_text(encoding="utf-8"))
        _write_terminal_run(cat, dp_shp, "r-g11-s")
        write_cell_evidence(
            store=store_dir,
            record_id="g11-shape-v1",
            cell_id=_cell_id(decl_s),
            run_id="r-g11-s",
            ours_arrays={"scores": out_32},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": out_32}, None, store=store_dir, run_id="r-g11-s"),
        )
        _seed_passing_nc(store_dir, cat, dp_shp, "g11-shape-v1", "score-main", nc_run_id="nc-s")
        gs = grade_parity_record(dp_shp, parity_store=store_dir, catalog_dir=cat, track_run=False)
        assert gs.result["cells"][0]["verdict"] == "fail"
        assert "basis_insufficient" in gs.result["cells"][0]["flags"]

    def test_precision_amplification_trigger_unused_no_f64_and_ref_only_floor(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store_dir = tmp_path / "store"
        store = ParityStore(store_dir)
        cat = tmp_path / "cat"
        init_catalog(cat)

        # 1. Ref floor = 4e-3 > max_useful_tolerance = 1e-3 -> triggers fallback_use + badge!
        out_32_hi = np.array([1.004, 2.0, 3.0], dtype=np.float32)
        out_64_hi = np.array([1.0, 2.0, 3.0], dtype=np.float64)
        dump_hi = self._make_sealed_f32_f64_dump(tmp_path, store, out_32=out_32_hi, out_64=out_64_hi)

        def _pa_decl(rec_id: str, dump_sha: str, max_atol: float = 1e-3) -> Path:
            raw = without_declared_frameworks(
                render_test_declaration(rec_id, impl_name="aminx").replace(
                    "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180",
                    dump_sha,
                )
            )
            raw = raw.replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
                'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
            )
            pa_block = (
                "\n[use.precision_amplification]\n"
                f"max_useful_tolerance = {{ float32 = {{ atol = {max_atol}, rtol = 1e-2 }} }}\n"
                "[use.precision_amplification.fallback_use]\n"
                'id = "pa-fb"\n'
                'purpose = "distributional fallback"\n'
                'output_type = "scores"\n'
                'quantity = "scores"\n'
                'parity_kind = "distributional"\n'
                "delta = 0.5\n"
                'independent_unit = "sample"\n'
                'procedure = "ci_within_margin"\n'
                "alpha = 0.05\n"
                'multiplicity = "none"\n'
                f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
                'metric = { id = "ci_within_margin", impl = "bathos.parity.metrics:compare_ci_within_margin" }\n'
                'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
                'precedent = { followed = [], departure_reason = "pa" }\n'
            )
            raw = raw.replace("[[tolerance]]", pa_block + "\n[[tolerance]]")
            raw = raw.replace(
                'tolerance_id = "f32-owner"',
                'tolerance_id = "f32-owner"\nreference_members = { scores = "case1/f32_scores" }',
            )
            dp = repo / f"{rec_id}.parity.bth.toml"
            dp.write_text(raw, encoding="utf-8")
            return dp

        dp_trig = _pa_decl("pa-trig-v1", dump_hi, max_atol=1e-3)
        declare_parity_record(dp_trig, parity_store=store_dir)
        seed_default_test_registry(store_dir)
        decl_t = tomllib.loads(dp_trig.read_text(encoding="utf-8"))
        rng = np.random.default_rng(1)
        ours_dist = rng.normal(1.0, 0.05, size=200).astype(np.float32)
        # Note: sealed dump case1/f32_scores has length 3; use same 200-sample dump or 200-elem arrays
        out32_200 = np.full(200, 1.004, dtype=np.float32)
        out64_200 = np.full(200, 1.0, dtype=np.float64)
        dump_hi200 = self._make_sealed_f32_f64_dump(tmp_path, store, out_32=out32_200, out_64=out64_200)
        dp_trig = _pa_decl("pa-trig2-v1", dump_hi200, max_atol=1e-3)
        declare_parity_record(dp_trig, parity_store=store_dir)
        decl_t = tomllib.loads(dp_trig.read_text(encoding="utf-8"))
        _write_terminal_run(cat, dp_trig, "r-pa-trig")
        write_cell_evidence(
            store=store_dir,
            record_id="pa-trig2-v1",
            cell_id=_cell_id(decl_t),
            run_id="r-pa-trig",
            ours_arrays={"scores": ours_dist},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_hi200,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": ours_dist}, None, store=store_dir, run_id="r-pa-trig"),
        )
        _seed_passing_nc(
            store_dir,
            cat,
            dp_trig,
            "pa-trig2-v1",
            "pa-fb",
            nc_run_id="nc-pa-fb",
            ours_arr=np.full(200, 10.0, dtype=np.float32),
            ref_arr=out32_200,
        )
        g_trig = grade_parity_record(dp_trig, parity_store=store_dir, catalog_dir=cat, track_run=False)
        cell_t = g_trig.result["cells"][0]
        assert cell_t["verdict"] == "pass"
        assert cell_t["declared_kind"] == "distributional"
        assert cell_t["fallback_from"] == "within_tolerance"
        assert cell_t["incompatibility_class"] == "precision_amplification"
        _, rep_t = build_parity_report(g_trig.result_path, decl_path=dp_trig, parity_store=store_dir, catalog_dir=cat)
        assert "DISTRIBUTIONAL (fallback from WITHIN-TOLERANCE: precision_amplification)" in rep_t["badge"]["t0"]

        # 2. Ref floor = 1e-6 <= max_useful_tolerance = 1e-3, even with inflated ours error (5e-3) -> NO trigger, unused fallback reported!
        out32_lo = np.full(200, 1.000001, dtype=np.float32)
        out64_lo = np.full(200, 1.0, dtype=np.float64)
        dump_lo = self._make_sealed_f32_f64_dump(tmp_path, store, out_32=out32_lo, out_64=out64_lo)
        dp_un = _pa_decl("pa-unused-v1", dump_lo, max_atol=1e-3)
        declare_parity_record(dp_un, parity_store=store_dir)
        decl_u = tomllib.loads(dp_un.read_text(encoding="utf-8"))
        ours_big = np.full(200, 1.005, dtype=np.float32)  # huge ours error must NOT trigger PA!
        _write_terminal_run(cat, dp_un, "r-pa-un")
        write_cell_evidence(
            store=store_dir,
            record_id="pa-unused-v1",
            cell_id=_cell_id(decl_u),
            run_id="r-pa-un",
            ours_arrays={"scores": ours_big},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_lo,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": ours_big}, None, store=store_dir, run_id="r-pa-un"),
        )
        _seed_passing_nc(store_dir, cat, dp_un, "pa-unused-v1", "score-main", nc_run_id="nc-pa-un")
        g_un = grade_parity_record(dp_un, parity_store=store_dir, catalog_dir=cat, track_run=False)
        cell_u = g_un.result["cells"][0]
        assert cell_u["declared_kind"] == "within_tolerance"
        assert cell_u["fallback_from"] is None
        assert cell_u["verdict"] == "fail"  # ours=1.005 vs ref=1.000001 exceeds atol=1e-4!
        assert cell_u["precision_amplification"]["triggered"] is False
        assert cell_u["precision_amplification"]["unused_fallback"] is True

        # 3. sealed_dump with NO float64 arm -> no trigger, owner-stated tolerance preserved
        dump_f32only = self._make_sealed_f32_f64_dump(
            tmp_path, store, out_32=out_32_hi, out_64=out_64_hi, include_f64=False
        )
        dp_nof64 = _pa_decl("pa-nof64-v1", dump_f32only, max_atol=1e-6)
        declare_parity_record(dp_nof64, parity_store=store_dir)
        decl_nf = tomllib.loads(dp_nof64.read_text(encoding="utf-8"))
        _write_terminal_run(cat, dp_nof64, "r-pa-nf")
        write_cell_evidence(
            store=store_dir,
            record_id="pa-nof64-v1",
            cell_id=_cell_id(decl_nf),
            run_id="r-pa-nf",
            ours_arrays={"scores": out_32_hi},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=dump_f32only,
            reference_dump_keys={"scores": "case1/f32_scores"},
            compared_calls=_matching_calls({"scores": out_32_hi}, None, store=store_dir, run_id="r-pa-nf"),
        )
        _seed_passing_nc(store_dir, cat, dp_nof64, "pa-nof64-v1", "score-main", nc_run_id="nc-pa-nf")
        g_nf = grade_parity_record(dp_nof64, parity_store=store_dir, catalog_dir=cat, track_run=False)
        assert g_nf.result["cells"][0]["declared_kind"] == "within_tolerance"
        assert g_nf.result["cells"][0]["verdict"] == "pass"
        assert g_nf.result["cells"][0]["precision_amplification"]["triggered"] is False
        _, rep_nf = build_parity_report(g_nf.result_path, decl_path=dp_nof64, parity_store=store_dir, catalog_dir=cat)
        assert "owner-stated tolerance" in rep_nf["badge"]["t0"]


# ---------------------------------------------------------------------------
# G12: Metric Recomputation & Subprocess Plugin Isolation
# ---------------------------------------------------------------------------


class TestG12MetricRecomputationAndPlugins:
    def test_stored_metric_mismatch_uses_grader_value_and_flags(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        dp = _make_base_upstream_decl(repo, store, record_id="g12-mismatch-v1")
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        oa = np.array([1.0, 2.0], dtype=np.float32)
        ra = np.array([1.05, 2.0], dtype=np.float32)
        _write_terminal_run(cat, dp, "r-mm")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g12-mismatch-v1",
            cell_id=cid,
            run_id="r-mm",
            ours_arrays={"scores": oa},
            reference_arrays={"scores": ra},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": oa}, {"scores": ra}, store=store, run_id="r-mm"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
            witnesses_extra=None,
        ) if False else write_cell_evidence(
            store=store,
            record_id="g12-mismatch-v1",
            cell_id=cid,
            run_id="r-mm",
            ours_arrays={"scores": oa},
            reference_arrays={"scores": ra},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": oa}, {"scores": ra}, store=store, run_id="r-mm"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}, "metric_values": {"max_abs_diff": 0.0}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, dp, "g12-mismatch-v1", "score-main")
        g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
        cell = g.result["cells"][0]
        assert cell["verdict"] == "fail"
        assert "metric_mismatch" in cell["flags"]
        assert cell["metric_values"]["max_abs_diff"] == pytest.approx(0.05, abs=1e-6)

    def test_plugin_metric_isolated_subprocess_and_refuses_evidence_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Build a real isolated plugin package + fake jax package on disk in plugin_site/
        plugin_site = tmp_path / "plugin_site"
        plugin_site.mkdir()
        (plugin_site / "jax").mkdir()
        (plugin_site / "jax" / "__init__.py").write_text("JAX_SENTINEL = 'child_only'\n", encoding="utf-8")
        (plugin_site / "my_plugin_metric.py").write_text(
            "import jax\nimport numpy as np\n"
            "def custom_assoc(ours, ref, **_kw):\n"
            "    a = np.asarray(ours['scores'], dtype=np.float64).ravel()\n"
            "    b = np.asarray(ref['scores'], dtype=np.float64).ravel()\n"
            "    r = float(np.corrcoef(a, b)[0, 1])\n"
            "    return {'value': r, 'ci_low': max(-1.0, r - 0.02), 'ci_high': min(1.0, r + 0.02), 'jax_loaded': jax.JAX_SENTINEL}\n",
            encoding="utf-8",
        )
        dist_info = plugin_site / "my_plugin_metric-0.1.0.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: my-plugin-metric\nVersion: 0.1.0\n", encoding="utf-8")
        (dist_info / "entry_points.txt").write_text(
            "[bathos.parity_metrics]\ncustom_assoc = my_plugin_metric:custom_assoc\n",
            encoding="utf-8",
        )
        plugin_sha = hashlib.sha256((plugin_site / "my_plugin_metric.py").read_bytes()).hexdigest()

        # Parent process MUST NOT have jax or my_plugin_metric loaded!
        assert "jax" not in sys.modules
        assert "my_plugin_metric" not in sys.modules
        monkeypatch.setenv("PYTHONPATH", str(plugin_site))

        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        use_plugin = (
            "[[use]]\n"
            'id = "plug-u"\npurpose = "plugin assoc"\noutput_type = "scores"\nquantity = "scores"\n'
            'parity_kind = "association"\npairing_unit = "items"\nmin_n = 5\ninterval = "plugin"\n'
            'threshold = 0.8\nmultiplicity = "none"\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            f'metric = {{ id = "custom_assoc", impl = "my_plugin_metric:custom_assoc@{plugin_sha}" }}\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        dp = _make_base_upstream_decl(
            repo,
            store,
            record_id="g12-plug-v1",
            use_override=use_plugin,
            tol_override="",
            cell_override=(
                "[[cell_plan]]\n"
                'use_id = "plug-u"\ncomponent_id = "model"\nknob_setting = {}\naxis_value = "a"\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
            ),
        )
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        x = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dtype=np.float32)
        y = np.array([1.1, 1.9, 3.1, 3.9, 5.1, 6.0], dtype=np.float32)
        _write_terminal_run(cat, dp, "r-plug")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g12-plug-v1",
            cell_id=cid,
            run_id="r-plug",
            ours_arrays={"scores": x},
            reference_arrays={"scores": y},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": x}, {"scores": y}, store=store, run_id="r-plug"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, dp, "g12-plug-v1", "plug-u", ours_arr=x, ref_arr=-x)
        g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
        cell = g.result["cells"][0]
        assert cell["verdict"] == "pass"
        assert cell["metric_values"]["plugin_metric"] is True
        # Parent bathos sys.modules MUST remain completely untouched!
        assert "jax" not in sys.modules
        assert "my_plugin_metric" not in sys.modules

        # NC: plugin metric defined in the evidence script's directory / file -> REFUSED!
        ev_dir = tmp_path / "ev_dir"
        ev_dir.mkdir()
        ev_script = ev_dir / "run_ev.py"
        ev_script.write_text("def ev_fn(x):\n    return x\n", encoding="utf-8")
        plug_in_ev = ev_dir / "bad_plugin.py"
        plug_in_ev.write_text("def custom_assoc(o, r, **_k):\n    return {'value': 1.0, 'ci_low': 1.0, 'ci_high': 1.0}\n", encoding="utf-8")
        bad_dist = ev_dir / "bad_plugin-0.1.0.dist-info"
        bad_dist.mkdir()
        (bad_dist / "METADATA").write_text("Metadata-Version: 2.1\nName: bad-plugin\nVersion: 0.1.0\n", encoding="utf-8")
        (bad_dist / "entry_points.txt").write_text(
            "[bathos.parity_metrics]\nbad_assoc = bad_plugin:custom_assoc\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("PYTHONPATH", str(ev_dir))
        from bathos.parity.grader_kinds import run_plugin_metric_subprocess

        with pytest.raises((ParityValidationError, RuntimeError, ValueError)):
            run_plugin_metric_subprocess(
                impl="bad_plugin:custom_assoc",
                metric_id="bad_assoc",
                ours_arrays={"scores": x},
                ref_arrays={"scores": y},
                evidence_script_paths=[ev_script],
                evidence_script_shas=[hashlib.sha256(ev_script.read_bytes()).hexdigest()],
            )


# ---------------------------------------------------------------------------
# G23: Negative Control Discrimination NCs
# ---------------------------------------------------------------------------


class TestG23NegativeControlDiscrimination:
    def _setup_one_use(self, tmp_path: Path, name: str) -> tuple[Path, Path, Path, dict[str, Any]]:
        repo = tmp_path / f"repo_{name}"
        _init_repo(repo)
        store = tmp_path / f"store_{name}"
        cat = tmp_path / f"cat_{name}"
        init_catalog(cat)
        dp = _make_base_upstream_decl(repo, store, record_id=f"g23-{name}-v1")
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        _write_terminal_run(cat, dp, f"r-{name}")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id=f"g23-{name}-v1",
            cell_id=cid,
            run_id=f"r-{name}",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id=f"r-{name}"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        return dp, store, cat, decl

    def test_nc_did_not_fail_same_actor_and_script_output_only_give_inconclusive(self, tmp_path: Path) -> None:
        # 1. Negative control did NOT fail (outputs match) -> inconclusive(use_not_discriminated)
        dp1, st1, ct1, _ = self._setup_one_use(tmp_path, "pass_nc")
        arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        _seed_passing_nc(st1, ct1, dp1, "g23-pass_nc-v1", "score-main", ours_arr=arr, ref_arr=arr)
        g1 = grade_parity_record(dp1, parity_store=st1, catalog_dir=ct1, track_run=False)
        assert g1.result["cells"][0]["verdict"] == "inconclusive"
        assert "use_not_discriminated" in g1.result["cells"][0]["flags"]

        # 2. Negative control run by choose_metric actor -> inconclusive(use_not_discriminated)
        dp2, st2, ct2, _ = self._setup_one_use(tmp_path, "same_actor")
        _seed_passing_nc(
            st2, ct2, dp2, "g23-same_actor-v1", "score-main", actor=_ACTOR_SAME_AS_SCAFFOLD
        )
        g2 = grade_parity_record(dp2, parity_store=st2, catalog_dir=ct2, track_run=False)
        assert g2.result["cells"][0]["verdict"] == "inconclusive"
        assert "use_not_discriminated" in g2.result["cells"][0]["flags"]

        # 3. Mutant applied only to evidence script's output -> inconclusive(use_not_discriminated)
        dp3, st3, ct3, _ = self._setup_one_use(tmp_path, "script_out")
        _seed_passing_nc(
            st3, ct3, dp3, "g23-script_out-v1", "score-main", defect_location="evidence_script_output"
        )
        g3 = grade_parity_record(dp3, parity_store=st3, catalog_dir=ct3, track_run=False)
        assert g3.result["cells"][0]["verdict"] == "inconclusive"
        assert "use_not_discriminated" in g3.result["cells"][0]["flags"]


# ---------------------------------------------------------------------------
# G25: Invocation, Digest Integrity, Sealed Dump Membership, Rejections, Inputs
# ---------------------------------------------------------------------------


class TestG25InvocationAndDigestIntegrity:
    def test_nc_reference_stored_as_ours_is_fail_digest_mismatch(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        dp = _make_base_upstream_decl(repo, store, record_id="g25-spoof-v1")
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        ours_actual = np.array([1.0, 2.0], dtype=np.float32)
        ref_actual = np.array([9.0, 8.0], dtype=np.float32)
        _write_terminal_run(cat, dp, "r-spoof")
        env_sha = complete_reference_env_blob(store)
        # Script calls ours (gets ours_actual in compared_calls), but stores ref_actual as ours_arrays!
        calls = _matching_calls({"scores": ours_actual}, {"scores": ref_actual}, store=store, run_id="r-spoof")
        write_cell_evidence(
            store=store,
            record_id="g25-spoof-v1",
            cell_id=cid,
            run_id="r-spoof",
            ours_arrays={"scores": ref_actual},  # spoofed!
            reference_arrays={"scores": ref_actual},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=calls,
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, dp, "g25-spoof-v1", "score-main")
        g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
        assert g.result["cells"][0]["verdict"] == "fail"
        assert "digest_mismatch" in g.result["cells"][0]["flags"]

    def test_nc_mismatched_inputs_is_inconclusive_input_mismatch(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        dp = _make_base_upstream_decl(repo, store, record_id="g25-inp-v1")
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        arr = np.array([1.0, 2.0], dtype=np.float32)
        _write_terminal_run(cat, dp, "r-inp")
        env_sha = complete_reference_env_blob(store)
        write_cell_evidence(
            store=store,
            record_id="g25-inp-v1",
            cell_id=cid,
            run_id="r-inp",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},  # mismatched with no transform!
            compared_calls=_matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id="r-inp"),
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, dp, "g25-inp-v1", "score-main")
        g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
        assert g.result["cells"][0]["verdict"] == "inconclusive"
        assert "input_mismatch" in g.result["cells"][0]["flags"]

    def test_nc_rejection_without_call_record_and_unexpected_exception_crash(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        store = tmp_path / "store"
        cat = tmp_path / "cat"
        init_catalog(cat)
        store_obj = ParityStore(store)
        inp_a = hashlib.sha256(b"rej-a").hexdigest()
        inp_b = hashlib.sha256(b"rej-b").hexdigest()
        csha = store_corpus_list(store_obj, sorted([inp_a, inp_b]))
        use_toml = (
            "[[use]]\n"
            'id = "rej-u"\npurpose = "rejection"\noutput_type = "scores"\nquantity = "s"\n'
            'parity_kind = "bitwise"\nmin_n = 1\nrejects_with = ["ValueError"]\n'
            f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
            'metric = { id = "bw", impl = "bathos.parity.metrics:compare_bitwise" }\n'
            'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
            'precedent = { followed = [], departure_reason = "first" }\n'
        )
        dp = _make_base_upstream_decl(
            repo,
            store,
            record_id="g25-rej-v1",
            use_override=use_toml,
            tol_override="",
            cell_override=(
                "[[cell_plan]]\n"
                'use_id = "rej-u"\ncomponent_id = "model"\nknob_setting = {}\naxis_value = "a"\n'
                f'data_tier = "toy"\npairing = "fixture"\npooling_rule = "per_input"\ncorpus_sha256 = "{csha}"\n'
            ),
        )
        declare_parity_record(dp, parity_store=store)
        seed_default_test_registry(store)
        decl = tomllib.loads(dp.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        env_sha = complete_reference_env_blob(store)

        # Case 1: rejection record with NO compared-call record for that input -> inconclusive(side_not_invoked)
        _write_terminal_run(cat, dp, "r-rej-nocall")
        arr = np.array([1.0, 2.0], dtype=np.float32)
        calls_only_a = _matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id="r-rej-nocall")
        for c in calls_only_a:
            c["input_sha256"] = inp_a
        write_cell_evidence(
            store=store,
            record_id="g25-rej-v1",
            cell_id=cid,
            run_id="r-rej-nocall",
            input_sha256={"ours": sorted([inp_a, inp_b]), "reference": sorted([inp_a, inp_b])},
            per_input={
                inp_a: {
                    "ours": {"status": "accepted", "arrays": {"scores": arr}},
                    "reference": {"status": "accepted", "arrays": {"scores": arr}},
                },
                inp_b: {
                    "ours": {"status": "rejected", "reason": "bad input"},
                    "reference": {"status": "rejected", "reason": "bad input"},
                },
            },
            compared_calls=calls_only_a,
            corpus_sha256=csha,
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        _seed_passing_nc(store, cat, dp, "g25-rej-v1", "rej-u", ours_arr=arr, ref_arr=-arr)
        g1 = grade_parity_record(dp, parity_store=store, catalog_dir=cat, evidence_run_ids=["r-rej-nocall"], track_run=False)
        assert g1.result["cells"][0]["verdict"] == "inconclusive"
        assert "side_not_invoked" in g1.result["cells"][0]["flags"]

        # Case 2: rejection whose call record shows RuntimeError (NOT in rejects_with=["ValueError"]) -> crashed & disagrees -> fail!
        _write_terminal_run(cat, dp, "r-rej-crash")
        calls_crash = _matching_calls({"scores": arr}, {"scores": arr}, store=store, run_id="r-rej-crash")
        for c in calls_crash:
            c["input_sha256"] = inp_a

        def _bad_ours(_x: Any) -> Any:
            raise RuntimeError("boom")

        def _good_ref_rej(_x: Any) -> Any:
            raise ValueError("rejected")

        with compared_call(side="ours", frameworks=["none"]) as cco, pytest.raises(RuntimeError):
            cco.call(_bad_ours, 0)
        ro_c = dict(cco.records[0])
        ro_c["input_sha256"] = inp_b
        ro_c["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
        with compared_call(side="reference", frameworks=["none"]) as ccr, pytest.raises(ValueError):
            ccr.call(_good_ref_rej, 0)
        rr_c = dict(ccr.records[0])
        rr_c["input_sha256"] = inp_b
        calls_crash.extend([ro_c, rr_c])

        write_cell_evidence(
            store=store,
            record_id="g25-rej-v1",
            cell_id=cid,
            run_id="r-rej-crash",
            input_sha256={"ours": sorted([inp_a, inp_b]), "reference": sorted([inp_a, inp_b])},
            per_input={
                inp_a: {
                    "ours": {"status": "accepted", "arrays": {"scores": arr}},
                    "reference": {"status": "accepted", "arrays": {"scores": arr}},
                },
                inp_b: {
                    "ours": {"status": "rejected", "reason": "claimed rejected"},
                    "reference": {"status": "rejected", "reason": "rejected"},
                },
            },
            compared_calls=calls_crash,
            corpus_sha256=csha,
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_sha,
        )
        g2 = grade_parity_record(dp, parity_store=store, catalog_dir=cat, evidence_run_ids=["r-rej-crash"], track_run=False)
        assert g2.result["cells"][0]["verdict"] == "fail"
        assert g2.result["cells"][0]["per_input_results"][inp_b]["status"] == "crashed"
        assert g2.result["cells"][0]["per_input_results"][inp_b]["agreed"] is False
