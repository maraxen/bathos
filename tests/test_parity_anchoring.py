"""WP19: per-run prereg status and declaration anchoring (spec 261123 §7.3, §3.17).

Every test that asserts a status uses a fresh git repository with isolated HOME and XDG config,
so the result does not depend on the machine's git configuration or on whether the temp dir lies
inside another repository.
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
    REASON_DECLARATION_LEDGERED,
    REASON_DECLARATION_MISSING,
    REASON_DECLARATION_NOT_LEDGERED,
    REASON_DECLARATION_RECORD_MISMATCH,
    REASON_LEDGER_UNREADABLE,
    REASON_NO_LEDGER_ENTRY,
    REASON_NO_PARITY_STORE,
    REASON_NO_REPO,
    REASON_NO_SIDECAR_FLAG,
    REASON_SIDECAR_MATCHES_HEAD,
    REASON_SIDECAR_MODIFIED,
    REASON_SIDECAR_UNTRACKED,
    _has_git_ancestor,
    evaluate_prereg,
)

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
    return evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=_sha_of(sidecar),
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


def test_sidecar_edited_after_commit_is_uncommitted_and_still_names_the_version(
    tmp_path: Path,
) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    sha = _declare(repo, store)
    sidecar.write_text(sidecar.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=_sha_of(sidecar),  # the sha of the edited file, as the runner would read it
        parity_record=_RECORD,
        parity_declaration=_DECL,
        parity_store=store,
    )
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_SIDECAR_MODIFIED)
    assert r.declaration_blob_sha256 == sha


def test_check_uses_the_sha_the_runner_read_not_a_second_read(tmp_path: Path) -> None:
    # The runner hashed the sidecar when it parsed it. If the file changes on disk afterwards, the
    # check still compares HEAD with the parse-time sha, so it does not re-read the file.
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    parse_time_sha = _sha_of(sidecar)
    sidecar.write_text("# changed on disk after parse\n", encoding="utf-8")
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=sidecar,
        sidecar_sha256=parse_time_sha,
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


def test_sidecar_outside_any_repo_is_unverifiable_not_committed(tmp_path: Path) -> None:
    store = tmp_path / "store"
    repo = tmp_path / "declared"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "x").write_text("x", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "x")
    sha = _declare(repo, store)
    loose = tmp_path / "loose"
    loose.mkdir()
    sidecar = loose / "s.bth.toml"
    sidecar.write_text(_sidecar_text(), encoding="utf-8")
    decl = loose / _DECL
    decl.write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    # The declaration in the ledger is the one declared from `repo`; the loose sidecar has its own
    # copy. Same bytes, so the ledger lookup succeeds and only the git step is unverifiable.
    assert _sha_of(decl) == sha
    if _has_git_ancestor(loose):
        pytest.skip(
            "temp dir is inside a git repository; the no-repo branch cannot be reached here"
        )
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


# --- the declaration: matched by sha, not by latest --------------------------------------------


def test_declaration_edited_before_launch_is_not_ledgered_even_when_the_sidecar_is_committed(
    tmp_path: Path,
) -> None:
    # The reviewer's scenario: declare v1, edit the declaration file, commit the sidecar, run.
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
    # v1, v2, then the file is reverted to v1 bytes and declared again. declare appends nothing
    # for a known (record, sha), so "latest" would still be v2. Matching by sha gives v1.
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
    # The matched ledger entry itself must carry v2's sha, not merely the file's sha.
    matched = {e.entry_id: e for e in read_entries(store)}[r.ledger_entry_id]
    assert matched.declaration_sha256 == v2


def test_declaration_for_another_record_is_a_mismatch(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    _declare(repo, store, record=_OTHER)  # ledgers the other record too
    # Point the sidecar's declaration at the other record's file.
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
    # The ledger holds another record only. The file's own sha is still recorded (it is what was
    # launched), but it is not a ledgered version.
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


# --- failure modes: recorded, never raised ----------------------------------------------------


def test_no_parity_store_is_uncommitted_and_keeps_the_file_sha(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    (repo / _DECL).write_text(render_declaration_scaffold(_RECORD), encoding="utf-8")
    r = _evaluate(sidecar, None)
    assert (r.status, r.reason) == (PREREG_UNCOMMITTED, REASON_NO_PARITY_STORE)
    assert r.declaration_blob_sha256 == _sha_of(repo / _DECL)


def test_store_config_error_is_recorded_and_never_raised(tmp_path: Path, monkeypatch) -> None:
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
    # Newest-first search stops at the match, so an unreadable entry below it is never opened.
    (store / "ledger" / "entry_000000000000.parquet").write_bytes(b"old junk")
    r = _evaluate(sidecar, store)
    assert (r.status, r.declaration_blob_sha256) == (PREREG_COMMITTED, sha)


def test_anchor_past_the_budget_is_recorded_as_timeout_and_returns_promptly(
    tmp_path: Path, monkeypatch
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
    repo, _ = _project(tmp_path, sidecar_text=_SIDECAR_BODY)
    r = evaluate_prereg(
        no_sidecar=False,
        sidecar_path=repo / "s.bth.toml",
        sidecar_sha256=_sha_of(repo / "s.bth.toml"),
    )
    assert (r.status, r.reason) == (PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD)
    assert r.declaration_blob_sha256 is None


_IMPORT_PROBE = textwrap.dedent(
    """\
    import sys
    from pathlib import Path
    from bathos.runner import run_script
    rc = run_script([sys.executable, "s.py"], "plain", Path({catalog!r}), [], [], cwd=Path({proj!r}))
    print(rc, "bathos.parity.anchoring" in sys.modules, "bathos.parity.ledger" in sys.modules)
    """
)


def test_ordinary_run_never_loads_the_parity_modules(tmp_path: Path) -> None:
    # Checked in a fresh interpreter: the parity modules must not be imported for an ordinary run.
    repo, _ = _project(tmp_path, sidecar_text=_SIDECAR_BODY)
    (repo / "s.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "script")
    code = _IMPORT_PROBE.format(catalog=str(tmp_path / "catalog"), proj=str(repo))
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env={**os.environ, "BTH_PARITY_STORE": "none"},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.split()[-2:] == ["False", "False"], proc.stdout


# --- drift, from the same lookup as the run anchor --------------------------------------------


def test_declaration_matching_the_ledgered_version_is_not_drift(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    assert anchoring.declaration_drift(_RECORD, decl, start_dir=repo, parity_store=store) == (
        anchoring.DRIFT_MATCHES
    )


def test_declaration_edited_after_declare_is_drift(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    decl.write_text(decl.read_text(encoding="utf-8") + _V2_SUFFIX, encoding="utf-8")
    assert anchoring.declaration_drift(_RECORD, decl, start_dir=repo, parity_store=store) == (
        anchoring.DRIFT_DRIFTED
    )


def test_drift_check_for_a_record_without_ledger_entry(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)  # the ledger holds _RECORD only
    other_decl = repo / f"{_OTHER}.parity.bth.toml"
    other_decl.write_text(render_declaration_scaffold(_OTHER), encoding="utf-8")
    verdict = anchoring.declaration_drift(_OTHER, other_decl, start_dir=repo, parity_store=store)
    assert verdict == anchoring.DRIFT_NO_LEDGER_ENTRY


def test_drift_check_for_a_file_that_declares_another_record_is_unreadable(tmp_path: Path) -> None:
    repo, _sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    verdict = anchoring.declaration_drift(_OTHER, repo / _DECL, start_dir=repo, parity_store=store)
    assert verdict == anchoring.DRIFT_UNREADABLE


def test_drift_and_anchor_agree_on_the_same_file(tmp_path: Path) -> None:
    repo, sidecar = _project(tmp_path)
    store = tmp_path / "store"
    _declare(repo, store)
    decl = repo / _DECL
    lookup = anchoring.anchor_declaration(_RECORD, decl, start_dir=repo, parity_store=store)
    assert lookup.reason == REASON_DECLARATION_LEDGERED
    assert anchoring.declaration_drift(_RECORD, decl, start_dir=repo, parity_store=store) == (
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
    # The script itself declares v2 (a new blob, a new ledger entry) before it exits.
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
    # Not ledgered, so uncommitted; the file's own sha is kept (item 6).
    assert run.prereg_status == PREREG_UNCOMMITTED
    assert run.declaration_blob_sha256 == _sha_of(repo / _DECL)
    assert _meta(run)["prereg_anchor"]["reason"] == REASON_NO_PARITY_STORE
