"""Comprehensive tests for Debt #4109 Declared Parity Metrics (spec r2, AC-01..AC-09, NC-01..NC-13)."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.parity.axes import ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.badge import render_t0, render_t1, validate_badge
from bathos.parity.compared_call import compared_call
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record, serialize_result
from bathos.parity.grader_kinds import (
    _nc_path,
    evaluate_approximate_kind,
    evaluate_non_exact_kind,
    run_plugin_metric_subprocess,
    write_negative_control_evidence,
)
from bathos.parity.judgement import append_judgement, parse_judgement
from bathos.parity.metric_ledger import lookup_g18_precedent_data, query_metrics_list
from bathos.parity.metrics import ParityMetricError
from bathos.parity.portable import (
    PortableRecordError,
    export_portable_record,
    import_portable_record,
)
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.register import register_parity_record
from bathos.parity.report import (
    build_parity_report,
    canonical_report_bytes,
    verify_parity_report,
)
from bathos.parity.schema import (
    ENVIRONMENT_BACKEND_KEYS,
    ParityValidationError,
    compute_cell_id,
    validate_declaration,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import (
    TEST_REGISTRY_ID,
    TEST_UPSTREAM_COMMIT,
    install_declare_seed,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_default_test_registry

_CHAI_METRICS_SRC = """from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import math
import numpy as np


def _symmetric_mask(
    ours: Mapping[str, np.ndarray],
    ref: Mapping[str, np.ndarray],
    mask_key: str,
    expected_shape: tuple[int, ...],
) -> tuple[np.ndarray | None, str | None]:
    has_o, has_r = mask_key in ours, mask_key in ref
    if has_o != has_r:
        return None, f"unilateral mask {mask_key!r} present on one side only"
    if not has_o:
        return np.ones(expected_shape, dtype=bool), None
    raw_o, raw_r = np.asarray(ours[mask_key]), np.asarray(ref[mask_key])
    if raw_o.shape != expected_shape or raw_r.shape != expected_shape:
        return None, f"mask {mask_key!r} shape mismatch: {raw_o.shape} vs {raw_r.shape}, expected {expected_shape}"
    for side_name, arr in (("ours", raw_o), ("ref", raw_r)):
        if arr.dtype != np.bool_:
            if not np.issubdtype(arr.dtype, np.number) or not np.all(np.isfinite(arr)):
                return None, f"{side_name} mask {mask_key!r} contains non-finite or non-numeric values"
            if not np.all((arr == 0) | (arr == 1)):
                return None, f"{side_name} mask {mask_key!r} contains values outside {{0, 1}}"
    mo = raw_o.astype(bool)
    mr = raw_r.astype(bool)
    if not np.array_equal(mo, mr):
        return None, f"asymmetric mask {mask_key!r}"
    return mo, None


def cosine_similarity(
    ours: Mapping[str, np.ndarray],
    ref: Mapping[str, np.ndarray],
    /,
    *,
    array_key: str = "pair_z",
    mask_key: str = "pair_mask",
    eps: float = 1e-12,
    n_boot: int = 2500,
    alpha: float = 0.05,
    threshold: float = 0.995,
    seed: int = 0,
    **_: Any,
) -> dict[str, Any]:
    if array_key not in ours or array_key not in ref:
        return {"undefined": True, "reason": f"missing array_key {array_key!r}"}
    a = np.asarray(ours[array_key], dtype=np.float64)
    b = np.asarray(ref[array_key], dtype=np.float64)
    if a.shape != b.shape or a.ndim < 3:
        return {"undefined": True, "reason": f"expected batched (>=3D: B,...,D) tensors, got {a.shape} vs {b.shape}"}
    mask, m_err = _symmetric_mask(ours, ref, mask_key, a.shape[:-1])
    if m_err is not None or mask is None:
        return {"undefined": True, "reason": m_err or "invalid mask"}

    cluster_means: list[float] = []
    for i in range(a.shape[0]):
        ai = a[i].reshape(-1, a.shape[-1])[mask[i].reshape(-1)]
        bi = b[i].reshape(-1, b.shape[-1])[mask[i].reshape(-1)]
        na, nb = np.linalg.norm(ai, axis=-1), np.linalg.norm(bi, axis=-1)
        valid = (na > eps) & (nb > eps)
        if not np.any(valid):
            continue
        sims = np.clip(np.sum(ai[valid] * bi[valid], axis=-1) / (na[valid] * nb[valid]), -1.0, 1.0)
        cluster_means.append(float(np.mean(sims)))

    n = len(cluster_means)
    if n < 3:
        return {"undefined": True, "reason": f"fewer than 3 non-degenerate structures/clusters (n={n})"}
    vals = np.asarray(cluster_means, dtype=np.float64)
    val = float(np.mean(vals))
    rng = np.random.default_rng(seed)
    counts = rng.multinomial(n, np.full(n, 1.0 / n), size=n_boot)
    boots = (counts @ vals) / float(n)
    lo = float(np.quantile(boots, alpha / 2.0))
    hi = float(np.quantile(boots, 1.0 - alpha / 2.0))
    p_one = (1.0 + float(np.sum(boots <= threshold))) / float(n_boot + 1)
    p_val = float(min(1.0, 2.0 * p_one))
    return {"value": val, "ci_low": lo, "ci_high": hi, "p_value": p_val, "n": n}


def kabsch_rmsd(
    ours: Mapping[str, np.ndarray],
    ref: Mapping[str, np.ndarray],
    /,
    *,
    coord_key: str = "atom_pos",
    mask_key: str = "atom_mask",
    allow_reflection: bool = False,
    min_valid_atoms: int = 3,
    eps: float = 1e-12,
    **_: Any,
) -> dict[str, Any]:
    if coord_key not in ours or coord_key not in ref:
        return {"undefined": True, "reason": f"missing coord_key {coord_key!r}"}
    p = np.asarray(ours[coord_key], dtype=np.float64)
    q = np.asarray(ref[coord_key], dtype=np.float64)
    if p.shape != q.shape or p.ndim != 3 or p.shape[-1] != 3:
        return {"undefined": True, "reason": f"expected batched (B,N,3) coords, got {p.shape} vs {q.shape}"}
    mask, m_err = _symmetric_mask(ours, ref, mask_key, p.shape[:-1])
    if m_err is not None or mask is None:
        return {"undefined": True, "reason": m_err or "invalid mask"}

    rmsds: list[float] = []
    for i in range(p.shape[0]):
        pi, qi = p[i][mask[i]], q[i][mask[i]]
        if pi.shape[0] < min_valid_atoms:
            return {"undefined": True, "reason": f"structure {i}: fewer than {min_valid_atoms} valid atoms"}
        p_c = pi - np.mean(pi, axis=0, keepdims=True)
        q_c = qi - np.mean(qi, axis=0, keepdims=True)
        if np.linalg.matrix_rank(p_c, tol=eps) < 2 or np.linalg.matrix_rank(q_c, tol=eps) < 2:
            return {"undefined": True, "reason": f"structure {i}: degenerate collinear coordinates on ours or ref"}
        u, _s, vt = np.linalg.svd(p_c.T @ q_c)
        d = 1.0 if allow_reflection else (1.0 if np.linalg.det(vt.T @ u.T) >= 0.0 else -1.0)
        rot = vt.T @ np.diag([1.0, 1.0, d]) @ u.T
        rmsds.append(float(math.sqrt(float(np.mean(np.sum((p_c @ rot.T - q_c) ** 2, axis=-1))))))
    return {"value": float(max(rmsds)), "n": len(rmsds)}
"""

_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-runner-independent",
    "model": "claude-model-x",
    "session_id": "sess-4109-nc",
    "dispatch_id": "dsp_0000000000004109",
    "agent_id": "agt-4109-nc",
}


@pytest.fixture(autouse=True)
def _seed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _init_git_repo(repo_dir: Path, slug: str = "chai-port", remote_url: str | None = None) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo_dir), check=True)
    (repo_dir / "model.py").write_text("def run(x):\n    return x\n", encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml", "model.py"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    if remote_url:
        subprocess.run(
            ["git", "remote", "add", "origin", remote_url], cwd=str(repo_dir), check=True
        )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _matching_calls(
    ours_arrays: dict[str, Any],
    ref_arrays: dict[str, Any],
    *,
    store: Path,
    run_id: str,
    package: str = "chai_port",
) -> list[dict[str, Any]]:
    rows = [{"module": package, "sha256": "a" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={
            "schema": MERGED_SCHEMA,
            "modules": rows,
            "code_keys": file_hash_code_keys(rows, [package]),
        },
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )

    def _entry_ours(x: Any) -> Any:
        return x

    def _entry_ref(x: Any) -> Any:
        return x

    with compared_call(side="ours", frameworks=["none"]) as cc_o:
        cc_o.call(_entry_ours, dict(ours_arrays))
    rec_o = dict(cc_o.records[0])
    rec_o["code_key"] = {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": package,
    }
    with compared_call(side="reference", frameworks=["none"]) as cc_r:
        cc_r.call(_entry_ref, dict(ref_arrays))
    return [rec_o, dict(cc_r.records[0])]


def _write_terminal_run(
    cat: Path, decl_path: Path, run_id: str, *, env_blob_sha: str | None = None
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="chai-port",
            command=f"python run_{run_id}.py",
            argv=["bth", "run", f"run_{run_id}.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            exit_code=0,
            status="completed",
            outcome="pass",
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_blob_sha,
            timestamp=LEDGER_CLOCK + timedelta(minutes=1),
        ),
        cat,
    )


def _seed_chai_judgements(store: Path) -> None:
    for jid in ("jdg_aa11223344556677", "jdg_bb11223344556677"):
        append_judgement(
            store,
            parse_judgement(
                {
                    "id": jid,
                    "step": "choose_metric",
                    "subject": jid,
                    "choice": "metric",
                    "rationale": "Chai metric choice",
                    "alternatives": [
                        {"option": "rmse", "why_set_aside": "ignores angular/rigid-body alignment"},
                        {
                            "option": "pearson",
                            "why_set_aside": "shift-invariant rather than 3D structural",
                        },
                    ],
                    "wrong_if": "negative control fails to discriminate",
                    "actor": {"kind": "person", "name": "chai-spec-author"},
                    "created_at": "2026-12-10T00:00:00Z",
                    "precedent": {"followed": [], "departure_reason": "Chai dry-run"},
                }
            ),
            mirror=None,
        )


def _create_temp_venv_with_ep(
    venv_dir: Path,
    *,
    pkg_name: str = "chai-parity-metrics",
    version: str = "0.2.1",
    mod_name: str = "chai_ep_metrics",
    ep_name: str = "ep_corr",
    mod_src: str,
    tamper_after: bool = False,
    editable: bool = False,
    wheel_sha256: str | None = None,
) -> tuple[Path, str]:
    bin_dir = venv_dir / "bin"
    site_dir = venv_dir / "lib" / "python3.13" / "site-packages"
    bin_dir.mkdir(parents=True, exist_ok=True)
    site_dir.mkdir(parents=True, exist_ok=True)
    py_bin = bin_dir / "python"
    py_bin.symlink_to(Path(sys.executable).resolve())
    real_site = next(p for p in sys.path if "site-packages" in p)
    src_root = Path(__file__).resolve().parent.parent / "src"
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {Path(sys.executable).resolve().parent}\ninclude-system-site-packages = true\nversion = 3.13.0\n",
        encoding="utf-8",
    )
    (site_dir / "_base_env.pth").write_text(f"{src_root}\n{real_site}\n", encoding="utf-8")

    mod_path = site_dir / f"{mod_name}.py"
    mod_path.write_text(mod_src, encoding="utf-8")
    mod_bytes = mod_path.read_bytes()
    mod_sha = hashlib.sha256(mod_bytes).hexdigest()
    b64_sha = (
        base64.urlsafe_b64encode(hashlib.sha256(mod_bytes).digest()).rstrip(b"=").decode("ascii")
    )

    dist_pkg = pkg_name.replace("-", "_")
    dist_info = site_dir / f"{dist_pkg}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        f"[bathos.parity_metrics]\n{ep_name} = {mod_name}:{ep_name}\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        f"{mod_name}.py,sha256={b64_sha},{len(mod_bytes)}\n",
        encoding="utf-8",
    )
    if editable:
        (dist_info / "direct_url.json").write_text(
            json.dumps({"url": f"file://{site_dir}", "dir_info": {"editable": True}}),
            encoding="utf-8",
        )
    elif wheel_sha256 is not None:
        (dist_info / "direct_url.json").write_text(
            json.dumps(
                {
                    "url": f"file:///wheels/{dist_pkg}-{version}-py3-none-any.whl",
                    "archive_info": {"hashes": {"sha256": wheel_sha256}},
                }
            ),
            encoding="utf-8",
        )
    if tamper_after:
        mod_path.write_text(mod_src + "\n# tampered\n", encoding="utf-8")
    return py_bin, mod_sha


def _build_chai_record(tmp_path: Path, *, allow_reflection_bug: bool = False) -> dict[str, Any]:
    target_repo = tmp_path / "chai-lab"
    head = _init_git_repo(
        target_repo, slug="chai-port", remote_url="https://github.com/chaidiscovery/chai-lab.git"
    )
    rec_dir = tmp_path / "chai-parity-records" / "chai1-trunk-v1"
    metrics_dir = rec_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    (rec_dir.parent / ".bth.toml").write_text('[project]\nslug = "chai-port"\n', encoding="utf-8")
    src = _CHAI_METRICS_SRC
    if allow_reflection_bug:
        src = src.replace(
            "d = 1.0 if allow_reflection else (1.0 if np.linalg.det(vt.T @ u.T) >= 0.0 else -1.0)",
            "d = 1.0  # planted reflection bug ignores allow_reflection",
        )
    metric_file = metrics_dir / "chai_metrics.py"
    metric_file.write_text(src, encoding="utf-8")
    metric_sha = hashlib.sha256(metric_file.read_bytes()).hexdigest()

    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    _seed_chai_judgements(store)
    seed_default_test_registry(store)
    env_blob = {
        "schema": "bathos.env_blob/1",
        "env_completeness": "complete",
        "python_version": sys.version.split()[0],
        "numpy_version": np.__version__,
        "packages": {"numpy": np.__version__},
    }
    env_sha = ParityStore(store).put_bytes(json.dumps(env_blob, sort_keys=True).encode("utf-8"))

    decl_text = f'''[parity]
schema_version = "1.0.0"
record_id = "chai1-trunk-v1"
prong = "reimplementation"
layer_under_test = "module"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
prior_runs = []
badge_min_tier = "toy"

[implementation]
name = "chai-port"
repo = "{target_repo.as_posix()}"
licence = "Apache-2.0"

[[reference]]
id = "ref-upstream"
role = "comparator"
kind = "upstream_live"
licence = "Apache-2.0"

[reference.identity]
repo = "https://github.com/chaidiscovery/chai-lab"
commit = "{TEST_UPSTREAM_COMMIT}"

[registry]
registry_id = "{TEST_REGISTRY_ID}"
drift_status_max_age_days = 30

[[component]]
id = "trunk"
kind = "module"
parent = ""
seam = {{ adapter = "python_callable", locator = "chai_port.model:run" }}

[[assumption]]
id = "assump-float32"
text = "Pair embedding cosine and Kabsch RMSD are evaluated at float32 trunk outputs."
load_bearing = true
status = "probed"
evidence = "Verified finite float32 outputs on production-shape fixtures."

[[use]]
id = "trunk_embedding_cosine"
purpose = "Pair embeddings agree directionally across structures"
output_type = "scores"
quantity = "pair_embedding"
parity_kind = "association"
pairing_unit = "unmasked_structure_block"
min_n = 16
interval = "plugin"
threshold = 0.995
alpha = 0.05
multiplicity = "holm"
judgement_id = "jdg_aa11223344556677"
negative_control = {{ kind = "mutant", impl = "nc/mutants.py:flip_pair_sign@{"1a" * 32}", expect = "fail" }}
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[use.metric]
id = "cosine_similarity"
source = "file_pinned"
impl = "file:metrics/chai_metrics.py:cosine_similarity@{metric_sha}"
file = "metrics/chai_metrics.py"
attr = "cosine_similarity"
sha256 = "{metric_sha}"
stochastic = true
pooling_layout = "concat_axis0"

[use.metric.kwargs]
array_key = "pair_z"
mask_key = "pair_mask"
eps = 1e-12
n_boot = 2500

[[use]]
id = "coords_kabsch_rmsd"
purpose = "3D coordinates agree up to rigid SE(3) alignment within 0.05 A"
output_type = "structures"
quantity = "atom_coordinates_angstrom"
parity_kind = "approximate"
quality_metric = "kabsch_rmsd_angstrom"
quality_budget = {{ atol = 0.05, rtol = 0.0 }}
gained_quantity = "cross_framework_fp32_eval"
gained_measurement = "wall_clock_ms"
judgement_id = "jdg_bb11223344556677"
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[[use.negative_controls]]
id = "nc_perturb_0p25A"
kind = "mutant"
impl = "nc/mutants.py:perturb_coords_0p25A@{"2a" * 32}"
expect = "fail"

[[use.negative_controls]]
id = "nc_reflect_chirality"
kind = "mutant"
impl = "nc/mutants.py:reflect_chirality@{"3a" * 32}"
expect = "fail"

[use.metric]
id = "kabsch_rmsd"
source = "file_pinned"
impl = "file:metrics/chai_metrics.py:kabsch_rmsd@{metric_sha}"
file = "metrics/chai_metrics.py"
attr = "kabsch_rmsd"
sha256 = "{metric_sha}"
stochastic = false
pooling_layout = "concat_axis0"

[use.metric.kwargs]
coord_key = "atom_pos"
mask_key = "atom_mask"
allow_reflection = false
min_valid_atoms = 3
eps = 1e-12

[[cell_plan]]
use_id = "trunk_embedding_cosine"
component_id = "trunk"
knob_setting = {{}}
axis_value = "default"
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"

[[cell_plan]]
use_id = "coords_kabsch_rmsd"
component_id = "trunk"
knob_setting = {{}}
axis_value = "default"
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"

[environment]
pool_critical = ["python_version", "numpy_version"]
frameworks = {{ ours = ["none"], reference = ["none"] }}
'''
    decl_path = rec_dir / "chai1_trunk.parity.bth.toml"
    decl_path.write_text(decl_text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store, repo_root=target_repo)
    parsed_decl = tomllib.loads(decl_text)

    cid_cos = compute_cell_id("trunk", "trunk_embedding_cosine", {}, "default", "toy", "fixture")
    cid_rmsd = compute_cell_id("trunk", "coords_kabsch_rmsd", {}, "default", "toy", "fixture")

    # 2 runs for cosine_similarity (8 + 8 = 16 structures) to verify concat_axis0 ND pooling
    rng = np.random.default_rng(42)
    pair_ref_1 = rng.normal(size=(8, 4, 4, 6)).astype(np.float32)
    pair_ref_2 = rng.normal(size=(8, 4, 4, 6)).astype(np.float32)
    mask_1 = np.ones((8, 4, 4), dtype=bool)
    mask_2 = np.ones((8, 4, 4), dtype=bool)
    pair_ours_1 = pair_ref_1 + 1e-3 * rng.normal(size=pair_ref_1.shape).astype(np.float32)
    pair_ours_2 = pair_ref_2 + 1e-3 * rng.normal(size=pair_ref_2.shape).astype(np.float32)

    for run_id, po, pr, mk in (
        ("r-cos-1", pair_ours_1, pair_ref_1, mask_1),
        ("r-cos-2", pair_ours_2, pair_ref_2, mask_2),
    ):
        _write_terminal_run(cat, decl_path, run_id, env_blob_sha=env_sha)
        oa = {"pair_z": po, "pair_mask": mk}
        ra = {"pair_z": pr, "pair_mask": mk}
        write_cell_evidence(
            store=store,
            record_id="chai1-trunk-v1",
            cell_id=cid_cos,
            run_id=run_id,
            ours_arrays=oa,
            reference_arrays=ra,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=_matching_calls(oa, ra, store=store, run_id=run_id),
            witnesses={
                "reference_checkout": {
                    "commit": TEST_UPSTREAM_COMMIT,
                    "dirty": False,
                    "status": "ok",
                }
            },
            ref_env_blob_sha256=env_sha,
        )

    # Non-collinear 3D atoms rotated by proper SO(3) rotation + tiny 0.005 A noise
    theta = 0.7
    rot = np.array(
        [
            [np.cos(theta), -np.sin(theta), 0.0],
            [np.sin(theta), np.cos(theta), 0.0],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    base_atoms = np.array(
        [
            [0.0, 0.0, 0.0],
            [1.5, 0.0, 0.0],
            [0.5, 1.4, 0.2],
            [0.2, 0.3, 1.7],
            [2.0, 1.1, 0.9],
        ],
        dtype=np.float64,
    )
    ref_coords = np.stack([base_atoms + i * 0.1 for i in range(4)], axis=0).astype(np.float32)
    ours_coords = (
        ref_coords @ rot.T
        + np.array([1.0, -2.0, 0.5], dtype=np.float32)
        + 0.002 * rng.normal(size=ref_coords.shape)
    ).astype(np.float32)
    atom_mask = np.ones((4, 5), dtype=bool)
    _write_terminal_run(cat, decl_path, "r-rmsd-1", env_blob_sha=env_sha)
    oa_rmsd = {"atom_pos": ours_coords, "atom_mask": atom_mask}
    ra_rmsd = {"atom_pos": ref_coords, "atom_mask": atom_mask}
    write_cell_evidence(
        store=store,
        record_id="chai1-trunk-v1",
        cell_id=cid_rmsd,
        run_id="r-rmsd-1",
        ours_arrays=oa_rmsd,
        reference_arrays=ra_rmsd,
        input_sha256={"ours": ["b" * 64], "reference": ["b" * 64]},
        compared_calls=_matching_calls(oa_rmsd, ra_rmsd, store=store, run_id="r-rmsd-1"),
        witnesses={
            "reference_checkout": {"commit": TEST_UPSTREAM_COMMIT, "dirty": False, "status": "ok"}
        },
        ref_env_blob_sha256=env_sha,
    )

    # Planted-defect negative controls (G23)
    _write_terminal_run(cat, decl_path, "r-nc-cos")
    pair_ref_all = np.concatenate([pair_ref_1, pair_ref_2], axis=0)
    mask_all = np.concatenate([mask_1, mask_2], axis=0)
    nc_cos_o = {"pair_z": -pair_ref_all, "pair_mask": mask_all}
    nc_cos_r = {"pair_z": pair_ref_all, "pair_mask": mask_all}
    write_negative_control_evidence(
        store=store,
        record_id="chai1-trunk-v1",
        use_id="trunk_embedding_cosine",
        run_id="r-nc-cos",
        actor=_ACTOR_NC,
        ours_arrays=nc_cos_o,
        reference_arrays=nc_cos_r,
        compared_calls=_matching_calls(nc_cos_o, nc_cos_r, store=store, run_id="r-nc-cos"),
    )

    _write_terminal_run(cat, decl_path, "r-nc-perturb")
    nc_p_o = {
        "atom_pos": (ref_coords + np.array([0.0, 0.0, 0.0], dtype=np.float32)),
        "atom_mask": atom_mask,
    }
    nc_p_o["atom_pos"][:, 0, 0] += 0.65
    write_negative_control_evidence(
        store=store,
        record_id="chai1-trunk-v1",
        use_id="coords_kabsch_rmsd",
        nc_id="nc_perturb_0p25A",
        run_id="r-nc-perturb",
        actor=_ACTOR_NC,
        ours_arrays=nc_p_o,
        reference_arrays=ra_rmsd,
        compared_calls=_matching_calls(nc_p_o, ra_rmsd, store=store, run_id="r-nc-perturb"),
    )

    _write_terminal_run(cat, decl_path, "r-nc-reflect")
    nc_ref_o = {"atom_pos": ref_coords.copy(), "atom_mask": atom_mask}
    nc_ref_o["atom_pos"][..., 2] *= -1.0
    write_negative_control_evidence(
        store=store,
        record_id="chai1-trunk-v1",
        use_id="coords_kabsch_rmsd",
        nc_id="nc_reflect_chirality",
        run_id="r-nc-reflect",
        actor=_ACTOR_NC,
        ours_arrays=nc_ref_o,
        reference_arrays=ra_rmsd,
        compared_calls=_matching_calls(nc_ref_o, ra_rmsd, store=store, run_id="r-nc-reflect"),
    )

    return {
        "tmp_path": tmp_path,
        "decl_path": decl_path,
        "metric_file": metric_file,
        "metric_sha": metric_sha,
        "store": store,
        "cat": cat,
        "head": head,
        "parsed_decl": parsed_decl,
        "cid_cos": cid_cos,
        "cid_rmsd": cid_rmsd,
    }


def test_chai_worked_example_end_to_end_and_portable_replay(tmp_path: Path) -> None:
    """AC-03, AC-04, AC-05, AC-06, AC-07, AC-09: Chai cosine_similarity + kabsch_rmsd full lifecycle."""
    env = _build_chai_record(tmp_path)
    dp: Path = env["decl_path"]
    store: Path = env["store"]
    cat: Path = env["cat"]

    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    res = g.result
    cells = {c["use_id"]: c for c in res["cells"]}
    assert cells["trunk_embedding_cosine"]["verdict"] == "pass", cells["trunk_embedding_cosine"]
    assert cells["trunk_embedding_cosine"]["metric_values"]["n"] == 16
    assert 0.0 <= cells["trunk_embedding_cosine"]["metric_values"]["p_value"] <= 1.0
    assert cells["coords_kabsch_rmsd"]["verdict"] == "pass", cells["coords_kabsch_rmsd"]
    assert cells["coords_kabsch_rmsd"]["metric_values"]["n"] == 4

    assert "declared_metrics" in res
    assert "declared_metrics_sha256" in res["grade_inputs"]
    assert "scipy_version" not in res["grade_inputs"]["comparison_backend"]

    # Flat multi-NC paths exist
    nc1, _ = _nc_path(
        ParityStore(store), "chai1-trunk-v1", "coords_kabsch_rmsd", nc_id="nc_perturb_0p25A"
    )
    nc2, _ = _nc_path(
        ParityStore(store), "chai1-trunk-v1", "coords_kabsch_rmsd", nc_id="nc_reflect_chirality"
    )
    assert nc1.is_file() and nc2.is_file()

    rep_path, rep = build_parity_report(
        g.result_path, decl_path=dp, parity_store=store, catalog_dir=cat
    )
    assert "sha256-pinned metric" in rep["badge"]["t1"]
    assert "plugin metric" not in rep["badge"]["t1"]
    assert "sha256-pinned metric" not in rep["badge"]["t0"]
    assert "plugin metric" not in rep["badge"]["t0"]

    t3 = json.loads(ParityStore(store).get_bytes(rep["bundle_sha256"]).decode("utf-8"))
    assert len(t3["metric_artifacts"]) == 2
    assert all(a["status"] == "present" for a in t3["metric_artifacts"])

    audit = audit_parity_record(
        "chai1-trunk-v1",
        decl_path=dp,
        parity_store=store,
        catalog_dir=cat,
        result_path=g.result_path,
        report_path=rep_path,
        track_run=False,
    )
    assert audit["breaks"] == [], audit["breaks"]

    # Portable export -> clean-shell import -> verify
    tar_path = tmp_path / "chai.tar"
    export_portable_record(
        rep_path,
        tar_path,
        result_path=g.result_path,
        decl_path=dp,
        parity_store=store,
        catalog_dir=cat,
    )
    imp_store = tmp_path / "imp_store"
    imp_out = tmp_path / "imp_out"
    imp = import_portable_record(tar_path, parity_store=imp_store, out_dir=imp_out)
    assert imp["verified"] is True
    assert imp["result_verified"] is True


def test_nc13_multi_nc_second_control_silent_pass_fails_g23(tmp_path: Path) -> None:
    """NC-13: If nc_reflect_chirality passes silently (allow_reflection bug), overall G23 fails."""
    env = _build_chai_record(tmp_path, allow_reflection_bug=True)
    g = grade_parity_record(
        env["decl_path"], parity_store=env["store"], catalog_dir=env["cat"], track_run=False
    )
    cells = {c["use_id"]: c for c in g.result["cells"]}
    assert cells["coords_kabsch_rmsd"]["verdict"] == "inconclusive"
    assert "use_not_discriminated" in cells["coords_kabsch_rmsd"]["flags"]


def test_nc01_nc02_schema_validation_gates() -> None:
    """NC-01, NC-02, AC-01: Forbidden custom metrics on exact kinds, bad kwargs, conflicting NC fields, unpinned entry_point."""
    base = tomllib.loads(render_test_declaration("schema-nc-v1", impl_name="aminx"))
    # NC-01: custom metric under bitwise / within_tolerance / behavioural
    for kind in ("bitwise", "within_tolerance", "behavioural"):
        d = json.loads(json.dumps(base))
        d["use"][0]["parity_kind"] = kind
        if kind == "behavioural":
            d["use"][0]["decision_function"] = "pkg.mod:dec"
            d["use"][0]["threshold"] = 1.0
        d["use"][0]["metric"] = {
            "id": "custom",
            "source": "file_pinned",
            "impl": f"file:m.py:fn@{'a' * 64}",
        }
        codes = {i.code for i in validate_declaration(d)}
        assert "G10_METRIC_FORBIDDEN_FOR_KIND" in codes

    # NC-02a: reserved key in kwargs
    d2 = json.loads(json.dumps(base))
    d2["use"][0]["parity_kind"] = "approximate"
    d2["use"][0].update(
        {
            "quality_metric": "rmsd",
            "quality_budget": {"atol": 0.1},
            "gained_quantity": "q",
            "gained_measurement": "m",
        }
    )
    d2["use"][0]["metric"] = {
        "id": "rmsd",
        "source": "file_pinned",
        "impl": f"file:m.py:fn@{'a' * 64}",
        "kwargs": {"seed": 123},
    }
    assert "G01_RESERVED_METRIC_KWARG" in {i.code for i in validate_declaration(d2)}

    # NC-02b: TOML datetime and NaN in kwargs
    d3 = json.loads(json.dumps(d2))
    d3["use"][0]["metric"]["kwargs"] = {"when": datetime.now(UTC).date()}
    assert "G01_INVALID_METRIC_KWARG_TYPE" in {i.code for i in validate_declaration(d3)}

    d4 = json.loads(json.dumps(d2))
    d4["use"][0]["metric"]["kwargs"] = {"eps": float("nan")}
    assert "G01_INVALID_METRIC_KWARG_TYPE" in {i.code for i in validate_declaration(d4)}

    # NC-02c: both negative_control and negative_controls -> G01_CONFLICTING_FIELDS
    d5 = json.loads(json.dumps(base))
    d5["use"][0]["negative_controls"] = [
        {"id": "nc1", "kind": "mutant", "impl": "m.py:f@abc", "expect": "fail"}
    ]
    assert "G01_CONFLICTING_FIELDS" in {i.code for i in validate_declaration(d5)}

    # NC-02d: neither -> G01_MISSING_FIELD
    d6 = json.loads(json.dumps(base))
    d6["use"][0].pop("negative_control")
    assert "G01_MISSING_FIELD" in {i.code for i in validate_declaration(d6)}

    # Unpinned entry_point in confirmatory mode -> G01_UNPINNED_METRIC
    d7 = json.loads(json.dumps(d2))
    d7["use"][0]["metric"] = {
        "id": "m",
        "source": "entry_point",
        "package": "p",
        "version": "1.0.0",
        "impl": "mod:fn",
    }
    assert "G01_UNPINNED_METRIC" in {i.code for i in validate_declaration(d7)}


def test_nc03_nc04_nc05_nc06_nc07_nc08_sandbox_and_ast_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NC-03..NC-08: Boundary isolation, traversal/symlink, AST blocklist, tamper, PYTHONPATH ignore, read-only & NaN."""
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    (rec_dir / ".bth.toml").write_text('[project]\nslug = "chai-port"\n', encoding="utf-8")
    (rec_dir / "metrics").mkdir()
    x = np.array([[1.0, 2.0, 3.0]], dtype=np.float32)

    def _pin(src: str, name: str = "m.py") -> tuple[str, str]:
        p = rec_dir / "metrics" / name
        p.write_text(src, encoding="utf-8")
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        return f"file:metrics/{name}:fn@{sha}", sha

    # NC-03: forbidden target repo / evidence script / hardlink / git remote
    target_dir = tmp_path / "target_repo"
    _init_git_repo(target_dir, remote_url="https://github.com/org/target.git")
    ev_dir = tmp_path / "ev"
    ev_dir.mkdir()
    ev_script = ev_dir / "run_ev.py"
    ev_script.write_text("print('hi')\n", encoding="utf-8")
    impl_ev, _ = _pin("def fn(o, r, **_k):\n    return {'value': 0.0}\n", "copy_ev.py")
    # Same content as ev_script -> SHA alias
    same_as_ev = rec_dir / "metrics" / "alias_ev.py"
    same_as_ev.write_bytes(ev_script.read_bytes())
    alias_sha = hashlib.sha256(same_as_ev.read_bytes()).hexdigest()
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_BOUNDARY_VIOLATION"):
        run_plugin_metric_subprocess(
            impl=f"file:metrics/alias_ev.py:fn@{alias_sha}",
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            evidence_script_paths=[ev_script],
            require_ci=False,
        )
    # Matching git remote
    rec_clone = tmp_path / "rec_clone"
    _init_git_repo(rec_clone, remote_url="git@github.com:org/target.git")
    (rec_clone / "metrics").mkdir()
    clone_m = rec_clone / "metrics" / "m.py"
    clone_m.write_text("def fn(o, r, **_k):\n    return {'value': 0.0}\n", encoding="utf-8")
    clone_sha = hashlib.sha256(clone_m.read_bytes()).hexdigest()
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_BOUNDARY_VIOLATION"):
        run_plugin_metric_subprocess(
            impl=f"file:metrics/m.py:fn@{clone_sha}",
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_clone,
            target_repo_roots=[target_dir],
            require_ci=False,
        )

    # NC-04: path traversal and symlink escape
    outside = tmp_path / "outside.py"
    outside.write_text("def fn(o, r, **_k):\n    return {'value': 0.0}\n", encoding="utf-8")
    out_sha = hashlib.sha256(outside.read_bytes()).hexdigest()
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_INVALID_IMPL"):
        run_plugin_metric_subprocess(
            impl=f"file:../outside.py:fn@{out_sha}",
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )
    sym_p = rec_dir / "metrics" / "sym.py"
    sym_p.symlink_to(outside)
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_BOUNDARY_VIOLATION"):
        run_plugin_metric_subprocess(
            impl=f"file:metrics/sym.py:fn@{out_sha}",
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )

    # NC-05: AST & import & Phase-B call audit refusals
    for bad_src, expected_code in (
        (
            "from . import helper\ndef fn(o, r):\n    return {'value': 0.0}\n",
            "G12_PLUGIN_DISALLOWED_IMPORT",
        ),
        (
            "import torch\ndef fn(o, r):\n    return {'value': 0.0}\n",
            "G12_PLUGIN_DISALLOWED_IMPORT",
        ),
        (
            "import warnings\ndef fn(o, r):\n    return {'value': 0.0}\n",
            "G12_PLUGIN_DISALLOWED_IMPORT",
        ),
        (
            "def fn(o, r):\n    x = ().__class__\n    return {'value': 0.0}\n",
            "G12_PLUGIN_UNSAFE_AST",
        ),
        (
            "def fn(o, r):\n    s = '{0}'.format(1)\n    return {'value': 0.0}\n",
            "G12_PLUGIN_UNSAFE_AST",
        ),
        ("def fn(o, r):\n    return {'value': float(o.__sizeof__())}\n", "G12_PLUGIN_UNSAFE_AST"),
        ("def fn(o, r):\n    return {'value': float(len(vars()))}\n", "G12_PLUGIN_UNSAFE_AST"),
        (
            "def fn(o, r):\n    return {'value': 0.0, 'x': fn.__code__.co_code}\n",
            "G12_PLUGIN_UNSAFE_AST",
        ),
    ):
        bad_impl, _ = _pin(bad_src, "bad_ast.py")
        with pytest.raises(ParityValidationError, match=expected_code):
            run_plugin_metric_subprocess(
                impl=bad_impl,
                metric_id="m",
                ours_arrays={"a": x},
                ref_arrays={"a": x},
                record_root=rec_dir,
                require_ci=False,
            )

    # Phase-B audit hook: even if open() wasn't caught by AST? (AST bans `open`, so test ctypes/os/etc. unavailable or sneaky)
    # Also test invalid signature -> G12_PLUGIN_SIGNATURE_ERROR
    bad_sig_impl, _ = _pin("def fn(only_one):\n    return {'value': 0.0}\n", "bad_sig.py")
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_SIGNATURE_ERROR"):
        run_plugin_metric_subprocess(
            impl=bad_sig_impl,
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )

    # NC-06: 1-byte tamper of file_pinned -> G12_PLUGIN_REFUSED
    good_impl, _ = _pin("def fn(o, r, **_k):\n    return {'value': 0.0}\n", "tamper.py")
    (rec_dir / "metrics" / "tamper.py").write_text(
        "def fn(o, r, **_k):\n    return {'value': 1.0}\n", encoding="utf-8"
    )
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_REFUSED"):
        run_plugin_metric_subprocess(
            impl=good_impl,
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )

    # NC-07: Attacker exports PYTHONPATH=/tmp/evil -> ignored by -E -s -P
    evil = tmp_path / "evil_site"
    evil.mkdir()
    (evil / "numpy.py").write_text("raise RuntimeError('SHADOWED')\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(evil))
    clean_impl, _ = _pin(
        "import numpy as np\ndef fn(o, r, **_k):\n    return {'value': float(np.mean(o['a']))}\n",
        "clean.py",
    )
    res_clean = run_plugin_metric_subprocess(
        impl=clean_impl,
        metric_id="m",
        ours_arrays={"a": x},
        ref_arrays={"a": x},
        record_root=rec_dir,
        require_ci=False,
    )
    assert res_clean["value"] == pytest.approx(2.0)

    # NC-08: In-place mutation of read-only array refused; NaN return refused
    mut_impl, _ = _pin(
        "def fn(o, r, **_k):\n    o['a'][0, 0] = 99.0\n    return {'value': 0.0}\n", "mut.py"
    )
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_REFUSED"):
        run_plugin_metric_subprocess(
            impl=mut_impl,
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )
    nan_impl, _ = _pin("def fn(o, r, **_k):\n    return {'value': float('nan')}\n", "nan_m.py")
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_REFUSED"):
        run_plugin_metric_subprocess(
            impl=nan_impl,
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
            require_ci=False,
        )


def test_nc09_degeneracy_min_n_parity_metric_error_and_ref_scale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NC-09, AC-04, RW2: Non-finite short-circuit, asymmetric/bad mask, min_n, collinear coords, ParityMetricError, grader ref_scale."""
    rec_dir = tmp_path / "rec"
    (rec_dir / "metrics").mkdir(parents=True)
    m_p = rec_dir / "metrics" / "chai_metrics.py"
    m_p.write_text(_CHAI_METRICS_SRC, encoding="utf-8")
    m_sha = hashlib.sha256(m_p.read_bytes()).hexdigest()

    use_kabsch = {
        "id": "kabsch",
        "parity_kind": "approximate",
        "quality_metric": "rmsd",
        "quality_budget": {"atol": 0.05, "rtol": 0.0},
        "metric": {
            "id": "kabsch_rmsd",
            "source": "file_pinned",
            "impl": f"file:metrics/chai_metrics.py:kabsch_rmsd@{m_sha}",
            "kwargs": {"coord_key": "atom_pos", "mask_key": "atom_mask"},
        },
        "min_n": 3,
    }
    good_coords = np.array(
        [[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]], dtype=np.float32
    )

    # NaN input -> degenerate_capture before plugin runs
    nan_coords = good_coords.copy()
    nan_coords[0, 0, 0] = np.nan
    ev_nan = evaluate_approximate_kind(
        use=use_kabsch,
        ours_arrays={"atom_pos": nan_coords},
        ref_arrays={"atom_pos": good_coords},
        record_root=rec_dir,
    )
    assert ev_nan["verdict"] == "inconclusive"
    assert ev_nan["flags"] == ["degenerate_capture"]

    # Unilateral mask -> statistic_undefined
    ev_umask = evaluate_approximate_kind(
        use=use_kabsch,
        ours_arrays={"atom_pos": good_coords, "atom_mask": np.ones((1, 4), dtype=bool)},
        ref_arrays={"atom_pos": good_coords},
        record_root=rec_dir,
    )
    assert ev_umask["verdict"] == "inconclusive"
    assert ev_umask["flags"] == ["statistic_undefined"]

    # Non-boolean {0, 2} mask -> statistic_undefined
    ev_badmask = evaluate_approximate_kind(
        use=use_kabsch,
        ours_arrays={"atom_pos": good_coords, "atom_mask": np.full((1, 4), 2, dtype=np.int32)},
        ref_arrays={"atom_pos": good_coords, "atom_mask": np.full((1, 4), 2, dtype=np.int32)},
        record_root=rec_dir,
    )
    assert ev_badmask["verdict"] == "inconclusive"
    assert ev_badmask["flags"] == ["statistic_undefined"]

    # Collinear coordinates -> statistic_undefined
    collinear = np.array(
        [[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [2.0, 0.0, 0.0], [3.0, 0.0, 0.0]]], dtype=np.float32
    )
    ev_col = evaluate_approximate_kind(
        use=use_kabsch,
        ours_arrays={"atom_pos": collinear},
        ref_arrays={"atom_pos": good_coords},
        record_root=rec_dir,
    )
    assert ev_col["verdict"] == "inconclusive"
    assert ev_col["flags"] == ["statistic_undefined"]

    # n=1 < min_n=3 -> statistic_undefined
    ev_min_n = evaluate_approximate_kind(
        use=use_kabsch,
        ours_arrays={"atom_pos": good_coords},
        ref_arrays={"atom_pos": good_coords},
        record_root=rec_dir,
    )
    assert ev_min_n["verdict"] == "inconclusive"
    assert ev_min_n["flags"] == ["statistic_undefined"]

    # ParityMetricError -> inconclusive (statistic_undefined)
    monkeypatch.setattr(
        "bathos.parity.grader_kinds.run_plugin_metric_subprocess",
        lambda **_kw: (_ for _ in ()).throw(ParityMetricError("bad math")),
    )
    ev_pme = evaluate_non_exact_kind(
        parity_kind="association",
        use={
            "id": "u",
            "parity_kind": "association",
            "threshold": 0.9,
            "metric": {
                "id": "m",
                "source": "file_pinned",
                "impl": f"file:metrics/chai_metrics.py:cosine_similarity@{m_sha}",
            },
        },
        ours_arrays={"pair_z": np.ones((4, 2, 2, 3), dtype=np.float32)},
        ref_arrays={"pair_z": np.ones((4, 2, 2, 3), dtype=np.float32)},
        record_root=rec_dir,
    )
    assert ev_pme["verdict"] == "inconclusive"
    assert ev_pme["flags"] == ["statistic_undefined"]

    # RW2: Grader computes ref_scale itself (ignores spoofed plugin bound) and straddle -> inconclusive
    monkeypatch.setattr(
        "bathos.parity.grader_kinds.run_plugin_metric_subprocess",
        lambda **_kw: {"value": 0.4, "ci_low": 0.2, "ci_high": 0.8, "bound": 999.0, "n": 4},
    )
    ev_straddle = evaluate_approximate_kind(
        use={
            "id": "u",
            "parity_kind": "approximate",
            "quality_metric": "rmsd",
            "quality_budget": {"atol": 0.5, "rtol": 0.0},
            "metric": {
                "id": "kabsch",
                "source": "file_pinned",
                "impl": f"file:metrics/chai_metrics.py:kabsch_rmsd@{m_sha}",
            },
        },
        ours_arrays={"atom_pos": good_coords},
        ref_arrays={"atom_pos": good_coords},
        record_root=rec_dir,
    )
    assert ev_straddle["verdict"] == "inconclusive"


def test_entry_point_pinning_record_withheld_and_cross_host_ulp_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-02, AC-05, AC-06, AC-07, B4, RW1, NC-06, NC-10: entry_point lifecycle, withheld_shas, env_blobs, ULP replay."""
    venv_dir = tmp_path / "ep_venv"
    ep_src = (
        "import numpy as np\n"
        "def ep_corr(ours, ref, **_kw):\n"
        "    a = np.asarray(ours['scores'], dtype=np.float64).ravel()\n"
        "    b = np.asarray(ref['scores'], dtype=np.float64).ravel()\n"
        "    r = float(np.corrcoef(a, b)[0, 1])\n"
        "    return {'value': r, 'ci_low': max(-1.0, r - 0.02), 'ci_high': min(1.0, r + 0.02), 'p_value': 0.001, 'n': int(a.size)}\n"
    )
    py_bin, ep_sha = _create_temp_venv_with_ep(venv_dir, mod_src=ep_src, wheel_sha256="9a" * 32)
    # Run tests with sys.executable pointing to our temp venv & fresh entry_points
    monkeypatch.setattr(sys, "executable", str(py_bin))
    monkeypatch.syspath_prepend(str(venv_dir / "lib" / "python3.13" / "site-packages"))

    target_repo = tmp_path / "target"
    _init_git_repo(target_repo, slug="chai-port")
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    (rec_dir / ".bth.toml").write_text('[project]\nslug = "chai-port"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    _seed_chai_judgements(store)
    seed_default_test_registry(store)

    # env_blob with matching package version
    env_blob_ok = {
        "schema": "bathos.env_blob/1",
        "env_completeness": "complete",
        "python_version": sys.version.split()[0],
        "numpy_version": np.__version__,
        "packages": {"chai-parity-metrics": "0.2.1", "numpy": np.__version__},
    }
    env_sha_ok = ParityStore(store).put_bytes(
        json.dumps(env_blob_ok, sort_keys=True).encode("utf-8")
    )

    decl_text = f'''[parity]
schema_version = "1.0.0"
record_id = "ep-demo-v1"
prong = "reimplementation"
layer_under_test = "module"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
prior_runs = []
badge_min_tier = "toy"

[implementation]
name = "chai-port"
repo = "{target_repo.as_posix()}"
licence = "Apache-2.0"

[[reference]]
id = "ref-upstream"
role = "comparator"
kind = "upstream_live"
licence = "Apache-2.0"

[reference.identity]
repo = "https://github.com/chaidiscovery/chai-lab"
commit = "{TEST_UPSTREAM_COMMIT}"

[registry]
registry_id = "{TEST_REGISTRY_ID}"
drift_status_max_age_days = 30

[[component]]
id = "trunk"
kind = "module"
parent = ""
seam = {{ adapter = "python_callable", locator = "chai_port.model:run" }}

[[assumption]]
id = "assump-float32"
text = "Entry-point association check evaluated on production-shape scores."
load_bearing = true
status = "probed"
evidence = "Verified finite float32 outputs on production-shape fixtures."

[[use]]
id = "ep_use"
purpose = "Entry-point association check"
output_type = "scores"
quantity = "scores"
parity_kind = "association"
pairing_unit = "items"
min_n = 4
interval = "plugin"
threshold = 0.9
alpha = 0.05
multiplicity = "none"
judgement_id = "jdg_aa11223344556677"
negative_control = {{ kind = "mutant", impl = "nc.py:m@{"1a" * 32}", expect = "fail" }}
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[use.metric]
id = "ep_corr"
source = "entry_point"
impl = "chai_ep_metrics:ep_corr@{ep_sha}"
package = "chai-parity-metrics[extra]"
version = "0.2.1"
entry_point = "ep_corr"
wheel_sha256 = "{"9a" * 32}"
requires_scipy = false

[[cell_plan]]
use_id = "ep_use"
component_id = "trunk"
knob_setting = {{}}
axis_value = "a"
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"

[environment]
pool_critical = ["python_version", "numpy_version"]
frameworks = {{ ours = ["none"], reference = ["none"] }}
'''
    dp = rec_dir / "ep_demo.parity.bth.toml"
    dp.write_text(decl_text, encoding="utf-8")
    declare_parity_record(dp, parity_store=store, repo_root=target_repo)
    cid = compute_cell_id("trunk", "ep_use", {}, "a", "toy", "fixture")
    x = np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float32)
    y = np.array([1.01, 2.0, 2.99, 4.01, 5.0], dtype=np.float32)
    _write_terminal_run(cat, dp, "r-ep", env_blob_sha=env_sha_ok)
    write_cell_evidence(
        store=store,
        record_id="ep-demo-v1",
        cell_id=cid,
        run_id="r-ep",
        ours_arrays={"scores": x},
        reference_arrays={"scores": y},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=_matching_calls({"scores": x}, {"scores": y}, store=store, run_id="r-ep"),
        witnesses={
            "reference_checkout": {"commit": TEST_UPSTREAM_COMMIT, "dirty": False, "status": "ok"}
        },
        ref_env_blob_sha256=env_sha_ok,
    )
    _write_terminal_run(cat, dp, "r-ep-nc")
    write_negative_control_evidence(
        store=store,
        record_id="ep-demo-v1",
        use_id="ep_use",
        run_id="r-ep-nc",
        actor=_ACTOR_NC,
        ours_arrays={"scores": -x},
        reference_arrays={"scores": x},
        compared_calls=_matching_calls(
            {"scores": -x}, {"scores": x}, store=store, run_id="r-ep-nc"
        ),
    )

    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert g.result["cells"][0]["verdict"] == "pass"
    rep_path, rep = build_parity_report(
        g.result_path, decl_path=dp, parity_store=store, catalog_dir=cat
    )
    assert "plugin metric" in rep["badge"]["t1"]
    assert "sha256-pinned metric" not in rep["badge"]["t1"]
    t3 = json.loads(ParityStore(store).get_bytes(rep["bundle_sha256"]).decode("utf-8"))
    assert t3["metric_artifacts"][0]["status"] == "metadata_only"

    # verify_parity_report & audit_parity_record accept metadata_only for metric_artifacts
    v = verify_parity_report(
        rep_path, result_path=g.result_path, decl_path=dp, parity_store=store, catalog_dir=cat
    )
    assert v["verified"] is True

    # NC-10: withholding active entry_point metric SHA fails closed in BOTH export and grade --verify
    with pytest.raises(PortableRecordError, match="METRIC_ARTIFACT_WITHHELD"):
        export_portable_record(
            rep_path,
            tmp_path / "fail.tar",
            result_path=g.result_path,
            decl_path=dp,
            parity_store=store,
            catalog_dir=cat,
            withheld_members={ep_sha: "try hide"},
        )
    with pytest.raises(Exception, match="METRIC_ARTIFACT_WITHHELD"):
        grade_parity_record(
            dp,
            parity_store=store,
            catalog_dir=cat,
            output_path=g.result_path,
            verify=True,
            withheld_shas=[ep_sha],
            track_run=False,
        )

    # B4: Cross-host replay with differing numpy_version & 5e-13 ULP drift passes; >1e-12 fails
    res_path = g.result_path
    stored_obj = json.loads(res_path.read_text(encoding="utf-8"))
    stored_obj["grade_inputs"]["comparison_backend"]["numpy_version"] = "0.0.1-other"
    stored_obj["cells"][0]["metric_values"]["value"] = (
        float(stored_obj["cells"][0]["metric_values"]["value"]) + 5e-13
    )
    res_path.write_bytes(serialize_result(stored_obj))
    gv = grade_parity_record(
        dp, parity_store=store, catalog_dir=cat, output_path=res_path, verify=True, track_run=False
    )
    assert gv.verified is True
    assert any(d["field"] == "numpy" for d in gv.environment_differs)

    stored_obj["cells"][0]["metric_values"]["value"] = (
        float(stored_obj["cells"][0]["metric_values"]["value"]) + 1e-6
    )
    res_path.write_bytes(serialize_result(stored_obj))
    with pytest.raises(Exception, match="regenerated bytes differ"):
        grade_parity_record(
            dp,
            parity_store=store,
            catalog_dir=cat,
            output_path=res_path,
            verify=True,
            track_run=False,
        )


def test_nc11_nc12_dual_display_cas_and_metric_ledger(tmp_path: Path) -> None:
    """NC-11, NC-12, AC-05, AC-08: Post-results kwargs edit routes to ROUTE_P; dual_display_result replays CAS; metric_ledger keys on (id, sha, kwargs_sha)."""
    env = _build_chai_record(tmp_path)
    dp: Path = env["decl_path"]
    store: Path = env["store"]
    cat: Path = env["cat"]
    old_sha = env["metric_sha"]

    # Grade baseline and register it (register_parity_record derives metric_ledger entries automatically)
    g1 = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    reg = register_parity_record(
        dp, result_path=g1.result_path, parity_store=store, catalog_dir=cat
    )
    derived = query_metrics_list(store, record_id="chai1-trunk-v1", include_seeds=False)
    assert len(derived) == 2
    by_use = {e["use_id"]: e for e in derived}
    p_cos = by_use["trunk_embedding_cosine"]
    assert p_cos["metric_impl_sha256"] == old_sha
    assert len(p_cos["kwargs_sha256"]) == 64

    # G18 precedent lookup matches (metric_id, metric_impl_sha256, kwargs_sha256)
    use_0 = tomllib.loads(dp.read_text(encoding="utf-8"))["use"][0]
    g18 = lookup_g18_precedent_data(
        store,
        precedent={"followed": ["cosine_similarity"], "departure_reason": ""},
        use=use_0,
    )
    assert g18["valid"] is True

    # Audit regression (item 3): mismatched sha256 or kwargs must NOT fall back to unkeyed metric_id
    use_diff_sha = json.loads(json.dumps(use_0))
    bad_sha = "f" * 64
    use_diff_sha["metric"]["sha256"] = bad_sha
    use_diff_sha["metric"]["impl"] = f"file:metrics/chai_metrics.py:cosine_similarity@{bad_sha}"
    g18_bad_sha = lookup_g18_precedent_data(
        store,
        precedent={"followed": ["cosine_similarity"], "departure_reason": ""},
        use=use_diff_sha,
    )
    assert g18_bad_sha["valid"] is False
    assert "cosine_similarity" in g18_bad_sha["followed_unresolved"]

    use_diff_kw = json.loads(json.dumps(use_0))
    use_diff_kw["metric"]["kwargs"]["n_boot"] = 9999
    g18_bad_kw = lookup_g18_precedent_data(
        store,
        precedent={"followed": ["cosine_similarity"], "departure_reason": ""},
        use=use_diff_kw,
    )
    assert g18_bad_kw["valid"] is False
    assert "cosine_similarity" in g18_bad_kw["followed_unresolved"]

    # NC-11: Post-results edit changing metric kwargs without amend -> G26 uncleared M
    # NC-12: Also overwrite disk chai_metrics.py for the new declaration; dual_display_result MUST still replay old CAS blob!
    new_src = _CHAI_METRICS_SRC + "\n# amended v2\n"
    env["metric_file"].write_text(new_src, encoding="utf-8")
    new_sha = hashlib.sha256(new_src.encode("utf-8")).hexdigest()
    new_text = (
        dp.read_text(encoding="utf-8")
        .replace(old_sha, new_sha)
        .replace("n_boot = 2500", "n_boot = 2600")
    )
    dp.write_text(new_text, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(hours=2))
    declare_parity_record(dp, parity_store=store, repo_root=tmp_path / "chai-lab")

    g2 = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert any(
        a["kind"] == "metric" and a["route"] == "P" and a["status"] == "uncleared"
        for a in g2.result["amendments"]
    )
    assert g2.result["dual_display_result"] is not None
    # Historical baseline reproduced from CAS even though disk chai_metrics.py changed!
    assert g2.result["dual_display_result"]["declaration_sha256"] == reg.declaration_sha256


def test_scipy_version_env_key_and_rw1_badge_fallback() -> None:
    """B4 & RW1: scipy_version in ENVIRONMENT_BACKEND_KEYS; RW1 legacy plugin_metric: True T1 fallback."""
    assert "scipy_version" in ENVIRONMENT_BACKEND_KEYS

    decl = tomllib.loads(render_test_declaration("rw1-badge-v1", impl_name="aminx"))
    cells = [
        {
            "cell_id": "0" * 16,
            "data_tier": "toy",
            "pairing": "fixture",
            "declared_kind": "association",
            "verdict": "pass",
            "metric_values": {"plugin_metric": True, "value": 0.95},
            "overlays": [],
        }
    ]
    cl, gts, cnts = compute_axes_and_clauses(
        declaration=decl,
        cells=cells,
        active_g_codes=ACTIVE_G_CODES,
        has_registered_declaration=True,
        knobs_uncovered=0,
    )
    body = {
        "record_id": "rw1-badge-v1",
        "standard_version": "1.0.0",
        "implementation": decl["implementation"],
        "reference": decl["reference"],
        "clauses": cl,
        "gates": gts,
        "cell_counts": cnts,
        "cells": cells,
        "evidence_runs": [],
        "as_of": "2026-12-01T00:00:00Z",
    }
    t1 = render_t1(body, "a" * 64)
    t0 = render_t0(body, hashlib.sha256(t1.encode("utf-8")).hexdigest())
    assert "plugin metric" in t1
    assert "sha256-pinned metric" not in t1
    assert "plugin metric" not in t0
    assert validate_badge(t0, t1, body) == []


def test_round2_audit_sandbox_rlimit_and_withheld_metric_audit(tmp_path: Path) -> None:
    """Round-1 audit regressions: operator.attrgetter PoC, stripped Phase-B builtins, RLIMIT_AS, and withheld metric_artifacts in audit."""
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    (rec_dir / ".bth.toml").write_text('[project]\nslug = "chai-port"\n', encoding="utf-8")
    (rec_dir / "metrics").mkdir()
    x = np.array([1.0, 2.0, 3.0], dtype=np.float32)

    def _pin(src: str, name: str) -> str:
        p = rec_dir / "metrics" / name
        p.write_text(src, encoding="utf-8")
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        return f"file:metrics/{name}:fn@{sha}"

    # 1a. operator.attrgetter + eval escape PoC blocked at import/AST gate
    poc_impl = _pin(
        "import operator\n"
        "def fn(o, r, **_k):\n"
        "    g = operator.attrgetter('__globals__')(fn)\n"
        "    b = operator.itemgetter('__builtins__')(g)\n"
        "    b['eval']('1+1')\n"
        "    return {'value': 1.0, 'ci_low': 1.0, 'ci_high': 1.0}\n",
        "poc_op.py",
    )
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_DISALLOWED_IMPORT"):
        run_plugin_metric_subprocess(
            impl=poc_impl,
            metric_id="fn",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
        )

    # 1b. Calling stripped builtins / blocked ops via indirect ref (builtins cleared in Phase B) fails
    # Also verify dangerous builtins cannot be invoked via functools/indirect exception introspection
    indirect_impl = _pin(
        "def fn(o, r, **_k):\n"
        "    return {'value': float(bytearray(5 * 1024 * 1024 * 1024)[0]), 'ci_low': 0.0, 'ci_high': 1.0}\n",
        "poc_rlimit.py",
    )
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_REFUSED.*MemoryError"):
        run_plugin_metric_subprocess(
            impl=indirect_impl,
            metric_id="fn",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=rec_dir,
        )

    # 2. audit_parity_record refuses T3 metric_artifacts with status='withheld'
    env = _build_chai_record(tmp_path / "chai_sub")
    dp = env["decl_path"]
    st = env["store"]
    ct = env["cat"]
    g = grade_parity_record(dp, parity_store=st, catalog_dir=ct, track_run=False)
    rep_path, rep = build_parity_report(
        g.result_path, decl_path=dp, parity_store=st, catalog_dir=ct
    )
    ps = ParityStore(st)
    t3 = json.loads(ps.get_bytes(rep["bundle_sha256"]).decode("utf-8"))
    t3["metric_artifacts"][0]["status"] = "withheld"
    t3["metric_artifacts"][0]["reason"] = "trying to withhold"
    new_bundle_sha = ps.put_bytes(json.dumps(t3, sort_keys=True).encode("utf-8"))
    rep_obj = json.loads(rep_path.read_text(encoding="utf-8"))
    rep_obj["bundle_sha256"] = new_bundle_sha
    rep_body = {k: v for k, v in rep_obj.items() if k != "badge"}
    h2 = hashlib.sha256(canonical_report_bytes(rep_body)).hexdigest()
    t1 = render_t1(rep_body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(rep_body, h1)
    rep_obj["badge"] = {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    rep_path.write_text(json.dumps(rep_obj, sort_keys=True), encoding="utf-8")
    audit = audit_parity_record(
        "chai1-trunk-v1",
        decl_path=dp,
        parity_store=st,
        catalog_dir=ct,
        result_path=g.result_path,
        report_path=rep_path,
        track_run=False,
    )
    assert any(b.get("code") == "METRIC_ARTIFACT_WITHHELD" for b in audit["breaks"]), audit[
        "breaks"
    ]
