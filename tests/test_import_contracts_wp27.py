"""WP27 import-linter contracts, AST core-isolation checks, and cisternal probe bridge tests."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
BATHOS_PKG_ROOT = SRC_ROOT / "bathos"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

FORBIDDEN_PACKAGES = frozenset({"jax", "torch", "xtrax"})
TORCH_ONLY_ALLOWED_RELPATHS = frozenset({"parity/torch_adapter.py"})
EXPECTED_PROBE_EXPORTS = (
    "ProbeRecord",
    "ClaimClass",
    "ClaimValidityError",
    "assert_claim_supported",
    "permitted_claims",
    "select_sources",
    "PROBE_RECORD_JSON_SCHEMA",
    "CONTRACT_VERSION",
    "paired_configs",
    "_decode_fields",
)


def _collect_importlib_bindings(
    tree: ast.AST,
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    """Collect local aliases for importlib, importlib.util, import_module, find_spec, and __import__."""
    importlib_aliases: set[str] = {"importlib"}
    util_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    find_spec_aliases: set[str] = set()
    builtin_import_aliases: set[str] = {"__import__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name == "importlib":
                    importlib_aliases.add(bound)
                elif alias.name == "importlib.util":
                    if alias.asname:
                        util_aliases.add(alias.asname)
                    else:
                        importlib_aliases.add("importlib")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "importlib":
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name == "import_module":
                        import_module_aliases.add(bound)
                    elif alias.name == "util":
                        util_aliases.add(bound)
            elif node.module == "importlib.util":
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name == "find_spec":
                        find_spec_aliases.add(bound)
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        builtin_import_aliases.add(alias.asname or alias.name)
    return (
        importlib_aliases,
        util_aliases,
        import_module_aliases,
        find_spec_aliases,
        builtin_import_aliases,
    )


def _extract_call_module_arg(node: ast.Call) -> str | None:
    if node.args and isinstance(node.args[0], ast.Constant):
        first = node.args[0].value
        if isinstance(first, str) and first:
            return first
    for kw in node.keywords:
        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
            val = kw.value.value
            if isinstance(val, str) and val:
                return val
    return None


def _extract_dynamic_import_targets(
    node: ast.Call,
    *,
    importlib_aliases: set[str] | None = None,
    util_aliases: set[str] | None = None,
    import_module_aliases: set[str] | None = None,
    find_spec_aliases: set[str] | None = None,
    builtin_import_aliases: set[str] | None = None,
) -> list[str]:
    """Return string-literal module targets from importlib/find_spec/__import__ dynamic calls."""
    first = _extract_call_module_arg(node)
    if not first:
        return []
    il_names = importlib_aliases or {"importlib"}
    iu_names = util_aliases or set()
    im_names = import_module_aliases or set()
    fs_names = find_spec_aliases or set()
    bi_names = builtin_import_aliases or {"__import__"}

    func = node.func
    if isinstance(func, ast.Name) and func.id in (bi_names | im_names | fs_names):
        return [first.split(".")[0]]
    if isinstance(func, ast.Attribute):
        if (
            func.attr in ("import_module", "__import__")
            and isinstance(func.value, ast.Name)
            and func.value.id in il_names
        ):
            return [first.split(".")[0]]
        if func.attr == "find_spec":
            if isinstance(func.value, ast.Name) and func.value.id in iu_names:
                return [first.split(".")[0]]
            if (
                isinstance(func.value, ast.Attribute)
                and func.value.attr == "util"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id in il_names
            ):
                return [first.split(".")[0]]
    return []


def find_forbidden_imports(
    pkg_root: Path,
    *,
    forbidden_packages: frozenset[str] = FORBIDDEN_PACKAGES,
    allow_torch_relpaths: frozenset[str] = TORCH_ONLY_ALLOWED_RELPATHS,
) -> list[str]:
    """Return violation descriptions for any forbidden imports under ``pkg_root``."""
    violations: list[str] = []
    for py_file in sorted(pkg_root.rglob("*.py")):
        rel = py_file.relative_to(pkg_root).as_posix()
        allowed = frozenset({"torch"}) if rel in allow_torch_relpaths else frozenset()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        il_names, iu_names, im_names, fs_names, bi_names = _collect_importlib_bindings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in forbidden_packages and top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top in forbidden_packages and top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Call):
                for top in _extract_dynamic_import_targets(
                    node,
                    importlib_aliases=il_names,
                    util_aliases=iu_names,
                    import_module_aliases=im_names,
                    find_spec_aliases=fs_names,
                    builtin_import_aliases=bi_names,
                ):
                    if top in forbidden_packages and top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: dynamic import {top}")
    return violations


def find_duplicate_claims_files(repo_root: Path) -> list[Path]:
    """Return any ``claims.py`` files inside ``repo_root`` (excluding VCS/venv/cache dirs)."""
    skip_dirs = {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".import_linter_cache",
        "tmp",
        "build",
        "dist",
    }
    matches: list[Path] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in sorted(dirs) if d not in skip_dirs]
        if "claims.py" in files:
            matches.append(Path(root) / "claims.py")
    return matches


def _run_import_linter_cli(config_path: Path, pythonpath: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pythonpath}{os.pathsep}{existing_pp}" if existing_pp else str(pythonpath)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from importlinter.cli import lint_imports; "
            "sys.exit(lint_imports(config_filename=sys.argv[1], no_cache=True))",
            str(config_path),
        ],
        cwd=str(config_path.parent),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_pyproject_has_importlinter_contract_wp27() -> None:
    """Verify pyproject.toml defines the WP27 bathos core isolation import-linter contract."""
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    il_cfg = data.get("tool", {}).get("importlinter")
    assert isinstance(il_cfg, dict), "Missing [tool.importlinter] in pyproject.toml"
    assert il_cfg.get("root_package") == "bathos"
    assert il_cfg.get("include_external_packages") is True

    contracts = il_cfg.get("contracts", [])
    assert isinstance(contracts, list) and contracts, "Missing [[tool.importlinter.contracts]]"

    core_contracts = [
        c
        for c in contracts
        if c.get("type") == "forbidden"
        and "bathos" in c.get("source_modules", [])
        and {"jax", "torch", "xtrax"}.issubset(set(c.get("forbidden_modules", [])))
    ]
    assert core_contracts, "No forbidden contract covering bathos -> {jax, torch, xtrax}"

    contract = core_contracts[0]
    ignores = set(contract.get("ignore_imports", []))
    assert ignores, "Expected ignore_imports entry for bathos.parity.torch_adapter -> torch"
    for expr in ignores:
        importer, _, imported = expr.partition("->")
        assert importer.strip() == "bathos.parity.torch_adapter", (
            f"Only bathos.parity.torch_adapter may be ignored, got {expr!r}"
        )
        assert imported.strip() in ("torch", "torch.*", "torch.**"), (
            f"Only torch may be ignored for torch_adapter, got {expr!r}"
        )


def test_bathos_core_has_no_forbidden_imports_ast() -> None:
    """Every module under src/bathos/ respects core isolation from jax, torch, and xtrax."""
    violations = find_forbidden_imports(BATHOS_PKG_ROOT)
    assert violations == [], f"Forbidden imports in bathos core: {violations}"


def test_import_linter_contract_passes_when_installed() -> None:
    """Run import-linter CLI against pyproject.toml when import-linter is installed."""
    if importlib.util.find_spec("importlinter") is None:
        pytest.skip("import-linter not installed in current Python environment")
    proc = _run_import_linter_cli(PYPROJECT_PATH, SRC_ROOT)
    assert proc.returncode == 0, f"lint-imports failed:\n{proc.stdout}\n{proc.stderr}"
    assert "KEPT" in proc.stdout, f"Unexpected lint-imports output:\n{proc.stdout}"


def test_liveness_nc1_planted_jax_import_fails(tmp_path: Path) -> None:
    """Liveness NC 1: planting `import jax` in a core module must fail the contract."""
    pkg = tmp_path / "src" / "bathos"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "planted_jax.py").write_text("import jax\n", encoding="utf-8")

    violations = find_forbidden_imports(pkg)
    assert any("planted_jax.py" in v and "jax" in v for v in violations), (
        f"Expected planted `import jax` to fail AST check, got {violations}"
    )

    if importlib.util.find_spec("importlinter") is not None:
        cfg = tmp_path / "pyproject.toml"
        cfg.write_text(
            '[tool.importlinter]\nroot_package = "bathos"\ninclude_external_packages = true\n\n'
            '[[tool.importlinter.contracts]]\nname = "nc1"\ntype = "forbidden"\n'
            'source_modules = ["bathos"]\nforbidden_modules = ["jax", "torch", "xtrax"]\n',
            encoding="utf-8",
        )
        proc = _run_import_linter_cli(cfg, tmp_path / "src")
        assert proc.returncode != 0, "Expected import-linter to fail on planted `import jax`"
        assert "BROKEN" in proc.stdout and "jax" in proc.stdout


def test_liveness_nc2_planted_torch_import_fails(tmp_path: Path) -> None:
    """Liveness NC 2: planting `import torch` in a non-adapter module fails; adapter allows torch only."""
    pkg = tmp_path / "src" / "bathos"
    (pkg / "parity").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "parity" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "parity" / "torch_adapter.py").write_text(
        "def load():\n    import torch\n    return torch\n",
        encoding="utf-8",
    )
    assert find_forbidden_imports(pkg) == []

    (pkg / "planted_torch.py").write_text("import torch\n", encoding="utf-8")
    violations = find_forbidden_imports(pkg)
    assert any("planted_torch.py" in v and "torch" in v for v in violations), (
        f"Expected planted `import torch` to fail AST check, got {violations}"
    )

    # Verify torch_adapter is still forbidden from importing jax or xtrax.
    (pkg / "parity" / "torch_adapter.py").write_text("import jax\n", encoding="utf-8")
    adapter_violations = find_forbidden_imports(pkg)
    assert any("parity/torch_adapter.py" in v and "jax" in v for v in adapter_violations)

    if importlib.util.find_spec("importlinter") is not None:
        (pkg / "parity" / "torch_adapter.py").write_text("import torch\n", encoding="utf-8")
        cfg = tmp_path / "pyproject.toml"
        cfg.write_text(
            '[tool.importlinter]\nroot_package = "bathos"\ninclude_external_packages = true\n\n'
            '[[tool.importlinter.contracts]]\nname = "nc2"\ntype = "forbidden"\n'
            'source_modules = ["bathos"]\nforbidden_modules = ["jax", "torch", "xtrax"]\n'
            'ignore_imports = ["bathos.parity.torch_adapter -> torch"]\n'
            'unmatched_ignore_imports_alerting = "none"\n',
            encoding="utf-8",
        )
        proc = _run_import_linter_cli(cfg, tmp_path / "src")
        assert proc.returncode != 0, "Expected import-linter to fail on planted `import torch`"
        assert "BROKEN" in proc.stdout and "torch" in proc.stdout


def test_liveness_nc3_no_claims_py_and_planted_duplicate_fails(tmp_path: Path) -> None:
    """Liveness NC 3: no claims.py exists in bathos, and a planted duplicate triggers failure."""
    found = find_duplicate_claims_files(REPO_ROOT)
    assert found == [], f"Unexpected claims.py inside bathos: {found}"

    fake_repo = tmp_path / "bathos_copy"
    (fake_repo / "src" / "bathos").mkdir(parents=True)
    (fake_repo / "src" / "bathos" / "claims.py").write_text(
        "# duplicate vendored claims.py\n", encoding="utf-8"
    )
    planted = find_duplicate_claims_files(fake_repo)
    assert len(planted) == 1 and planted[0].name == "claims.py"


def test_probe_bridge_exports_and_offline_error() -> None:
    """probe_bridge exposes expected symbols and fails with clear ImportError when cisternal-core is absent."""
    import bathos.probe_bridge as bridge

    assert tuple(bridge.__all__) == EXPECTED_PROBE_EXPORTS
    assert set(EXPECTED_PROBE_EXPORTS).issubset(set(dir(bridge)))

    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    for name in EXPECTED_PROBE_EXPORTS:
        code = (
            "import sys\n"
            "sys.modules['cisternal_core'] = None\n"
            "sys.modules['cisternal_core.probe'] = None\n"
            f"from bathos.probe_bridge import {name}\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, f"Expected ImportError for {name} without cisternal_core"
        assert "ImportError" in proc.stderr
        assert "cisternal-core>=0.1.0" in proc.stderr


def test_probe_bridge_cross_repo_identity_and_prolix_claim() -> None:
    """Cross-repo check: probe_bridge aliases cisternal_core.probe and passes prolix-style assert_claim_supported."""
    try:
        cisternal_probe = importlib.import_module("cisternal_core.probe")
    except ImportError:
        pytest.skip("cisternal_core not on PYTHONPATH")

    import bathos.probe_bridge as bridge

    cisternal_probe_record = importlib.import_module("cisternal_core.probe.record")
    for name in EXPECTED_PROBE_EXPORTS:
        target_mod = cisternal_probe if hasattr(cisternal_probe, name) else cisternal_probe_record
        assert getattr(bridge, name) is getattr(target_mod, name), f"Identity mismatch for {name}"

    assert isinstance(bridge.PROBE_RECORD_JSON_SCHEMA, dict)
    assert isinstance(bridge.CONTRACT_VERSION, str) and bridge.CONTRACT_VERSION
    decoded = bridge._decode_fields({"scopes": {"bonded": [0.1, 2], "empty": None}})
    assert decoded["scopes"]["bonded"] == (0.1, 2)
    assert decoded["scopes"]["empty"] is None

    sha = "a" * 40
    stage1_rec = bridge.ProbeRecord(
        probe_id="prolix_cpu_stage1",
        stage=1,
        n_atoms=1024,
        platform="cpu",
        git_sha=sha,
        x64_enabled=False,
        xla_flags="",
        device_kind=None,
        metrics={
            "total_step_seconds": 1.25,
            "n_executions": 3,
            "n_compilations": 1,
            "n_jit_traces": 1,
        },
        scopes={"bonded": (0.4, 1), "nonbonded": (0.8, 1)},
        attribution_method={"bonded": "named_scope", "nonbonded": "named_scope"},
    )
    stage2_rec = bridge.ProbeRecord(
        probe_id="prolix_gpu_stage2",
        stage=2,
        n_atoms=1024,
        platform="gpu",
        git_sha=sha,
        x64_enabled=False,
        xla_flags="",
        device_kind="NVIDIA H100 80GB HBM3",
        metrics={"total_step_seconds": 0.012},
        scopes={"bonded": (0.004, 10), "nonbonded": (0.008, 10)},
        attribution_method={"bonded": "named_scope", "nonbonded": "named_scope"},
    )

    assert bridge.ClaimClass.DISPATCH_COUNT in bridge.permitted_claims(stage1_rec)
    assert bridge.select_sources([stage1_rec, stage2_rec], bridge.ClaimClass.TERM_RANKING) == [
        stage2_rec
    ]
    bridge.assert_claim_supported([stage2_rec], bridge.ClaimClass.TERM_RANKING)

    with pytest.raises(bridge.ClaimValidityError):
        bridge.assert_claim_supported([stage1_rec], bridge.ClaimClass.TERM_RANKING)

    stage2_other_flags = bridge.ProbeRecord(
        probe_id="prolix_gpu_stage2_alt_flags",
        stage=2,
        n_atoms=1024,
        platform="gpu",
        git_sha=sha,
        x64_enabled=False,
        xla_flags="--xla_gpu_shard_autotuning=false",
        device_kind="NVIDIA H100 80GB HBM3",
        metrics={"total_step_seconds": 0.015},
        scopes={"bonded": (0.005, 10), "nonbonded": (0.010, 10)},
        attribution_method={"bonded": "named_scope", "nonbonded": "named_scope"},
    )
    with pytest.raises(bridge.ClaimValidityError):
        bridge.assert_claim_supported(
            [stage2_rec, stage2_other_flags],
            bridge.ClaimClass.TERM_RANKING,
        )

    rec_a = bridge.ProbeRecord(
        probe_id="pair_a",
        stage=2,
        n_atoms=1024,
        platform="gpu",
        git_sha=sha,
        x64_enabled=False,
        xla_flags="",
        device_kind="NVIDIA H100 80GB HBM3",
        metrics={"total_step_seconds": 0.012},
        scopes={"bonded": (0.004, 10), "nonbonded": (0.008, 10)},
        attribution_method={"bonded": "named_scope", "nonbonded": "named_scope"},
        config={"backend": "jax", "mode": "fast"},
    )
    rec_b = bridge.ProbeRecord(
        probe_id="pair_b",
        stage=2,
        n_atoms=1024,
        platform="gpu",
        git_sha=sha,
        x64_enabled=False,
        xla_flags="",
        device_kind="NVIDIA H100 80GB HBM3",
        metrics={"total_step_seconds": 0.015},
        scopes={"bonded": (0.005, 10), "nonbonded": (0.010, 10)},
        attribution_method={"bonded": "named_scope", "nonbonded": "named_scope"},
        config={"backend": "torch", "mode": "fast"},
    )
    pairs = bridge.paired_configs(
        [rec_a, rec_b], bridge.ClaimClass.TERM_RANKING, axis="backend", hold_fixed=("mode",)
    )
    assert len(pairs) == 1


def test_liveness_nc4_aliased_importlib_and_find_spec_caught(tmp_path: Path) -> None:
    """Liveness NC 4 (P1-4): aliased importlib and importlib.util.find_spec probes are caught."""
    pkg = tmp_path / "src" / "bathos"
    (pkg / "parity").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "parity" / "__init__.py").write_text("", encoding="utf-8")

    # Non-forbidden dynamic probes & allowlisted torch_adapter torch probe must pass
    (pkg / "safe_probe.py").write_text(
        "import importlib as il\n"
        "import importlib.util as iu\n"
        "def ok():\n"
        "    return il.import_module('json'), iu.find_spec('math')\n",
        encoding="utf-8",
    )
    (pkg / "parity" / "torch_adapter.py").write_text(
        "import importlib as il\n"
        "import importlib.util as iu\n"
        "def probe():\n"
        "    return iu.find_spec('torch'), il.import_module('torch')\n",
        encoding="utf-8",
    )
    assert find_forbidden_imports(pkg) == []

    # Aliased importlib.import_module('jax.numpy') -> caught
    (pkg / "aliased_import.py").write_text(
        "import importlib as il\ndef bad():\n    return il.import_module('jax.numpy')\n",
        encoding="utf-8",
    )
    # Aliased importlib.util.find_spec('torch') -> caught
    (pkg / "aliased_find_spec.py").write_text(
        "import importlib.util as iu\ndef bad():\n    return iu.find_spec('torch')\n",
        encoding="utf-8",
    )
    # Direct from-import find_spec('xtrax') & importlib.util.find_spec('torch') -> caught
    (pkg / "from_find_spec.py").write_text(
        "from importlib.util import find_spec as fs\n"
        "import importlib.util\n"
        "def bad():\n"
        "    return fs('xtrax'), importlib.util.find_spec(name='torch')\n",
        encoding="utf-8",
    )
    # torch_adapter probing jax -> still caught
    (pkg / "parity" / "torch_adapter.py").write_text(
        "import importlib.util as iu\ndef bad():\n    return iu.find_spec('jax')\n",
        encoding="utf-8",
    )

    violations = find_forbidden_imports(pkg)
    assert any("aliased_import.py" in v and "jax" in v for v in violations), violations
    assert any("aliased_find_spec.py" in v and "torch" in v for v in violations), violations
    assert any("from_find_spec.py" in v and "xtrax" in v for v in violations), violations
    assert any("from_find_spec.py" in v and "torch" in v for v in violations), violations
    assert any("parity/torch_adapter.py" in v and "jax" in v for v in violations), violations
