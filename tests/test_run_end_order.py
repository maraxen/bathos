"""The finished run is stored before its outputs are hashed: a kill in between loses only hashes."""

import sys
from pathlib import Path

import pytest

from bathos.errors import RunBundleInvalidError
from bathos.output_tiers import reference
from bathos.query import list_runs
from bathos.run_bundle import export_run_bundle
from bathos.runner import run_script
from tests.test_outputs_remote_binding import _init_log_catalog, _setup_repo

_SIDECAR = (
    '[experiment]\nhypothesis = "h h h"\n[outcomes.pass]\ncondition = "x > 0"\ndecision = "k"\n'
    '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "f"\n[result_schema]\nx = "float"\n'
)


class _Killed(BaseException):
    """Stands for SIGTERM: nothing in the runner may catch it."""


@pytest.mark.parametrize("mode", ["legacy", "log", "log-with-roots"])
def test_a_kill_during_hashing_leaves_the_finished_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    log_mode = mode != "legacy"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BTH_PROJECTS_FILE", str(tmp_path / "home" / ".bth" / "projects.toml"))
    catalog = tmp_path / "cat"
    if log_mode:
        _init_log_catalog(catalog)
    repo, _ = _setup_repo(tmp_path / "repo", slug="proj_kill")
    script = repo / "scripts" / "explore" / "probe.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "import json, os\nfrom pathlib import Path\nPath('out.bin').write_text('big')\n"
        "Path('made').mkdir(exist_ok=True); Path('made/out.bin').write_text('big')\n"
        "Path(os.environ['BTH_RESULTS_PATH']).write_text(json.dumps({'x': 1.0}))\n",
        encoding="utf-8",
    )
    roots = '[outputs]\nroots = ["made"]\n' if mode == "log-with-roots" else ""
    (script.parent / "probe.bth.toml").write_text(_SIDECAR + roots, encoding="utf-8")

    real = reference.hash_file
    seen = []  # what a reader sees while hashing: a real kill runs no exit handler

    def killed(path, *args, **kwargs):
        if Path(path).name == "out.bin":
            seen.extend(list_runs(catalog, project="proj_kill"))
            raise _Killed
        return real(path, *args, **kwargs)

    monkeypatch.setattr(reference, "hash_file", killed)
    with pytest.raises(_Killed):
        run_script([sys.executable, str(script)], "proj_kill", catalog, ["out.bin"], [], cwd=repo)

    (run,) = seen
    assert (run.status, run.exit_code, run.outcome) == ("completed", 0, "pass")
    if mode == "log-with-roots":
        with pytest.raises(RunBundleInvalidError, match=r"\[outputs\] roots \(never hashed"):
            export_run_bundle(run.id, tmp_path / "a.tar", include_outputs=True, catalog_dir=catalog)
