"""Two messages: a record whose base is not in the store, and a pinned metric in a folder that counts."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.cli_cyclopts import app
from bathos.parity.grader import _extract_evidence_script_refs
from bathos.parity.grader_kinds import run_plugin_metric_subprocess
from bathos.parity.schema import ParityValidationError
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests.test_parity_wp51_claim_binding import (  # noqa: F401 - the fixtures apply here too
    _declare_chained_on,
    _ledger_clock_frozen,
    _our_code_key_seeded,
    _scaffold_judgements_recorded,
    _setup_parity_workspace,
)


@pytest.mark.parametrize("held", [True, False])
def test_register_says_that_no_claim_takes_a_record_without_its_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], held: bool
) -> None:
    fx = _setup_parity_workspace(tmp_path, record_id="demo-regbase-v1")
    monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
    chained = _declare_chained_on(
        fx,
        record_id="demo-regchain-v1",
        base_decl_sha=fx["decl_sha"],
        base_result_path=fx["graded"].result_path,
    )
    if not held:  # as after an import of the chained record alone
        ParityStore(fx["store"]).blob_path(fx["decl_sha"]).unlink()
    capsys.readouterr()
    args: list[Any] = ["parity", "register", str(fx["repo"] / "demo-regchain-v1.parity.bth.toml")]
    args += [
        "--result-path",
        str(chained["graded"].result_path),
        "--parity-store",
        str(fx["store"]),
    ]
    args += ["--catalog-dir", str(fx["cat"])]
    try:
        app(args)
    except SystemExit as exc:
        assert not exc.code
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "No claim takes this record yet" in line]
    assert "PASSES" in out and len(lines) == (0 if held else 1), out
    if not held:
        assert "bth parity import <bundle>" in lines[0] and "demo-regbase-v1" in lines[0]


def _metric(folder: Path) -> tuple[str, Path]:
    file = folder / "metric.py"
    file.write_text("def fn(o, r, **_k):\n    return {'value': 0.0}\n", encoding="utf-8")
    return hashlib.sha256(file.read_bytes()).hexdigest(), file


def test_a_pinned_metric_beside_a_file_of_the_command_line_is_told_why(tmp_path: Path) -> None:
    folder = tmp_path / "declarations"
    folder.mkdir()
    (tmp_path / "scripts").mkdir()
    script, declaration = tmp_path / "scripts/run.py", folder / "a.parity.bth.toml"
    script.write_text("", encoding="utf-8")
    declaration.write_text("", encoding="utf-8")
    sha, _file = _metric(folder)
    x = np.ones(2, dtype=np.float32)

    def measure(*argv: Path) -> Any:
        run = Run(
            project_slug="demo",
            command="bth run",
            argv=[str(a) for a in argv],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
        )
        paths, _shas = _extract_evidence_script_refs(run=run)
        return run_plugin_metric_subprocess(
            impl=f"file:metric.py:fn@{sha}",
            metric_id="m",
            ours_arrays={"a": x},
            ref_arrays={"a": x},
            record_root=folder,
            evidence_script_paths=paths,
            require_ci=False,
        )

    measure(script)
    with pytest.raises(ParityValidationError, match="G12_PLUGIN_BOUNDARY_VIOLATION") as refused:
        measure(script, declaration)
    text = str(refused.value)
    assert f"lies under {folder}, a folder" in text and str(declaration) in text
    assert "named on the run's command line" in text
