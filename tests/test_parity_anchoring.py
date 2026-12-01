"""WP19: per-run prereg status and declaration anchoring (spec 261123 §7.3, §3.17).

Every test that asserts a status uses a fresh git repository with isolated HOME and XDG config.
Where a test needs "no repository above the sidecar", it monkeypatches the repository lookup for
that test only, so the result does not depend on where the temp directory lies.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from bathos.parity import anchoring
from bathos.parity import ledger as ledger_mod
from bathos.parity.declare import declare_parity_record
from bathos.parity.ledger import read_entries
from bathos.parity.schema import render_declaration_scaffold
from bathos.parity.store import ParityStoreConfigError
from bathos.prereg_status import (
    PREREG_BYPASSED,
    PREREG_COMMITTED,
    PREREG_UNCOMMITTED,
    PREREG_UNVERIFIABLE,
    REASON_ANCHOR_TIMEOUT,
    REASON_DECLARATION_ABSOLUTE,
    REASON_DECLARATION_LEDGERED,
    REASON_DECLARATION_MISSING,
    REASON_DECLARATION_NOT_LEDGERED,
    REASON_DECLARATION_OUTSIDE_REPO,
    REASON_DECLARATION_RECORD_MISMATCH,
    REASON_LEDGER_UNREADABLE,
    REASON_NO_LEDGER_ENTRY,
    REASON_NO_PARITY_STORE,
    REASON_NO_REPO,
    REASON_NO_SIDECAR_FLAG,
    REASON_SIDECAR_MATCHES_HEAD,
    REASON_SIDECAR_MODIFIED,
    REASON_SIDECAR_UNTRACKED,
    evaluate_prereg,
)
from bathos.sidecar import parse_sidecar

_RECORD = "demo-record-v1"
_OTHER = "other-record-v1"
_DECL = f"{_RECORD}.parity.bth.toml"
_V2_SUFFIX = "\n# version 2, declared while the run is in progress\n"

_SIDECAR_BODY = textwrap.dedent(
    """\
    [experiment]
    stage_name = "exploration"
    hypothesis = "anchoring fixture"

    [outcomes.ok]
    condition = "score > 0"
    decision = "keep"
    """
)


def _sidecar_text(record: str = _RECORD, declaration: str = _DECL) -> str:
    return _SIDECAR_BODY + f'\n[parity]\nrecord = "{record}"\ndeclaration = "{declaration}"\n'


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "isolated-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _project(
    tmp_path: Path, *, sub: str = "", sidecar_text: str | None = None
) -> tuple[Path, Path]:
    """A git repo with a committed sidecar (at `sub/` if given). Returns (repo, sidecar)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    sidecar_dir = repo / sub if sub else repo
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar = sidecar_dir / "s.bth.toml"
    sidecar.write_text(
        sidecar_text if sidecar_text is not None else _sidecar_text(), encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "sidecar")
    return repo, sidecar


def _declare(
    repo: Path,
    store: Path,
    *,
    text: str | None = None,
    record: str = _RECORD,
    decl_dir: Path | None = None,
    commit: bool = True,
) -> str:
    decl = (decl_dir or repo) / f"{record}.parity.bth.toml"
    decl.write_text(
        text if text is not None else render_declaration_scaffold(record), encoding="utf-8"
    )
    if commit:
        _git(repo, "add", "-A")
        digest = hashlib.sha256(decl.read_bytes()).hexdigest()[:8]
        _git(repo, "commit", "-q", "-m", f"decl {digest}")
    return declare_parity_record(decl, parity_store=store, repo_root=repo).declaration_sha256


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _evaluate(
    sidecar: Path,
    store: Path | None,
    *,
    record: str = _RECORD,
    decl: str = _DECL,
    budget: float = 10.0,
):
    """Evaluate as the runner does: the sha is the one of the bytes the sidecar parses from."""
    sc = parse_sidecar(sidecar)
    return evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=sc.source_sha256,
        parity_record=record,
        parity_declaration=decl,
        budget_s=budget,
        parity_store=store if store is not None else "none",
    )


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# --- the sidecar against HEAD ------------------------------------------------------------------


def test_committed_sidecar_and_ledgered_declaration_are_committed(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD)
    assert r.declaration_blob_sha256 == sha
    assert r.ledger_entry_id is not None and r.high_water_mark is not None
    assert r.store_mismatch is False


def test_sidecar_edited_after_commit_is_uncommitted_and_still_names_the_version(
    tmp_path: Path,
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    sidecar.write_text(sidecar.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    r = _evaluate(sidecar, store)  # the sha is of the edited bytes, as the runner would parse them
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_SIDECAR_MODIFIED)
    assert r.declaration_blob_sha256 == sha


def test_check_uses_the_sha_of_the_parsed_bytes_not_a_later_read(tmp_path: Path) -> None:
    # The runner parses the sidecar once. If the file changes on disk afterwards, the check still
    # compares HEAD with the parsed bytes' sha, so it cannot describe different bytes.
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    parsed_sha = parse_sidecar(sidecar).source_sha256
    sidecar.write_text("# changed on disk after parse\n", encoding="utf-8")
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=parsed_sha,
        parity_record=_RECORD,
        parity_declaration=_DECL,
        parity_store=store,
    )
    assert r.status == PREREG_COMMITTED


def test_untracked_sidecar_is_uncommitted(tmp_path: Path) -> None:
    repo, _committed = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    fresh = repo / "fresh.bth.toml"
    fresh.write_text(_sidecar_text(), encoding="utf-8")
    r = _evaluate(fresh, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_SIDECAR_UNTRACKED)


def test_sidecar_with_no_repository_above_it_is_unverifiable_not_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The repository lookup is monkeypatched for this test only, so the result does not depend on
    # where the temp directory lies.
    from bathos import prereg_status

    store = tmp_path / "store"
    # `declare` needs a git HEAD, so the declaring checkout is a real repository.
    declaring, _sidecar = _project(tmp_path)
    sha = _declare(declaring, store)
    monkeypatch.setattr(prereg_status, "_has_git_ancestor", lambda _directory: False)
    loose = tmp_path / "loose"
    loose.mkdir()
    sidecar = loose / "s.bth.toml"
    sidecar.write_text(_sidecar_text(), encoding="utf-8")
    (loose / _DECL).write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    assert _sha_of(loose / _DECL) == sha
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNVERIFIABLE, REASON_NO_REPO)
    assert r.declaration_blob_sha256 == sha


def test_detached_head_is_committed(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    _git(repo, "checkout", "-q", "--detach")
    assert _evaluate(sidecar, store).status == PREREG_COMMITTED


def test_sidecar_in_a_subdirectory_is_committed(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path, sub="experiments/run1")
    store = tmp_path / "store"
    sha = _declare(repo, store, decl_dir=sidecar.parent)
    r = _evaluate(sidecar, store)
    assert (r.status, r.declaration_blob_sha256) == (PREREG_COMMITTED, sha)


def test_git_dir_in_the_environment_cannot_redirect_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "no-such-index"))
    assert _evaluate(sidecar, store).status == PREREG_COMMITTED


# --- review item 1: the budget bounds the work ------------------------------------------------


def test_a_git_child_that_hangs_is_killed_at_the_deadline_and_leaves_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    bin_dir = tmp_path / "stubbin"
    bin_dir.mkdir()
    pidfile = tmp_path / "git.pid"
    stub = bin_dir / "git"
    stub.write_text(f'#!/bin/sh\necho $$ > "{pidfile}"\nexec sleep 60\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    sha = parse_sidecar(sidecar).source_sha256
    started = time.monotonic()
    r = evaluate_prereg(no_sidecar=False, sidecar_path=sidecar, sidecar_sha256=sha, budget_s=0.5)
    elapsed = time.monotonic() - started
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT)
    assert elapsed < 5.0
    pid = int(pidfile.read_text().strip())
    deadline = time.monotonic() + 3.0
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break  # gone: killed and reaped
        assert time.monotonic() < deadline, "the git child is still running after the deadline"
        time.sleep(0.05)


def test_ledger_reads_stop_at_the_deadline_and_do_not_continue_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    v1_text = render_declaration_scaffold(_RECORD)
    _declare(repo, store, text=v1_text)
    for i in range(2, 5):
        _declare(repo, store, text=v1_text + f"\n# version {i}\n")
    (repo / _DECL).write_text(v1_text, encoding="utf-8")  # the file is v1 again, not the newest
    reads: list[str] = []
    real_read = ledger_mod._read_entry_for_lookup

    def _slow_read(store_root, entry_id):
        reads.append(entry_id)
        time.sleep(0.3)
        return real_read(store_root, entry_id)

    monkeypatch.setattr(ledger_mod, "_read_entry_for_lookup", _slow_read)
    r = _evaluate(sidecar, store, budget=0.5)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT)
    time.sleep(1.2)  # long enough for a worker that ignored the deadline to finish the scan
    settled = len(reads)
    assert settled <= 2, reads
    time.sleep(0.6)
    assert len(reads) == settled, "ledger reads continued after the deadline"


# --- review item 2: the declaration path ------------------------------------------------------


def test_declaration_path_leaving_the_repository_with_dotdot_is_refused(tmp_path: Path) -> None:
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.parity.bth.toml").write_text(
        render_declaration_scaffold(_RECORD), encoding="utf-8"
    )
    repo, sidecar = _project(
        tmp_path, sidecar_text=_sidecar_text(declaration="../outside/x.parity.bth.toml")
    )
    r = _evaluate(sidecar, store, decl="../outside/x.parity.bth.toml")
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_OUTSIDE_REPO)
    assert r.declaration_blob_sha256 is None


def test_symlink_inside_the_repository_pointing_outside_is_refused(tmp_path: Path) -> None:
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "x.parity.bth.toml"
    target.write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    repo, sidecar = _project(
        tmp_path, sidecar_text=_sidecar_text(declaration="link.parity.bth.toml")
    )
    (repo / "link.parity.bth.toml").symlink_to(target)
    r = _evaluate(sidecar, store, decl="link.parity.bth.toml")
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_OUTSIDE_REPO)
    assert r.declaration_blob_sha256 is None


def test_dotdot_that_stays_inside_the_repository_is_allowed(tmp_path: Path) -> None:
    store = tmp_path / "store"
    repo, sidecar = _project(
        tmp_path, sub="sub", sidecar_text=_sidecar_text(declaration=f"../{_DECL}")
    )
    sha = _declare(repo, store)
    r = _evaluate(sidecar, store, decl=f"../{_DECL}")
    assert (r.status, r.declaration_blob_sha256) == (PREREG_COMMITTED, sha)


def test_declaration_path_leaving_the_sidecar_directory_is_refused_without_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos import prereg_status

    monkeypatch.setattr(prereg_status, "_has_git_ancestor", lambda _directory: False)
    store = tmp_path / "store"
    (tmp_path / "x.parity.bth.toml").write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    loose = tmp_path / "loose"
    loose.mkdir()
    sidecar = loose / "s.bth.toml"
    sidecar.write_text(_sidecar_text(declaration="../x.parity.bth.toml"), encoding="utf-8")
    r = _evaluate(sidecar, store, decl="../x.parity.bth.toml")
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_OUTSIDE_REPO)


def test_absolute_declaration_after_stripping_is_a_launch_refusal(tmp_path: Path) -> None:
    # Read back, the binding is recorded as an error (display still works); at launch the run is
    # uncommitted with that reason and nothing is read from the path.
    repo, sidecar = _project(tmp_path, sidecar_text=_sidecar_text(declaration=" /etc/passwd "))
    sc = parse_sidecar(sidecar)
    assert sc.parity_binding_error == REASON_DECLARATION_ABSOLUTE
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=sc.source_sha256,
        parity_binding_error=sc.parity_binding_error,
    )
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_ABSOLUTE)


# --- review item 3: the store is the declaration's, and a disagreement is recorded -----------


def test_anchor_uses_the_declarations_store_and_records_a_store_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    store_a = tmp_path / "store_a"
    store_b = tmp_path / "store_b"
    repo, sidecar = _project(
        tmp_path, sub="sub", sidecar_text=_sidecar_text(declaration=f"../{_DECL}")
    )
    # Two stores, one per directory level: the repository root and the sidecar's directory.
    (repo / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{store_a}"\n', encoding="utf-8"
    )
    (repo / "sub" / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{store_b}"\n', encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "store config")
    decl = repo / _DECL
    decl.write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "decl")
    # `declare` resolves from the declaration's directory: store_a.
    sha = declare_parity_record(decl, repo_root=repo).declaration_sha256
    assert any(e.declaration_sha256 == sha for e in read_entries(store_a))
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=parse_sidecar(sidecar).source_sha256,
        parity_record=_RECORD,
        parity_declaration=f"../{_DECL}",
    )
    assert (r.status, r.reason) == (PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD)
    assert r.declaration_blob_sha256 == sha
    assert r.store_mismatch is True


# --- the declaration: matched by sha, not by latest --------------------------------------------


def test_declaration_edited_before_launch_is_not_ledgered_even_when_the_sidecar_is_committed(
    tmp_path: Path,
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    decl.write_text(decl.read_text(encoding="utf-8") + _V2_SUFFIX, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit declaration, not declared")
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_NOT_LEDGERED)
    assert r.declaration_blob_sha256 == _sha_of(decl)
    assert r.ledger_entry_id is None


def test_revert_to_an_older_version_resolves_to_that_version(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    v1_text = render_declaration_scaffold(_RECORD)
    v1 = _declare(repo, store, text=v1_text)
    _declare(repo, store, text=v1_text + _V2_SUFFIX)
    v1_again = _declare(repo, store, text=v1_text)
    assert v1_again == v1
    r = _evaluate(sidecar, store)
    assert r.declaration_blob_sha256 == v1
    assert r.reason == REASON_SIDECAR_MATCHES_HEAD and r.status == PREREG_COMMITTED


def test_run_with_the_v2_file_names_v2_when_v1_and_v2_precede_launch(tmp_path: Path) -> None:
    # A mutant that returns the first (or any fixed) entry must fail this test.
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    v1_text = render_declaration_scaffold(_RECORD)
    v1 = _declare(repo, store, text=v1_text)
    v2 = _declare(repo, store, text=v1_text + _V2_SUFFIX)
    assert v1 != v2
    r = _evaluate(sidecar, store)
    assert r.status == PREREG_COMMITTED
    assert r.declaration_blob_sha256 == v2
    matched = {e.entry_id: e for e in read_entries(store)}[r.ledger_entry_id]
    assert matched.declaration_sha256 == v2


def test_declaration_for_another_record_is_a_mismatch(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    _declare(repo, store, record=_OTHER)
    sidecar.write_text(_sidecar_text(declaration=f"{_OTHER}.parity.bth.toml"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "point at other declaration")
    r = _evaluate(sidecar, store, decl=f"{_OTHER}.parity.bth.toml")
    assert r.reason == REASON_DECLARATION_RECORD_MISMATCH
    assert r.status == PREREG_UNCOMMITTED


def test_missing_declaration_file_is_recorded(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    (repo / _DECL).unlink()
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_MISSING)


def test_two_records_in_one_ledger_resolve_independently(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    sha_a = _declare(repo, store)
    sha_b = _declare(repo, store, record=_OTHER)
    sidecar_b = repo / "b.bth.toml"
    sidecar_b.write_text(_sidecar_text(_OTHER, f"{_OTHER}.parity.bth.toml"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "b sidecar")
    r_a = _evaluate(repo / "s.bth.toml", store)
    r_b = _evaluate(sidecar_b, store, record=_OTHER, decl=f"{_OTHER}.parity.bth.toml")
    assert (r_a.declaration_blob_sha256, r_b.declaration_blob_sha256) == (sha_a, sha_b)
    assert r_a.status == r_b.status == PREREG_COMMITTED


def test_record_without_ledger_entry_is_uncommitted_and_keeps_the_file_sha(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store, record=_OTHER)
    (repo / _DECL).write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_NO_LEDGER_ENTRY)
    assert r.declaration_blob_sha256 == _sha_of(repo / _DECL)
    assert r.ledger_entry_id is None


def test_empty_ledger_is_no_ledger_entry(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    (store / "ledger").mkdir(parents=True)
    (repo / _DECL).write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_NO_LEDGER_ENTRY)
    assert r.declaration_blob_sha256 == _sha_of(repo / _DECL)


# --- review item 8: the mark is taken before the declaration is read -------------------------


def test_a_declare_landing_while_the_file_is_read_is_not_treated_as_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    v1_text = render_declaration_scaffold(_RECORD)
    _declare(repo, store, text=v1_text)
    v2_text = v1_text + _V2_SUFFIX
    real_mark = anchoring.high_water_mark

    def _mark_then_declare_v2(root):
        mark = real_mark(root)  # the launch mark
        _declare(repo, store, text=v2_text)  # lands after the mark, before the file is hashed
        return mark

    monkeypatch.setattr(anchoring, "high_water_mark", _mark_then_declare_v2)
    r = _evaluate(sidecar, store)
    v2_sha = hashlib.sha256(v2_text.encode("utf-8")).hexdigest()
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_NOT_LEDGERED)
    assert r.declaration_blob_sha256 == v2_sha


# --- failure modes: recorded, never raised ----------------------------------------------------


def test_no_parity_store_is_uncommitted_with_no_declaration_sha(tmp_path: Path) -> None:
    # Without a store there is no ledger to compare with, and the lookup stops before reading the
    # file, so no sha is recorded (review item 8 orders the mark before the read).
    repo, sidecar = _project(tmp_path)
    (repo / _DECL).write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    r = _evaluate(sidecar, None)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_NO_PARITY_STORE)
    assert r.declaration_blob_sha256 is None


def test_store_config_error_is_recorded_and_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)

    def _malformed(**_kwargs):
        raise ParityStoreConfigError("malformed config")

    monkeypatch.setattr(anchoring, "resolve_parity_store", _malformed)
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_NO_PARITY_STORE)


def test_corrupt_newest_entry_is_ledger_unreadable(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    (store / "ledger" / "entry_999999999999.parquet").write_bytes(b"not parquet")
    r = _evaluate(sidecar, store)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_LEDGER_UNREADABLE)


def test_corrupt_entry_older_than_the_match_does_not_affect_the_lookup(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    (store / "ledger" / "entry_000000000000.parquet").write_bytes(b"old junk")
    r = _evaluate(sidecar, store)
    assert (r.status, r.declaration_blob_sha256) == (PREREG_COMMITTED, sha)


def test_anchor_past_the_budget_is_recorded_as_timeout_and_returns_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    real_mark = anchoring.high_water_mark

    def _slow(root):
        time.sleep(2.0)
        return real_mark(root)

    monkeypatch.setattr(anchoring, "high_water_mark", _slow)
    started = time.monotonic()
    r = _evaluate(sidecar, store, budget=0.2)
    elapsed = time.monotonic() - started
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT)
    assert elapsed < 1.5


def test_anchoring_writes_nothing_to_the_store(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    before = _snapshot(store)
    assert _evaluate(sidecar, store).status == PREREG_COMMITTED
    assert _snapshot(store) == before


# --- ordinary sidecars and --no-sidecar -------------------------------------------------------


def test_no_sidecar_flag_is_bypassed_without_any_io() -> None:
    r = evaluate_prereg(no_sidecar=True, sidecar_path=None, sidecar_sha256=None)
    assert (r.status, r.reason) == (PREREG_BYPASSED, REASON_NO_SIDECAR_FLAG)
    assert r.declaration_blob_sha256 is None


def test_ordinary_sidecar_is_committed_with_no_declaration(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path, sidecar_text=_SIDECAR_BODY)
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=parse_sidecar(sidecar).source_sha256,
    )
    assert (r.status, r.reason) == (PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD)
    assert r.declaration_blob_sha256 is None


_PROBE = textwrap.dedent(
    """\
    import sys
    from pathlib import Path
    from bathos.runner import run_script
    from bathos.catalog import read_runs
    rc = run_script([sys.executable, "s.py"], "plain", Path({catalog!r}), [], [], cwd=Path({proj!r}))
    (run,) = read_runs(Path({catalog!r}))
    print(
        rc,
        run.prereg_status,
        run.declaration_blob_sha256,
        "prereg_anchor" in (run.metadata or ""),
        "bathos.parity.anchoring" in sys.modules,
        "bathos.parity.ledger" in sys.modules,
    )
    """
)


def test_ordinary_run_records_its_status_and_no_anchor_and_loads_no_parity_module(
    tmp_path: Path,
) -> None:
    # A fresh interpreter. The assertion is on the run row's status value and on the absence of
    # anchor metadata: deleting the feature changes the status column, so this fails then.
    repo, _ = _project(tmp_path, sidecar_text=_SIDECAR_BODY)
    (repo / "s.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "script")
    code = _PROBE.format(catalog=str(tmp_path / "catalog"), proj=str(repo))
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env={**os.environ, "BTH_PARITY_STORE": "none"},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().splitlines()[-1] == "0 committed None False False False"


# --- record bound at launch, not at read-back (review item 5) ---------------------------------


def test_stored_record_without_declaration_reads_back_and_launches_uncommitted(
    tmp_path: Path,
) -> None:
    sidecar_text = _SIDECAR_BODY + '\n[parity]\nrecord = "demo-record-v1"\n'
    repo, sidecar = _project(tmp_path, sidecar_text=sidecar_text)
    sc = parse_sidecar(sidecar)  # reading for display must not raise
    assert sc.parity_record == _RECORD and sc.parity_binding_error == REASON_DECLARATION_MISSING
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=sc.source_sha256,
        parity_binding_error=sc.parity_binding_error,
    )
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_DECLARATION_MISSING)


def test_run_with_a_record_and_no_declaration_records_uncommitted_on_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    sidecar_text = _SIDECAR_BODY + '\n[parity]\nrecord = "demo-record-v1"\n'
    repo, _ = _project(tmp_path, sidecar_text=sidecar_text)
    (repo / "s.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "script")
    monkeypatch.setenv("BTH_PARITY_STORE", str(tmp_path / "store"))
    catalog = tmp_path / "catalog"
    assert run_script([sys.executable, "s.py"], "bad-binding", catalog, [], [], cwd=repo) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status == PREREG_UNCOMMITTED
    assert run.declaration_blob_sha256 is None
    assert json.loads(run.metadata)["prereg_anchor"]["reason"] == REASON_DECLARATION_MISSING


# --- review item 4: the anchor survives any script result -------------------------------------


def test_the_anchor_is_kept_when_the_script_result_is_a_list_or_forges_the_key() -> None:
    from bathos.runner import _merge_prereg_anchor

    anchor = {"status": "committed", "reason": "sidecar_matches_head"}
    as_list = json.loads(_merge_prereg_anchor("[1, 2]", anchor))
    assert as_list == {"prereg_anchor": anchor, "script_result": [1, 2]}

    forged = json.loads(
        _merge_prereg_anchor(
            '{"prereg_anchor": {"status": "committed", "reason": "forged"}, "x": 1}', anchor
        )
    )
    assert forged["prereg_anchor"] == anchor  # ours wins
    assert forged["x"] == 1

    empty = json.loads(_merge_prereg_anchor("", anchor))
    assert empty == {"prereg_anchor": anchor}


# --- drift, from the same lookup as the run anchor --------------------------------------------


def test_declaration_matching_the_ledgered_version_is_not_drift(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    assert anchoring.declaration_drift(_RECORD, repo / _DECL, parity_store=store) == (
        anchoring.DRIFT_MATCHES
    )


def test_declaration_edited_after_declare_is_drift(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    decl.write_text(decl.read_text(encoding="utf-8") + _V2_SUFFIX, encoding="utf-8")
    assert anchoring.declaration_drift(_RECORD, decl, parity_store=store) == (
        anchoring.DRIFT_DRIFTED
    )


def test_drift_check_for_a_record_without_ledger_entry(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)  # the ledger holds _RECORD only
    other_decl = repo / f"{_OTHER}.parity.bth.toml"
    other_decl.write_text(render_declaration_scaffold(_OTHER), encoding="utf-8")
    verdict = anchoring.declaration_drift(_OTHER, other_decl, parity_store=store)
    assert verdict == anchoring.DRIFT_NO_LEDGER_ENTRY


def test_drift_check_for_a_file_that_declares_another_record_is_unreadable(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    verdict = anchoring.declaration_drift(_OTHER, repo / _DECL, parity_store=store)
    assert verdict == anchoring.DRIFT_UNREADABLE


def test_drift_and_anchor_agree_on_the_same_file(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    lookup = anchoring.anchor_declaration(_RECORD, decl, parity_store=store)
    assert lookup.reason == REASON_DECLARATION_LEDGERED
    assert anchoring.declaration_drift(_RECORD, decl, parity_store=store) == (
        anchoring.DRIFT_MATCHES
    )


# --- the run row (runner wiring) --------------------------------------------------------------


def _anchored_project(tmp_path: Path, monkeypatch, store: Path) -> tuple[Path, Path, str]:
    repo, _sidecar = _project(tmp_path)
    (repo / "s.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "script")
    v1 = _declare(repo, store)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    return repo, tmp_path / "catalog", v1


def _meta(run) -> dict:
    return json.loads(run.metadata or "{}")


def test_run_row_names_the_version_in_force_even_when_declared_during_the_run(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    store = tmp_path / "store"
    repo, catalog, v1 = _anchored_project(tmp_path, monkeypatch, store)
    (repo / "s.py").write_text(
        "from pathlib import Path\n"
        "from bathos.parity.declare import declare_parity_record\n"
        "from bathos.parity.schema import render_declaration_scaffold\n"
        f"decl = Path({str(repo / _DECL)!r})\n"
        f"decl.write_text(render_declaration_scaffold({_RECORD!r}) + {_V2_SUFFIX!r}, encoding='utf-8')\n"
        f"declare_parity_record(decl, parity_store={str(store)!r}, repo_root=Path({str(repo)!r}))\n",
        encoding="utf-8",
    )
    assert run_script([sys.executable, "s.py"], "anchored", catalog, [], [], cwd=repo) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status == PREREG_COMMITTED
    assert run.declaration_blob_sha256 == v1
    assert len(read_entries(store)) == 2
    anchor_meta = _meta(run)["prereg_anchor"]
    assert anchor_meta["declaration_blob_sha256"] == v1
    assert anchor_meta["ledger_entry_id"] is not None and anchor_meta["high_water_mark"] is not None


def test_run_row_names_v2_when_v2_precedes_launch(tmp_path: Path, monkeypatch) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    store = tmp_path / "store"
    repo, catalog, _v1 = _anchored_project(tmp_path, monkeypatch, store)
    v2 = _declare(repo, store, text=render_declaration_scaffold(_RECORD) + _V2_SUFFIX)
    assert run_script([sys.executable, "s.py"], "anchored", catalog, [], [], cwd=repo) == 0
    (run,) = read_runs(catalog)
    assert run.declaration_blob_sha256 == v2


def test_run_completes_and_records_no_parity_store_when_the_store_is_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    repo, catalog, _v1 = _anchored_project(tmp_path, monkeypatch, tmp_path / "store")

    def _unavailable(**_kwargs):
        raise ParityStoreConfigError("store config is malformed")

    monkeypatch.setattr(anchoring, "resolve_parity_store", _unavailable)
    assert run_script([sys.executable, "s.py"], "anchored", catalog, [], [], cwd=repo) == 0
    (run,) = read_runs(catalog)
    assert run.prereg_status == PREREG_UNCOMMITTED
    assert run.declaration_blob_sha256 is None
    assert _meta(run)["prereg_anchor"]["reason"] == REASON_NO_PARITY_STORE


def test_run_started_by_the_runner_is_evidence_under_g03_with_the_real_clock(
    tmp_path: Path, monkeypatch
) -> None:
    """Production order (WP05a, G03): the runner anchors the declaration, then stamps the run row.

    No frozen clock. The stored run's timestamp is at or after its anchor entry's ``appended_at``, and
    ``classify_run`` accepts it as evidence (G03 and G05: the stage is confirmatory).
    """
    from datetime import UTC, datetime

    from bathos.catalog import read_runs
    from bathos.parity.grader_core import (
        build_grade_context,
        classify_run,
        declaration_entries_by_sha,
    )
    from bathos.parity.ledger import high_water_mark
    from bathos.runner import run_script

    store = tmp_path / "store"
    repo, _sidecar = _project(
        tmp_path,
        sidecar_text=_sidecar_text().replace('stage_name = "exploration"', 'stage_name = "validation"'),
    )
    (repo / "s.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "script")
    v1 = _declare(repo, store)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    catalog = tmp_path / "catalog"

    assert run_script([sys.executable, "s.py"], "anchored", catalog, [], [], cwd=repo) == 0

    (run,) = read_runs(catalog)
    assert run.declaration_blob_sha256 == v1
    assert run.epistemic_class == "confirmatory"
    (anchor,) = [e for e in read_entries(store) if e.declaration_sha256 == v1]
    started = run.timestamp if run.timestamp.tzinfo is not None else run.timestamp.replace(tzinfo=UTC)
    assert started >= datetime.fromisoformat(anchor.appended_at)

    context = build_grade_context(
        record_id=_RECORD,
        store_root=store,
        ledger_high_water_mark=high_water_mark(store),
        runs_by_id={run.id: run},
    )
    ordering = classify_run(run, declaration_entries_by_sha(context))
    assert ordering.is_evidence, ordering.flags
