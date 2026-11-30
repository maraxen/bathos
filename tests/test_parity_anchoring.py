"""WP19: sidecar `[parity] record` key and run-start declaration anchoring (spec 261123 §7.3, §3.17)."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from bathos.sidecar import SidecarError, parse_sidecar

_BASE_SIDECAR = textwrap.dedent(
    """\
    [experiment]
    stage_name = "exploration"
    hypothesis = "anchoring fixture"

    [outcomes.ok]
    condition = "score > 0"
    decision = "keep"
    """
)


def _write_sidecar(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "s.bth.toml"
    path.write_text(_BASE_SIDECAR + extra, encoding="utf-8")
    return path


def test_sidecar_parity_record_is_parsed(tmp_path: Path) -> None:
    path = _write_sidecar(tmp_path, '\n[parity]\nrecord = "aminx-ligandmpnn-score-v1"\n')
    assert parse_sidecar(path).parity_record == "aminx-ligandmpnn-score-v1"


def test_sidecar_without_parity_table_has_no_record(tmp_path: Path) -> None:
    # Ordinary sidecars keep the field empty: nothing about parity applies to them.
    assert parse_sidecar(_write_sidecar(tmp_path)).parity_record == ""


@pytest.mark.parametrize("bad", ['"../escape"', '"A-UPPER"', '"x"', '""'])
def test_malformed_parity_record_is_rejected(tmp_path: Path, bad: str) -> None:
    # Same shape as the declaration's record_id (§3.2): ^[a-z0-9][a-z0-9._-]{2,80}$.
    path = _write_sidecar(tmp_path, f"\n[parity]\nrecord = {bad}\n")
    with pytest.raises(SidecarError):
        parse_sidecar(path)


def test_parity_table_without_record_is_rejected(tmp_path: Path) -> None:
    path = _write_sidecar(tmp_path, "\n[parity]\n")
    with pytest.raises(SidecarError):
        parse_sidecar(path)


# --- run-start anchoring (anchor_run) -------------------------------------------------------

import subprocess  # noqa: E402

from bathos.parity import anchoring  # noqa: E402
from bathos.parity.anchoring import (  # noqa: E402
    PREREG_COMMITTED,
    PREREG_UNCOMMITTED,
    PREREG_UNVERIFIABLE,
    anchor_run,
)
from bathos.parity.declare import declare_parity_record  # noqa: E402
from bathos.parity.schema import render_declaration_scaffold  # noqa: E402
from bathos.parity.store import ParityStoreConfigError  # noqa: E402

_RECORD = "demo-record-v1"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _repo_with_committed_sidecar(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    sidecar = repo / "s.bth.toml"
    sidecar.write_text(_BASE_SIDECAR + f'\n[parity]\nrecord = "{_RECORD}"\n', encoding="utf-8")
    _git(repo, "add", "s.bth.toml")
    _git(repo, "commit", "-q", "-m", "sidecar")
    return repo, sidecar


def _declare(repo: Path, store: Path, text: str | None = None) -> str:
    decl = repo / f"{_RECORD}.parity.bth.toml"
    decl.write_text(
        text if text is not None else render_declaration_scaffold(_RECORD), encoding="utf-8"
    )
    _git(repo, "add", decl.name)
    _git(repo, "commit", "-q", "-m", f"decl {len(text or '')}")
    return declare_parity_record(decl, parity_store=store, repo_root=repo).declaration_sha256


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_committed_sidecar_and_declared_record_anchor_as_committed(tmp_path: Path) -> None:
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    anchor = anchor_run(_RECORD, sidecar, parity_store=store)
    assert anchor.prereg_status == PREREG_COMMITTED
    assert anchor.declaration_blob_sha256 == sha


def test_sidecar_edited_after_commit_is_uncommitted_and_still_names_the_version(
    tmp_path: Path,
) -> None:
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    sidecar.write_text(sidecar.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    anchor = anchor_run(_RECORD, sidecar, parity_store=store)
    assert anchor.prereg_status == PREREG_UNCOMMITTED
    assert anchor.declaration_blob_sha256 == sha


def test_untracked_sidecar_is_uncommitted(tmp_path: Path) -> None:
    repo, _committed = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    fresh = repo / "fresh.bth.toml"
    fresh.write_text(_BASE_SIDECAR + f'\n[parity]\nrecord = "{_RECORD}"\n', encoding="utf-8")
    assert anchor_run(_RECORD, fresh, parity_store=store).prereg_status == PREREG_UNCOMMITTED


def test_evidence_run_for_a_record_without_ledger_entry_is_uncommitted(tmp_path: Path) -> None:
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    anchor = anchor_run("other-record-v1", sidecar, parity_store=store)
    assert anchor.prereg_status == PREREG_UNCOMMITTED
    assert anchor.declaration_blob_sha256 is None


def test_sidecar_outside_any_repo_is_unverifiable_not_committed(tmp_path: Path) -> None:
    repo, _committed = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    loose = tmp_path / "loose"
    loose.mkdir()
    sidecar = loose / "s.bth.toml"
    sidecar.write_text(_BASE_SIDECAR + f'\n[parity]\nrecord = "{_RECORD}"\n', encoding="utf-8")
    anchor = anchor_run(_RECORD, sidecar, parity_store=store)
    assert anchor.prereg_status == PREREG_UNVERIFIABLE
    assert anchor.declaration_blob_sha256 == sha


def test_no_parity_store_is_uncommitted_and_does_not_raise(tmp_path: Path) -> None:
    _repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    anchor = anchor_run(_RECORD, sidecar, parity_store="none")
    assert anchor.prereg_status == PREREG_UNCOMMITTED
    assert anchor.declaration_blob_sha256 is None


def test_store_resolution_failure_is_recorded_and_never_raised(tmp_path: Path, monkeypatch) -> None:
    _repo, sidecar = _repo_with_committed_sidecar(tmp_path)

    def _malformed(**_kwargs):
        raise ParityStoreConfigError("malformed config")

    monkeypatch.setattr(anchoring, "resolve_parity_store", _malformed)
    anchor = anchor_run(_RECORD, sidecar)
    assert anchor.prereg_status == PREREG_UNCOMMITTED
    assert anchor.declaration_blob_sha256 is None
    assert "ParityStoreConfigError" in anchor.reason


def test_corrupt_ledger_is_recorded_and_never_raised(tmp_path: Path) -> None:
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    (store / "ledger" / "entry_999999999999.parquet").write_bytes(b"not parquet")
    anchor = anchor_run(_RECORD, sidecar, parity_store=store)
    assert anchor.prereg_status == PREREG_UNCOMMITTED
    assert anchor.declaration_blob_sha256 is None


def test_anchoring_writes_nothing_to_the_store(tmp_path: Path) -> None:
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    before = _snapshot(store)
    assert anchor_run(_RECORD, sidecar, parity_store=store).prereg_status == PREREG_COMMITTED
    assert _snapshot(store) == before


def test_version_lookup_is_bounded_by_the_mark_taken_at_launch(tmp_path: Path, monkeypatch) -> None:
    # A declare that lands between the high-water mark and the ledger read must not be seen:
    # the lookup is bounded by the mark taken at launch (read_entries(up_to=mark)).
    repo, sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    v1 = _declare(repo, store)
    real_mark = anchoring.high_water_mark

    def _mark_then_declare_v2(root):
        mark = real_mark(root)
        _declare(repo, store, text=render_declaration_scaffold(_RECORD) + _V2_SUFFIX)
        return mark

    monkeypatch.setattr(anchoring, "high_water_mark", _mark_then_declare_v2)
    anchor = anchor_run(_RECORD, sidecar, parity_store=store)
    assert anchor.declaration_blob_sha256 == v1


# --- declaration drift ----------------------------------------------------------------------


def test_declaration_matching_the_ledgered_version_is_not_drift(tmp_path: Path) -> None:
    repo, _sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / f"{_RECORD}.parity.bth.toml"
    assert anchoring.declaration_drift(_RECORD, decl, parity_store=store) == anchoring.DRIFT_MATCHES


def test_declaration_edited_after_declare_is_drift(tmp_path: Path) -> None:
    # An edit before the first run, after the declaration was committed, is caught (§7.3).
    repo, _sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / f"{_RECORD}.parity.bth.toml"
    decl.write_text(decl.read_text(encoding="utf-8") + _V2_SUFFIX, encoding="utf-8")
    assert anchoring.declaration_drift(_RECORD, decl, parity_store=store) == anchoring.DRIFT_DRIFTED


def test_drift_check_for_a_record_without_ledger_entry(tmp_path: Path) -> None:
    repo, _sidecar = _repo_with_committed_sidecar(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / f"{_RECORD}.parity.bth.toml"
    verdict = anchoring.declaration_drift("other-record-v1", decl, parity_store=store)
    assert verdict == anchoring.DRIFT_NO_LEDGER_ENTRY


# --- the run row (runner wiring) ------------------------------------------------------------

_V2_SUFFIX = "\n# version 2, declared while the run is in progress\n"


def _anchored_project(tmp_path: Path, monkeypatch, store: Path) -> tuple[Path, Path, str]:
    """A git project with a committed sidecar naming the record, a committed script, and a v1
    declaration. Returns (repo, catalog, v1 sha)."""
    repo, _sidecar = _repo_with_committed_sidecar(tmp_path)
    script = repo / "s.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "s.py")
    _git(repo, "commit", "-q", "-m", "script")
    v1 = _declare(repo, store)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return repo, tmp_path / "catalog", v1


def _run_script(run_script, repo: Path, catalog: Path) -> int:
    return run_script([sys.executable, "s.py"], "anchored", catalog, [], [], cwd=repo)


def test_run_row_names_the_version_in_force_even_when_declared_during_the_run(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    store = tmp_path / "store"
    repo, catalog, v1 = _anchored_project(tmp_path, monkeypatch, store)
    # The script itself declares v2 (a new blob, a new ledger entry) before it exits.
    (repo / "s.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from bathos.parity.declare import declare_parity_record\n"
        f"decl = Path({str(repo / f'{_RECORD}.parity.bth.toml')!r})\n"
        "from bathos.parity.schema import render_declaration_scaffold\n"
        f"decl.write_text(render_declaration_scaffold({_RECORD!r}) + {_V2_SUFFIX!r}, encoding='utf-8')\n"
        f"print(declare_parity_record(decl, parity_store={str(store)!r}, repo_root=Path({str(repo)!r})).declaration_sha256)\n",
        encoding="utf-8",
    )
    assert _run_script(run_script, repo, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status == PREREG_COMMITTED
    assert run.declaration_blob_sha256 == v1
    # The declare really happened during the run: the ledger now holds two versions.
    from bathos.parity.ledger import read_entries

    assert len(read_entries(store)) == 2


def test_ordinary_run_keeps_both_columns_null_and_never_touches_anchoring(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "s.py").write_text("print('ok')\n", encoding="utf-8")
    (proj / "s.bth.toml").write_text(_BASE_SIDECAR, encoding="utf-8")  # no [parity] table
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("anchoring must not run for a sidecar without [parity] record")

    monkeypatch.setattr(anchoring, "anchor_run", _must_not_run)
    catalog = tmp_path / "catalog"
    assert run_script([sys.executable, "s.py"], "plain", catalog, [], [], cwd=proj) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status is None and run.declaration_blob_sha256 is None


def test_run_completes_and_records_uncommitted_when_the_store_is_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    repo, catalog, _v1 = _anchored_project(tmp_path, monkeypatch, tmp_path / "store")

    def _unavailable(**_kwargs):
        raise ParityStoreConfigError("store config is malformed")

    monkeypatch.setattr(anchoring, "resolve_parity_store", _unavailable)
    assert _run_script(run_script, repo, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status == PREREG_UNCOMMITTED
    assert run.declaration_blob_sha256 is None
