"""WP19: sidecar `[parity] record` key and run-start declaration anchoring (spec 261123 §7.3, §3.17)."""

from __future__ import annotations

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
