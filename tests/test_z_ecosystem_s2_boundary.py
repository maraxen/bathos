"""Ecosystem S2 boundary, cisternal EP integration, and graduation-eligibility tests.

Covers spec 261211_ecosystem-separation-of-concerns.md §3.1 #2/#3, §4.1 #4/#6/#7,
§6.1 S2, §6.2 #3, V1, AC-1, AC-3, and AC-4.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from bathos.attestation import register_attestation
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.errors import (
    ResultSuspectUnacknowledgedError,
    ResultUnverifiableUnacknowledgedError,
)
from bathos.index import connect_read
from bathos.schema import Run
from bathos.trust_ledger import (
    GraduationRefused,
    check_graduation_eligibility,
    fold_trust_state,
    graduate_product,
    read_ledger_fragments,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_BATHOS = _REPO_ROOT / "src" / "bathos"
_FORBIDDEN_PREFIXES = frozenset({"affigit", "affigit_core", "affigit_wire", "maraxiom", "xtrax"})

ORACLE_MATCH_TOML = """
[attestation]
kind = "oracle_match"
verdict = "{verdict}"
attested = {{ run_id = "{run_id}", output_path = "{output_path}", content_hash = "{content_hash}" }}
oracle_sha256 = "{oracle_sha}"
harness_run_ref = "run-harness-001"
max_discrepancy = 0.001
tolerance_policy = "abs<=1e-3"
created_by = "test-suite"
created_at = "2026-07-14T00:00:00Z"
"""


def _scan_source_imports(source: str, filename: str = "<string>") -> list[tuple[str, int, str]]:
    """Return list of (filename, lineno, top_pkg) violating the bathos import boundary."""
    tree = ast.parse(source, filename=filename)
    violations: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in _FORBIDDEN_PREFIXES:
                    violations.append((filename, node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".", 1)[0]
            if top in _FORBIDDEN_PREFIXES:
                violations.append((filename, node.lineno, node.module))
    return violations


class TestBathosImportBoundary:
    """§6.2 #3 / AC-1: bathos must not import affigit*, maraxiom*, or xtrax*."""

    def test_src_bathos_has_zero_forbidden_imports(self) -> None:
        violations: list[tuple[str, int, str]] = []
        for py_file in sorted(_SRC_BATHOS.rglob("*.py")):
            rel = str(py_file.relative_to(_REPO_ROOT))
            violations.extend(
                _scan_source_imports(py_file.read_text(encoding="utf-8"), filename=rel)
            )
        assert violations == [], f"Forbidden imports detected in src/bathos: {violations}"

    @pytest.mark.parametrize(
        ("snippet", "expected_mod"),
        [
            ("import maraxiom\n", "maraxiom"),
            ("from maraxiom.library import LibraryCatalog\n", "maraxiom.library"),
            ("import affigit_wire.ledger\n", "affigit_wire.ledger"),
            ("from affigit.render import render\n", "affigit.render"),
            ("from xtrax.pack import pack_unit\n", "xtrax.pack"),
        ],
    )
    def test_negative_control_catches_forbidden_imports(
        self, snippet: str, expected_mod: str
    ) -> None:
        hits = _scan_source_imports(snippet, filename="<synthetic>")
        assert len(hits) == 1
        assert hits[0][2] == expected_mod

    def test_pyproject_pins_cisternal_0116_and_forbids_siblings(self) -> None:
        from packaging.requirements import Requirement
        from packaging.version import Version

        data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        deps: list[str] = list(data["project"]["dependencies"])
        cisternal_reqs = [Requirement(d) for d in deps if Requirement(d).name.lower() == "cisternal"]
        assert cisternal_reqs, deps
        assert any(
            (spec.operator in {">=", "==", "~="} and Version(spec.version) >= Version("0.1.18"))
            or (spec.operator == ">" and Version(spec.version) >= Version("0.1.17"))
            for req in cisternal_reqs
            for spec in req.specifier
        ), deps
        assert any(Requirement(d).name.lower() == "cisternal-core" for d in deps), deps
        for dep in deps:
            pkg = Requirement(dep).name.lower()
            assert pkg not in {"affigit", "affigit-core", "affigit-wire", "maraxiom", "xtrax"}, dep


class TestCisternalEntryPointIntegration:
    """AC-3 & V1: EP-driven consumer registration, BTH_LOG_DIR scoping, and .bth.lock.toml exemption."""

    def test_telemetry_registration_module_has_zero_non_stdlib_imports(self) -> None:
        reg_path = _SRC_BATHOS / "telemetry_registration.py"
        tree = ast.parse(reg_path.read_text(encoding="utf-8"), filename=str(reg_path))
        stdlib = set(sys.stdlib_module_names)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".", 1)[0] in stdlib, alias.name
            elif isinstance(node, ast.ImportFrom):
                assert node.module is not None
                assert node.module.split(".", 1)[0] in stdlib, node.module

    def test_discover_registration_and_scoped_resolve_log_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cisternal.shadow.resolution import LogDirOffError, resolve_log_dir
        from cisternal.telemetry_setting import discover_registration

        reg = discover_registration("bathos")
        assert reg is not None
        assert reg.plugin == "bathos"
        assert reg.legacy_log_dir_env_vars == ("BTH_LOG_DIR",)
        assert reg.error_envelope_kind == "ok_false"
        assert reg.surface == "v3_middleware"
        binaries = {v.binary: v for v in reg.cli_verbs}
        assert set(binaries) >= {"bth", "bathos"}
        assert "run" in binaries["bth"].exclude

        custom_logs = tmp_path / "bth_logs"
        custom_logs.mkdir()
        monkeypatch.setenv("BTH_LOG_DIR", str(custom_logs))
        monkeypatch.delenv("CISTERNAL_TELEMETRY_LOG_DIR", raising=False)
        monkeypatch.delenv("CISTERNAL_LOG_DIR", raising=False)

        resolved_bathos = resolve_log_dir(
            repo_root=tmp_path,
            user_config_file=tmp_path / "missing_xdg.toml",
            consumer="bathos",
        )
        assert resolved_bathos.path == custom_logs.resolve()

        # Negative control: unscoped or foreign consumer must ignore BTH_LOG_DIR.
        with pytest.raises(LogDirOffError):
            resolve_log_dir(
                repo_root=tmp_path,
                user_config_file=tmp_path / "missing_xdg.toml",
                consumer=None,
            )
        with pytest.raises(LogDirOffError):
            resolve_log_dir(
                repo_root=tmp_path,
                user_config_file=tmp_path / "missing_xdg.toml",
                consumer="maraxiom",
            )

    def test_v1_verify_tree_exempts_bth_lock_toml_via_ep_and_rejects_py(
        self, tmp_path: Path
    ) -> None:
        from cisternal.provenance import build_tree_manifest, verify_tree

        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        tracked = repo / "src" / "main.py"
        tracked.write_text("x = 1\n", encoding="utf-8")

        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
        subprocess.run(["git", "add", "src/main.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        manifest = build_tree_manifest(repo, commit=sha, paths=["src/main.py"])

        # Positive: untracked <stem>.bth.<uuid>.bth.lock.toml is exempted via bathos EP.
        lock_toml = repo / "src" / "exp.bth.12345678-1234-1234-1234-123456789abc.bth.lock.toml"
        lock_toml.write_text("schema_version = 1\n", encoding="utf-8")
        res_ok = verify_tree(repo, manifest, cwd=repo / "src")
        assert res_ok.verified is True, res_ok

        # Negative control: untracked .bth.lock.py is NOT exempted.
        sneaky_py = repo / "src" / "exp.bth.12345678-1234-1234-1234-123456789abc.bth.lock.py"
        sneaky_py.write_text("print('hi')\n", encoding="utf-8")
        res_bad = verify_tree(repo, manifest, cwd=repo / "src")
        assert res_bad.verified is False
        assert "src/exp.bth.12345678-1234-1234-1234-123456789abc.bth.lock.py" in (
            res_bad.extra_untracked_under_declared_dirs
        )


def _seed_run_with_output(
    cat_dir: Path,
    run_id: str,
    content_hash: str,
    output_path: str = "out/result.zarr",
    *,
    metadata: dict[str, str] | None = None,
) -> None:
    run = Run(
        id=run_id,
        project_slug="repo",
        command="python train.py",
        argv=["python", "train.py"],
        git_hash="abc1234",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        duration_s=1.0,
        output_paths=[output_path],
        output_metadata=json.dumps([{"path": output_path, "sha256": content_hash}]),
        metadata=json.dumps(metadata) if metadata else None,
        timestamp=dt.datetime.now(dt.UTC),
    )
    write_run(run, cat_dir)


def _init_repo_with_defect_registry(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "repo"\n', encoding="utf-8")
    inst_dir = repo / ".bth" / "instruments"
    inst_dir.mkdir(parents=True)
    (inst_dir / "aminx.toml").write_text(
        """schema_version = "1.0.0"
package = "aminx"
ecosystem = "PyPI"

[[entries]]
id = "DEF-VOID"
revision = 1
kind = "defect"
severity = "void"
hide_inferred = true
ranges = [{ type = "ECOSYSTEM", events = [{ introduced = "0.1.0" }, { fixed = "0.2.0" }] }]

[[entries]]
id = "DEF-SUSPECT"
revision = 1
kind = "defect"
severity = "void"
hide_inferred = false
ranges = [{ type = "ECOSYSTEM", events = [{ introduced = "0.2.0" }, { fixed = "0.3.0" }] }]
""",
        encoding="utf-8",
    )
    from bathos.runlog.project_id import assign_project_id, register_main_root

    subprocess.run(["git", "add", ".bth.toml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    assign_project_id(repo)
    register_main_root(repo)


def _register_oracle_att(
    tmp_path: Path,
    cat_dir: Path,
    content_hash: str,
    verdict: str,
    name: str,
    *,
    run_id: str = "run-clean",
    output_path: str = "out/result.zarr",
) -> None:
    p = tmp_path / name
    p.write_text(
        ORACLE_MATCH_TOML.format(
            content_hash=content_hash,
            verdict=verdict,
            run_id=run_id,
            output_path=output_path,
            oracle_sha="f" * 64,
        ),
        encoding="utf-8",
    )
    register_attestation(p, cat_dir)


class TestCheckGraduationEligibility:
    """§3.1 #2: pure read-only graduation preflight parity with graduate_product()."""

    def test_eligible_and_ineligible_attestation_cases_are_read_only(
        self, tmp_path: Path
    ) -> None:
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        missing_hash = "1" * 64
        ok, reason, att = check_graduation_eligibility(cat_dir, missing_hash)
        assert ok is False
        assert "no PASS attestation" in reason
        assert att is None

        warn_hash = "2" * 64
        _register_oracle_att(tmp_path, cat_dir, warn_hash, "WARN", "warn.attestation.bth.toml")
        ok, _reason, att = check_graduation_eligibility(cat_dir, warn_hash)
        assert ok is False and att is None

        fail_hash = "3" * 64
        _register_oracle_att(tmp_path, cat_dir, fail_hash, "FAIL", "fail.attestation.bth.toml")
        ok, _reason, att = check_graduation_eligibility(cat_dir, fail_hash)
        assert ok is False and att is None

        repro_hash = "4" * 64
        repro_toml = tmp_path / "repro.attestation.bth.toml"
        repro_toml.write_text(
            f"""[attestation]
kind = "repro_floor"
verdict = "PASS"
attested = {{ run_id = "run-r", output_path = "out/x.zarr", content_hash = "{repro_hash}" }}
seed_pin = 1
rerun_count = 2
rerun_digests = ["{repro_hash}", "{repro_hash}"]
created_by = "test-suite"
created_at = "2026-07-14T00:00:00Z"
""",
            encoding="utf-8",
        )
        register_attestation(repro_toml, cat_dir)
        ok_strict, _, att_strict = check_graduation_eligibility(
            cat_dir, repro_hash, min_strength="oracle_match"
        )
        assert ok_strict is False and att_strict is None

        ok_floor, reason_floor, att_floor = check_graduation_eligibility(
            cat_dir, repro_hash, min_strength="repro_floor"
        )
        assert ok_floor is True
        assert reason_floor == "ok"
        assert att_floor is not None and att_floor["verdict"] == "PASS"

        # Strictly read-only: nothing written to ledger or fold_trust_state.
        assert read_ledger_fragments(cat_dir) == []
        assert fold_trust_state(cat_dir, repro_hash) is None

    def test_validity_gates_hidden_suspect_and_unverifiable_zero_writes(
        self, tmp_path: Path
    ) -> None:
        _init_repo_with_defect_registry(tmp_path / "repo")
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        void_id = "66666666-0000-0000-0000-000000000001"
        suspect_id = "66666666-0000-0000-0000-000000000002"
        unv_id = "66666666-0000-0000-0000-000000000003"
        h_void = "a" * 64
        h_susp = "b" * 64
        h_unv = "c" * 64

        _seed_run_with_output(cat_dir, void_id, h_void, metadata={"aminx_version": "0.1.5"})
        _seed_run_with_output(cat_dir, suspect_id, h_susp, metadata={"aminx_version": "0.2.5"})
        _seed_run_with_output(cat_dir, unv_id, h_unv, metadata={})
        compact(cat_dir)

        _register_oracle_att(tmp_path, cat_dir, h_void, "PASS", "v.bth.toml", run_id=void_id)
        _register_oracle_att(tmp_path, cat_dir, h_susp, "PASS", "s.bth.toml", run_id=suspect_id)
        _register_oracle_att(tmp_path, cat_dir, h_unv, "PASS", "u.bth.toml", run_id=unv_id)

        # Hidden producing run refuses in both functions.
        ok, reason, att = check_graduation_eligibility(cat_dir, h_void, run_id=void_id)
        assert ok is False and "hidden" in reason and att is None
        with pytest.raises(GraduationRefused, match="hidden"):
            graduate_product(cat_dir, h_void, "ref", run_id=void_id)

        # Suspect producing run requires ack_suspect.
        ok, reason, att = check_graduation_eligibility(cat_dir, h_susp, run_id=suspect_id)
        assert ok is False and "suspect" in reason and att is None
        with pytest.raises(ResultSuspectUnacknowledgedError):
            graduate_product(cat_dir, h_susp, "ref", run_id=suspect_id)

        # Unverifiable producing run requires ack_unverifiable.
        ok, reason, att = check_graduation_eligibility(cat_dir, h_unv, run_id=unv_id)
        assert ok is False and "unverifiable" in reason and att is None
        with pytest.raises(ResultUnverifiableUnacknowledgedError):
            graduate_product(cat_dir, h_unv, "ref", run_id=unv_id)

        # Passing ack_suspect / ack_unverifiable makes check_graduation_eligibility True,
        # while performing ZERO acknowledgment_ledger or trust_ledger writes.
        ok_s, r_s, att_s = check_graduation_eligibility(
            cat_dir, h_susp, run_id=suspect_id, ack_suspect="orthogonal check passed"
        )
        ok_u, r_u, att_u = check_graduation_eligibility(
            cat_dir, h_unv, run_id=unv_id, ack_unverifiable="repro verified"
        )
        assert ok_s is True and r_s == "ok" and att_s is not None
        assert ok_u is True and r_u == "ok" and att_u is not None
        assert read_ledger_fragments(cat_dir) == []
        con = connect_read(cat_dir)
        try:
            tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
            if "acknowledgment_ledger" in tables:
                assert con.execute("SELECT COUNT(*) FROM acknowledgment_ledger").fetchone()[0] == 0
        finally:
            con.close()

        # By contrast, graduate_product records acknowledgments and promotes.
        rec = graduate_product(
            cat_dir,
            h_susp,
            "ref-susp",
            run_id=suspect_id,
            ack_suspect="orthogonal check passed",
        )
        assert rec.to_state == "promoted"
        con = connect_read(cat_dir)
        try:
            assert con.execute("SELECT COUNT(*) FROM acknowledgment_ledger").fetchone()[0] >= 1
        finally:
            con.close()
