"""WP26 structural-invariant audit tests (redsox fold-in)."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bathos.invariants import (
    ENTRY_POINT_GROUP,
    RETIRED_INVARIANTS,
    FindingsLedger,
    InvariantPlugin,
    InvariantsConfig,
    SeamExplosionError,
    SiblingParityLeakRefusal,
    build_matrix,
    check_categorical,
    check_duplication_candidates,
    check_provenance,
    check_reachability,
    check_reconstructability,
    check_source_portability,
    derive_seams,
    emit_findings,
    enforce_no_sibling_parity_leak,
    evaluate_invariant_admissibility,
    list_invariant_plugins,
    load_config,
    load_invariant_plugin,
    map_hypothesis_to_verdict,
    normalize_verdict_label,
    run_reachability_admissibility,
    write_coverage,
)
from bathos.parity.ledger import (
    KIND_INVARIANT_FINDING,
    ParityLedgerTamperedError,
    delete_entry,
    update_entry,
    verify_chain,
)
from tests.test_import_contracts_wp27 import find_forbidden_imports

REPO_ROOT = Path(__file__).resolve().parents[1]
INVARIANTS_SRC = REPO_ROOT / "src" / "bathos" / "invariants"


@dataclass
class _SampleConfig:
    batch_size: int = 16
    unreachable_field: str = "unused"


# ---------------------------------------------------------------------------
# 1. Findings ledger on WP02 hash-chained ledger
# ---------------------------------------------------------------------------


def test_findings_ledger_uses_wp02_hash_chain_and_detects_tamper(tmp_path: Path) -> None:
    store = tmp_path / "parity_store"
    ledger = FindingsLedger(store)
    ledger.ensure_exists()

    e1 = ledger.record({"seam_id": "SEAM-0001", "invariant": "U1", "status": "FAIL"}, run_id="r1")
    e2 = ledger.record({"seam_id": "SEAM-0002", "invariant": "U2", "status": "FAIL"}, run_id="r1")

    assert e1.kind == KIND_INVARIANT_FINDING
    assert e2.prev_hash == e1.entry_hash
    verdict = verify_chain(store)
    assert verdict.ok is True
    assert verdict.entries_checked == 2
    assert len(ledger.entries()) == 2

    # WP02 ledger immutability guards refuse updates/deletes/reset.
    with pytest.raises(ParityLedgerTamperedError):
        update_entry(store, e1.entry_id, payload="{}")
    with pytest.raises(ParityLedgerTamperedError):
        delete_entry(store, e1.entry_id)
    with pytest.raises(ParityLedgerTamperedError):
        ledger.reset()

    # Tampering with entry 1 parquet payload breaks WP02 verify_chain at entry 1.
    p1 = store / "ledger" / f"entry_{e1.entry_id}.parquet"
    tbl = pq.read_table(p1)
    pydict = tbl.to_pydict()
    pydict["payload"] = ['{"tampered":true}']
    pq.write_table(pa.table(pydict), p1)

    broken = verify_chain(store)
    assert broken.ok is False
    assert broken.first_broken == e1.entry_id


def test_emit_findings_jsonl_and_wp02_accumulation(tmp_path: Path) -> None:
    out = tmp_path / "findings.jsonl"
    entries_1 = emit_findings(
        [{"seam": "SEAM-0001", "invariant": "U1", "category": "configuration"}],
        out,
    )
    entries_2 = emit_findings(
        [{"seam": "SEAM-0002", "invariant": "U2", "category": "artifact"}],
        out,
    )
    assert len(entries_1) == 1
    assert len(entries_2) == 1
    assert entries_2[0].prev_hash == entries_1[0].entry_hash

    ledger = FindingsLedger(out)
    assert ledger.verify().ok is True
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 2
    assert lines[0]["entry_hash"] == entries_1[0].entry_hash
    assert lines[1]["prev_hash"] == entries_1[0].entry_hash


# ---------------------------------------------------------------------------
# 2. Verdict mapping: passing static check -> unasserted, NEVER pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_verdict",
    [
        "U1-HYPOTHESIS-PASS",
        "REACHABILITY-HYPOTHESIS-PASS",
        "PASS",
        "pass",
        "ASSERTED-PASS",
        "ok",
    ],
)
def test_nc_passing_static_check_maps_to_unasserted_never_pass(raw_verdict: str) -> None:
    mapped = map_hypothesis_to_verdict({"verdict": raw_verdict})
    assert mapped["verdict"] == "UNASSERTED"
    assert normalize_verdict_label(mapped["verdict"]) == "unasserted"
    assert mapped["verdict"].lower() != "pass"
    assert mapped["verdict"] != "ASSERTED-PASS"
    assert mapped["status"] == "HYPOTHESIS-PASS"


def test_verdict_mapping_fail_na_inadmissible_and_unavailable() -> None:
    assert (
        map_hypothesis_to_verdict({"verdict": "U1-HYPOTHESIS-FAIL"})["verdict"] == "ASSERTED-FAIL"
    )

    inadm = map_hypothesis_to_verdict({"verdict": "U1-HYPOTHESIS-PASS", "admitted": False})
    assert inadm["verdict"] == "UNASSERTED"
    assert inadm["reason"] == "ADMISSIBILITY_FAILED"

    na = map_hypothesis_to_verdict(
        {"verdict": "U1-HYPOTHESIS-PASS"}, countersigned_na=True, na_reason="out of scope"
    )
    assert na["verdict"] == "N/A-with-reason"

    unavail = map_hypothesis_to_verdict({"unavailable": True})
    assert unavail["verdict"] == "UNASSERTED"
    assert unavail["reason"] == "SURFACE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 3. Seam x invariant matrix + admissibility enforcement
# ---------------------------------------------------------------------------


def test_seam_by_invariant_matrix_and_inadmissible_demotion(tmp_path: Path) -> None:
    seams = [
        {
            "id": "SEAM-0001",
            "producer_package": "pkg_a",
            "consumer_package": "pkg_b",
            "crossing_category": "configuration",
        }
    ]
    matrix = build_matrix(
        seams,
        {
            # Deliberately return raw PASS to confirm matrix never emits "pass".
            "reachability": lambda _s: {"verdict": "REACHABILITY-HYPOTHESIS-PASS"},
            "provenance": lambda _s: {"verdict": "PROVENANCE-HYPOTHESIS-FAIL"},
        },
        admissibility={
            "reachability": {"admitted": True, "status": "admissible"},
            "provenance": {"admitted": False, "status": "inadmissible"},
        },
    )
    assert matrix["total_seams"] == 1
    assert matrix["cells"][0]["reachability"]["verdict"] == "UNASSERTED"
    assert matrix["cells"][0]["provenance"]["verdict"] == "UNASSERTED"
    assert matrix["cells"][0]["provenance"]["reason"] == "ADMISSIBILITY_FAILED"

    out_json = tmp_path / "coverage.json"
    written = write_coverage(
        seams,
        {"reachability": lambda _s: map_hypothesis_to_verdict({"verdict": "PASS"})},
        out_json,
    )
    assert written["summary"]["reachability"]["UNASSERTED"] == 1
    assert out_json.exists()


def test_derive_seams_and_scoping_cap(tmp_path: Path) -> None:
    pkg = tmp_path / "my_pkg"
    pkg.mkdir()
    (pkg / "consumer.py").write_text(
        "from other_pkg import ModelConfig, UnusedConfig\n"
        "from typing import Optional\n"
        "def f(x: Optional[int]) -> None:\n"
        "    _ = ModelConfig\n",
        encoding="utf-8",
    )
    cfg = InvariantsConfig(
        target_package="my_pkg", target_source_root=tmp_path, max_seams_threshold=10
    )
    seams = derive_seams(cfg)
    symbols = [p[0] for s in seams for p in s["member_pairs"]]
    assert "ModelConfig" in symbols
    assert "UnusedConfig" not in symbols
    assert "Optional" not in symbols

    capped = InvariantsConfig(
        target_package="my_pkg", target_source_root=tmp_path, max_seams_threshold=0
    )
    with pytest.raises(SeamExplosionError, match="SEAM EXPLOSION"):
        derive_seams(capped)


# ---------------------------------------------------------------------------
# 4. Known-negative admissibility (NC: KN not flagged -> inadmissible)
# ---------------------------------------------------------------------------


def test_nc_checker_whose_known_negative_is_not_flagged_is_inadmissible() -> None:
    # Broken/rubber-stamp checker returns PASS on both positive and negative arms.
    res = evaluate_invariant_admissibility(
        "rubber_stamp_checker",
        lambda _inp: {"verdict": "HYPOTHESIS-PASS"},
        positive_input="kp",
        negative_input="kn",
    )
    assert res.admitted is False
    assert res.status == "inadmissible"
    assert res.reason == "known_negative_not_flagged"

    # Crashing on negative control must never count as detection.
    def _crashing(inp: str) -> dict[str, str]:
        if inp == "kn":
            raise RuntimeError("boom")
        return {"verdict": "HYPOTHESIS-PASS"}

    crashed = evaluate_invariant_admissibility(
        "crashing_checker",
        _crashing,
        positive_input="kp",
        negative_input="kn",
    )
    assert crashed.admitted is False
    assert crashed.status == "inadmissible"
    assert crashed.reason == "checker_crashed"
    assert crashed.n_crashed == 1


def test_u1_through_u4_plugins_and_admissibility(tmp_path: Path) -> None:
    consumer = tmp_path / "consumer.py"
    consumer.write_text(
        "# ref: DOI 10.1000/1\nMY_CONST = 1\n"
        "# provenance: standard IUPAC 20-AA alphabet\n"
        'CANONICAL_ALPHABET = "ACDEFGHIKLMNPQRSTVWY"\n'
        "def run(cfg):\n    return cfg.batch_size\n",
        encoding="utf-8",
    )

    # U1
    u1 = load_invariant_plugin("u1")
    assert isinstance(u1, InvariantPlugin)
    assert u1.id == "U1"
    assert u1.check(_SampleConfig, [consumer])["verdict"] == "REACHABILITY-HYPOTHESIS-FAIL"
    u1_adm = u1.admissibility(_SampleConfig, [consumer], known_positive_field="batch_size")
    assert u1_adm.admitted is True and u1_adm.status == "admissible"

    # Direct run_reachability_admissibility compat dict check
    u1_dict = run_reachability_admissibility(
        _SampleConfig, [consumer], known_positive_field="batch_size"
    )
    assert u1_dict["status"] == "admissible"

    # U2
    u2 = load_invariant_plugin("provenance")
    assert u2.id == "U2"
    assert u2.check([consumer])["verdict"] == "PROVENANCE-HYPOTHESIS-PASS"
    assert u2.admissibility().status == "admissible"

    # U3
    u3 = load_invariant_plugin("u3")
    assert u3.id == "U3"
    assert (
        u3.check(lambda x: {"v": x}, lambda d: d["v"], "ok")["verdict"]
        == "RECONSTRUCTABILITY-HYPOTHESIS-PASS"
    )
    assert u3.admissibility().status == "admissible"

    # U4
    u4 = load_invariant_plugin("categorical")
    assert u4.id == "U4"
    assert u4.check([consumer])["verdict"] == "CATEGORICAL-HYPOTHESIS-PASS"
    assert u4.admissibility().status == "admissible"

    # Explicit direct checker imports sanity
    assert (
        check_reachability(_SampleConfig, [consumer])["verdict"] == "REACHABILITY-HYPOTHESIS-FAIL"
    )
    assert check_provenance([consumer])["verdict"] == "PROVENANCE-HYPOTHESIS-PASS"
    assert (
        check_reconstructability(lambda x: {"v": x}, lambda d: d["v"], "x")["verdict"]
        == "RECONSTRUCTABILITY-HYPOTHESIS-PASS"
    )
    assert check_categorical([consumer])["verdict"] == "CATEGORICAL-HYPOTHESIS-PASS"


# ---------------------------------------------------------------------------
# 5. Entry points & U5 retirement in favor of WP10a registry
# ---------------------------------------------------------------------------


def test_u1_u4_entry_points_and_u5_retired_in_favor_of_wp10a_registry() -> None:
    plugins = list_invariant_plugins()
    assert {"reachability", "provenance", "reconstructability", "categorical"}.issubset(
        plugins.keys()
    )
    assert "superset" not in plugins
    assert "u5" not in plugins

    eps = {ep.name for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
    if eps:
        assert {"reachability", "provenance", "reconstructability", "categorical"}.issubset(eps)
        assert "superset" not in eps

    for retired in ("u5", "U5", "superset"):
        assert retired.lower() in RETIRED_INVARIANTS
        with pytest.raises(LookupError, match="bathos\\.registry"):
            load_invariant_plugin(retired)


# ---------------------------------------------------------------------------
# 6. Import-linter isolation & planted `import jax` NC
# ---------------------------------------------------------------------------


def test_invariants_zero_forbidden_imports_and_planted_jax_fails_importlinter(
    tmp_path: Path,
) -> None:
    violations = find_forbidden_imports(INVARIANTS_SRC)
    assert violations == [], f"Forbidden imports in bathos.invariants: {violations}"

    if importlib.util.find_spec("importlinter") is None:
        pytest.skip("import-linter not installed")

    # Plant `import jax` inside a copy of `bathos.invariants` and verify lint-imports fails.
    pkg = tmp_path / "src" / "bathos" / "invariants"
    pkg.mkdir(parents=True)
    (tmp_path / "src" / "bathos" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "planted_jax.py").write_text("import jax\n", encoding="utf-8")

    cfg = tmp_path / "pyproject.toml"
    cfg.write_text(
        '[tool.importlinter]\nroot_package = "bathos"\ninclude_external_packages = true\n\n'
        '[[tool.importlinter.contracts]]\nname = "wp26-invariants-no-jax"\ntype = "forbidden"\n'
        'source_modules = ["bathos.invariants"]\n'
        'forbidden_modules = ["jax", "torch", "xtrax"]\n',
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from importlinter.cli import lint_imports; "
            "sys.exit(lint_imports(config_filename=sys.argv[1], no_cache=True))",
            str(cfg),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "BROKEN" in proc.stdout and "jax" in proc.stdout


# ---------------------------------------------------------------------------
# 7. Portability guard, config loader, and duplication scan
# ---------------------------------------------------------------------------


def test_portability_guard_config_and_duplication(tmp_path: Path) -> None:
    assert check_source_portability(INVARIANTS_SRC) == []
    with pytest.raises(SiblingParityLeakRefusal):
        enforce_no_sibling_parity_leak(True, target_package="demo")
    enforce_no_sibling_parity_leak(False)

    toml_cfg = tmp_path / "inv.toml"
    toml_cfg.write_text('target_package = "demo"\nmax_seams_threshold = 42\n', encoding="utf-8")
    cfg = load_config(toml_cfg)
    assert cfg.target_package == "demo"
    assert cfg.max_seams_threshold == 42

    grp_a = tmp_path / "group_a"
    grp_b = tmp_path / "group_b"
    grp_a.mkdir()
    grp_b.mkdir()
    (grp_a / "mod.py").write_text(
        "# QR determinant\ndef f_a(x):\n    y = x + 1\n    z = y * 2\n    return z\n",
        encoding="utf-8",
    )
    (grp_b / "mod.py").write_text(
        "# QR determinant\ndef f_b(a):\n    b = a + 1\n    c = b * 2\n    return c\n",
        encoding="utf-8",
    )
    dup = check_duplication_candidates(
        tmp_path,
        {"a": "group_a", "b": "group_b"},
        idiom_keywords=["QR", "determinant"],
        min_ast_nodes=4,
    )
    assert len(dup["candidates"]) >= 1


def test_check_provenance_annassign_constants_and_explicit_empty_tokens(tmp_path: Path) -> None:
    unprovenanced = tmp_path / "ann_unprov.py"
    unprovenanced.write_text("MAGIC_CUTOFF: float = 42.0\n", encoding="utf-8")
    res_unprov = check_provenance([unprovenanced])
    assert res_unprov["total_constants"] == 1
    assert res_unprov["verdict"] == "PROVENANCE-HYPOTHESIS-FAIL"
    assert res_unprov["unprovenanced"][0]["constant"] == "MAGIC_CUTOFF"

    provenanced = tmp_path / "ann_prov.py"
    provenanced.write_text("# ref: DOI 10.1000/182\nMAGIC_CUTOFF: float = 42.0\n", encoding="utf-8")
    res_prov = check_provenance([provenanced])
    assert res_prov["total_constants"] == 1
    assert res_prov["verdict"] == "PROVENANCE-HYPOTHESIS-PASS"
    assert res_prov["unprovenanced"] == []

    skipped = tmp_path / "ann_skip.py"
    skipped.write_text("DIM_TEMP: float = 1.0\nDEFAULT_RATE: float = 0.1\n", encoding="utf-8")
    res_skip = check_provenance([skipped])
    assert res_skip["total_constants"] == 0

    tokenless = tmp_path / "assign_tokenless.py"
    tokenless.write_text("# provenance\nMAGIC_CUTOFF = 42.0\n", encoding="utf-8")
    res_empty = check_provenance([tokenless], provenance_tokens=[])
    assert res_empty["total_constants"] == 1
    assert res_empty["verdict"] == "PROVENANCE-HYPOTHESIS-FAIL"
    assert res_empty["unprovenanced"][0]["constant"] == "MAGIC_CUTOFF"


def _assert_intra_package_seams(seams: list[dict]) -> None:
    assert seams, "expected at least one intra-package seam; empty list is not a pass"
    assert all(s["producer_package"] != "helpers" for s in seams)
    assert all(s["producer_package"] != "sibling" for s in seams)
    assert all(s["consumer_package"] == "my_pkg" for s in seams)
    assert all(s["producer_package"] == "my_pkg" for s in seams)


def _write_config_module(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("class Config:\n    value = 1\n", encoding="utf-8")


def test_derive_seams_relative_import_from_dot_helpers_is_intra_package(tmp_path: Path) -> None:
    pkg = tmp_path / "my_pkg"
    pkg.mkdir()
    (pkg / "helpers.py").write_text("class Config:\n    value = 1\n", encoding="utf-8")
    (pkg / "consumer.py").write_text(
        "from .helpers import Config\n_ = Config\n",
        encoding="utf-8",
    )
    cfg = InvariantsConfig(
        target_package="my_pkg", target_source_root=tmp_path, max_seams_threshold=10
    )
    seams = derive_seams(cfg)
    _assert_intra_package_seams(seams)

    # Package-as-root: files sit directly under target_source_root.
    root_pkg = tmp_path / "pkg_root"
    root_pkg.mkdir()
    (root_pkg / "helpers.py").write_text("class Config:\n    value = 1\n", encoding="utf-8")
    (root_pkg / "consumer.py").write_text(
        "from .helpers import Config\n_ = Config\n",
        encoding="utf-8",
    )
    root_cfg = InvariantsConfig(
        target_package="my_pkg", target_source_root=root_pkg, max_seams_threshold=10
    )
    root_seams = derive_seams(root_cfg)
    _assert_intra_package_seams(root_seams)


def test_derive_seams_nested_relative_imports_are_intra_package(tmp_path: Path) -> None:
    """Nested relative imports stay inside my_pkg under parent and package-as-root layouts."""

    def _populate(pkg_dir: Path) -> None:
        _write_config_module(pkg_dir / "sibling.py")
        _write_config_module(pkg_dir / "sub" / "helpers.py")
        (pkg_dir / "sub").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "sub" / "consumer.py").write_text(
            "from .helpers import Config\n_ = Config\n",
            encoding="utf-8",
        )
        (pkg_dir / "sub" / "up_consumer.py").write_text(
            "from ..sibling import Config\n_ = Config\n",
            encoding="utf-8",
        )
        (pkg_dir / "sub" / "deep").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "sub" / "deep" / "consumer.py").write_text(
            "from ...sibling import Config\n_ = Config\n",
            encoding="utf-8",
        )

    parent_root = tmp_path / "parent_layout"
    parent_pkg = parent_root / "my_pkg"
    parent_pkg.mkdir(parents=True)
    _populate(parent_pkg)
    parent_seams = derive_seams(
        InvariantsConfig(
            target_package="my_pkg", target_source_root=parent_root, max_seams_threshold=20
        )
    )
    _assert_intra_package_seams(parent_seams)
    parent_producers = {m for s in parent_seams for m in s["producer_modules"]}
    assert "my_pkg.sub.helpers" in parent_producers
    assert "my_pkg.sibling" in parent_producers

    root_pkg = tmp_path / "package_as_root"
    root_pkg.mkdir()
    _populate(root_pkg)
    root_seams = derive_seams(
        InvariantsConfig(
            target_package="my_pkg", target_source_root=root_pkg, max_seams_threshold=20
        )
    )
    _assert_intra_package_seams(root_seams)
    root_producers = {m for s in root_seams for m in s["producer_modules"]}
    assert "my_pkg.sub.helpers" in root_producers
    assert "my_pkg.sibling" in root_producers
