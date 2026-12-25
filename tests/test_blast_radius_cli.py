"""Blast-radius CLI tests (backlog #4551). Uses typer.testing.CliRunner.

Mirrors tests/test_attestation_cli.py conventions (BTH_CATALOG_DIR env override +
monkeypatch.chdir into a real git repo for resolve_workspace()'s git-toplevel rung).
"""

from __future__ import annotations

import json
import subprocess

import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init"], r)
    _git(["config", "user.email", "test@example.com"], r)
    _git(["config", "user.name", "Test"], r)
    (r / "foo.py").write_text("a = 1\n")
    _git(["add", "foo.py"], r)
    _git(["commit", "-m", "initial"], r)
    return r


@pytest.fixture
def catalog_dir(tmp_path):
    cat = tmp_path / "catalog"
    init_catalog(cat)
    return cat


def _fix_commit(repo):
    (repo / "foo.py").write_text("a = 2\n")
    _git(["add", "foo.py"], repo)
    _git(["commit", "-m", "fix bug"], repo)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()



def _catalogued(run_id: str, catalog_dir) -> None:
    """`clear` and `blast-status` refuse a run id that is not in the catalog."""
    write_run(
        Run(
            id=run_id,
            project_slug="p",
            command="x.py",
            argv=["x.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
        ),
        catalog_dir,
    )

class TestBlastRadiusAssessCmd:
    def test_assess_by_commit_flags_matching_run(self, repo, catalog_dir, monkeypatch):
        pre_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        run = Run(
            project_slug="p", command="foo.py", argv=["foo.py"],
            git_hash=pre_sha, git_branch="main", git_dirty=False,
        )
        write_run(run, catalog_dir)
        fix_sha = _fix_commit(repo)

        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "assess", "--commit", fix_sha])

        assert result.exit_code == 0, result.output
        assert "foo.py" in result.output
        assert json.loads(result.output)["flagged_count"] == 1

        status = runner.invoke(app, ["query", "blast-status", "run", run.id])
        assert json.loads(status.output)["status"] == "affected"

    def test_assess_requires_an_anchor(self, repo, catalog_dir, monkeypatch):
        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "assess"])
        assert result.exit_code != 0

    def test_assess_by_dependency_flag(self, repo, catalog_dir, monkeypatch):
        (repo / "uv.lock").write_text("old\n")
        from bathos.checker import hash_dependency_lock

        old_hash = hash_dependency_lock(repo)
        run = Run(
            project_slug="p", command="foo.py", argv=["foo.py"],
            git_hash="abc", git_branch="main", git_dirty=False,
            dependency_lock_sha256=old_hash,
        )
        write_run(run, catalog_dir)
        (repo / "uv.lock").write_text("new\n")

        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "assess", "--dependency"])

        assert result.exit_code == 0, result.output
        assert '"anchor_kind": "dependency"' in result.output

    def test_assess_instrument_range_where_and_noncode_anchors(
        self, repo, catalog_dir, monkeypatch
    ):
        sc_dir = repo / "scripts" / "experiments"
        sc_dir.mkdir(parents=True)
        sc = sc_dir / "exp_cli.bth.toml"
        sc.write_text('[experiment]\nhypothesis = "h"\n')

        r1 = Run(
            project_slug="p",
            command="python scripts/experiments/exp_cli.py --data data/in.parquet",
            argv=["python", "scripts/experiments/exp_cli.py", "--data", "data/in.parquet"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            sidecar_path="scripts/experiments/exp_cli.bth.toml",
            dependency_provenance=json.dumps({"aminx_version": "0.5.5"}),
            metadata=json.dumps({"parity_regime": {"multichain": True}}),
        )
        r2 = Run(
            project_slug="p",
            command="python other.py",
            argv=["python", "other.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            dependency_provenance=json.dumps({"aminx_version": "0.5.5"}),
            metadata=json.dumps({"parity_regime": {"multichain": False}}),
        )
        write_run(r1, catalog_dir)
        write_run(r2, catalog_dir)

        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

        res_inst = runner.invoke(
            app,
            [
                "blast-radius",
                "assess",
                "--instrument",
                "aminx>=0.2.0,<0.5.6",
                "--where",
                "parity_regime.multichain = true",
                "--no-flag",
            ],
        )
        assert res_inst.exit_code == 0, res_inst.output
        data_inst = json.loads(res_inst.output)
        assert data_inst["anchor_kind"] == "instrument"
        assert data_inst["anchor_value"] == "aminx>=0.2.0,<0.5.6 [where: parity_regime.multichain = true]"
        assert [m["run_id"] for m in data_inst["affected"]] == [r1.id]
        assert r2.id in data_inst["unaffected_run_ids"]

        res_sc = runner.invoke(
            app,
            ["blast-radius", "assess", "--sidecar", "scripts/experiments/exp_cli.bth.toml", "--no-flag"],
        )
        assert res_sc.exit_code == 0, res_sc.output
        assert [m["run_id"] for m in json.loads(res_sc.output)["affected"]] == [r1.id]

        res_art = runner.invoke(
            app,
            ["blast-radius", "assess", "--input-artifact", "data/in.parquet", "--no-flag"],
        )
        assert res_art.exit_code == 0, res_art.output
        assert [m["run_id"] for m in json.loads(res_art.output)["affected"]] == [r1.id]

    def test_assess_rejects_empty_where_and_where_without_instrument(
        self, repo, catalog_dir, monkeypatch
    ):
        fix_sha = _fix_commit(repo)
        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

        res_empty = runner.invoke(
            app, ["blast-radius", "assess", "--instrument", "aminx<0.5.6", "--where", ""]
        )
        assert res_empty.exit_code != 0

        res_non_inst = runner.invoke(
            app, ["blast-radius", "assess", "--commit", fix_sha, "--where", "true"]
        )
        assert res_non_inst.exit_code != 0


class TestBlastRadiusClearCmd:
    def test_clear_requires_reason(self, catalog_dir, monkeypatch):
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "clear", "run", "run-x"])
        assert result.exit_code != 0

    def test_clear_writes_record(self, catalog_dir, monkeypatch):
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        _catalogued("run-x", catalog_dir)
        result = runner.invoke(
            app,
            [
                "blast-radius",
                "clear",
                "run",
                "run-x",
                "--anchor-kind",
                "instrument",
                "--anchor-value",
                "aminx<0.5.6 [where: multichain = true]",
                "--reason",
                "verified fine",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["to_state"] == "cleared"
        assert data["anchor_kind"] == "instrument"
        assert data["anchor_value"] == "aminx<0.5.6 [where: multichain = true]"


class TestBlastRadiusHookCmds:
    """Backlog #4555 CLI surface: install-hook/uninstall-hook/shadow-check/shadow-log."""

    def test_install_then_uninstall_hook(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        result = runner.invoke(app, ["blast-radius", "install-hook"])
        assert result.exit_code == 0, result.output
        assert (repo / ".bth" / "hooks" / "post-commit").exists()

        result = runner.invoke(app, ["blast-radius", "uninstall-hook"])
        assert result.exit_code == 0, result.output
        assert not (repo / ".bth" / "hooks").exists()

    def test_uninstall_without_install_errors(self, repo, monkeypatch):
        monkeypatch.chdir(repo)
        result = runner.invoke(app, ["blast-radius", "uninstall-hook"])
        assert result.exit_code != 0

    def test_shadow_check_records_and_shadow_log_lists_it(self, repo, catalog_dir, monkeypatch):
        from bathos.blast_radius import fold_blast_radius_state

        pre_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        run = Run(
            project_slug="p", command="foo.py", argv=["foo.py"],
            git_hash=pre_sha, git_branch="main", git_dirty=False,
        )
        write_run(run, catalog_dir)

        (repo / "foo.py").write_text("a = 2\n")
        _git(["add", "foo.py"], repo)
        _git(["commit", "-m", "fix bug"], repo)
        fix_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "shadow-check", fix_sha])
        assert result.exit_code == 0, result.output
        assert fold_blast_radius_state(catalog_dir, "shadow_trigger", fix_sha) == "shadow_only"

        log_result = runner.invoke(app, ["query", "shadow-log"])
        assert log_result.exit_code == 0, log_result.output
        assert fix_sha[:9] in log_result.output

    def test_shadow_check_no_parent_commit_does_not_error(self, repo, catalog_dir, monkeypatch):
        first_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
        result = runner.invoke(app, ["blast-radius", "shadow-check", first_sha])
        assert result.exit_code == 0, result.output


def test_query_blast_status_reports_unverifiable_and_fails_on_db_error(
    catalog_dir, tmp_path, monkeypatch
):
    from bathos.blast_radius import BlastRadiusRecord, append_ledger_record

    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-unv-cli",
            to_state="unverifiable",
            reason="UNKNOWN_CODE",
        ),
        catalog_dir,
    )
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
    ok_res = runner.invoke(app, ["query", "blast-status", "run", "run-unv-cli"])
    assert ok_res.exit_code == 0, ok_res.output
    assert json.loads(ok_res.output)["status"] == "unverifiable"

    corrupt_cat = tmp_path / "corrupt_cli_cat"
    corrupt_cat.mkdir()
    (corrupt_cat / "bathos.db").write_bytes(b"corrupt db bytes")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(corrupt_cat))
    err_res = runner.invoke(app, ["query", "blast-status", "run", "run-unv-cli"])
    assert err_res.exit_code != 0
    assert "clean" not in err_res.output.lower()
