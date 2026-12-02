"""File-hash code key from the exit shim's loaded files (WP56; spec 261123 §3.15.3).

The key is the sha256 over the content hashes of the loaded source files of an entry callable's
package. Pure-function tests come first, then merge and store tests, then one real subprocess test
in the style of ``test_exit_shim.py``, then the compared-call pointer.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import bathos
import bathos.parity.compared_call as compared_call
import bathos.parity.exit_shim as exit_shim
from bathos.parity.exit_shim import (
    SHIM_RECORD_SCHEMA,
    SHIM_SOURCE,
    ExitShimError,
    code_key_for,
    file_hash_code_keys,
    load_loaded_files,
    merge_records,
    prepare_shim,
    store_loaded_files,
)

H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64


def _row(module: str, sha: str, path: str = "/nowhere/x.py") -> dict[str, str]:
    return {"module": module, "path": path, "sha256": sha}


def _key(rows: list[dict[str, str]], package: str = "aminx") -> dict[str, Any]:
    (out,) = [r for r in file_hash_code_keys(rows, [package]) if r["package"] == package]
    return out


# --- the pure key ---------------------------------------------------------------------------


def test_same_rows_give_the_same_key() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2)]
    assert _key(rows) == _key(list(rows))
    assert _key(rows)["status"] == "ok"


def test_input_row_order_does_not_change_the_key() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2), _row("aminx.util", H3)]
    assert _key(rows) == _key(list(reversed(rows)))


def test_key_is_the_documented_canonical_digest() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2)]
    blob = json.dumps([["aminx", H1], ["aminx.models", H2]], sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    assert _key(rows) == {
        "package": "aminx",
        "status": "ok",
        "provider": "file_hash",
        "code_digest": expected,
        "files": 2,
        "coverage": "exit_hook_only",
        "scope": "package",
        "members_without_file": 0,
        "members_without_file_truncated": False,
    }
    assert "key" not in _key(rows)


def test_a_member_hash_change_changes_the_key() -> None:
    before = _key([_row("aminx", H1), _row("aminx.models", H2)])
    after = _key([_row("aminx", H1), _row("aminx.models", H3)])
    assert before["code_digest"] != after["code_digest"]


def test_a_row_outside_the_package_does_not_change_the_key() -> None:
    base = [_row("aminx", H1), _row("aminx.models", H2)]
    added = base + [_row("otherpkg.x", H3)]
    changed = base + [_row("otherpkg.x", H1)]
    assert _key(base)["code_digest"] == _key(added)["code_digest"] == _key(changed)["code_digest"]


def test_a_prefix_without_a_dot_is_not_a_member() -> None:
    base = [_row("aminx", H1)]
    with_lookalike = base + [_row("aminxtra", H2)]
    assert _key(base)["code_digest"] == _key(with_lookalike)["code_digest"]
    assert _key([_row("aminxtra", H2)]) == {"package": "aminx", "status": "failed:no_loaded_files"}


def test_no_members_is_failed_and_carries_no_key() -> None:
    out = _key([_row("otherpkg", H1)])
    assert out == {"package": "aminx", "status": "failed:no_loaded_files"}
    assert "code_digest" not in out and "key" not in out


def test_one_unhashed_member_is_failed_and_carries_no_key() -> None:
    out = _key([_row("aminx", H1), _row("aminx.models", "failed:FileNotFoundError")])
    assert out == {"package": "aminx", "status": "failed:unhashed_file"}
    assert "code_digest" not in out and "key" not in out


def test_one_module_with_two_hashes_is_inconsistent_and_carries_no_key() -> None:
    out = _key([_row("aminx", H1), _row("aminx.models", H2), _row("aminx.models", H3, path="/other.py")])
    assert out == {"package": "aminx", "status": "failed:inconsistent_hashes"}
    assert "code_digest" not in out and "key" not in out


def test_the_same_module_and_hash_from_two_paths_is_one_file() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2, path="/a/m.py"), _row("aminx.models", H2, path="/b/m.py")]
    out = _key(rows)
    assert out["status"] == "ok"
    assert out["files"] == 2


def test_an_incomplete_module_list_fails_every_package_and_carries_no_key() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2)]
    assert _key(rows)["status"] == "ok"  # the same rows are ok when the list is complete
    out = file_hash_code_keys(rows, ["aminx"], complete=False)
    assert out == [{"package": "aminx", "status": "failed:unreadable_records"}]
    assert "code_digest" not in out[0] and "key" not in out[0]


def test_output_is_sorted_by_package_and_covers_each_requested_package() -> None:
    rows = [_row("bpkg", H1), _row("apkg", H2)]
    out = file_hash_code_keys(rows, ["bpkg", "apkg", "missing"])
    assert [r["package"] for r in out] == ["apkg", "bpkg", "missing"]
    assert out[2]["status"] == "failed:no_loaded_files"


# --- merged records and the shim source ----------------------------------------------------


@pytest.fixture
def base_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return tmp_path


def _write_process(shim_dir: Path, pid: int, modules: list[list[str]], packages: list[str] | None, schema: str) -> None:
    shim_dir.mkdir(parents=True, exist_ok=True)
    body: dict[str, Any] = {
        "schema": schema,
        "pid": pid,
        "token": f"t{pid}",
        "ppid": 1,
        "chain": "absent",
        "modules": modules,
    }
    if packages is not None:
        body["entry_packages"] = packages
    (shim_dir / f"{pid}-t{pid}.json").write_text(json.dumps(body), encoding="utf-8")


def _module_file(root: Path, name: str, text: str) -> str:
    path = root / f"{name}.py"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_shim_source_writes_the_v3_schema_and_no_hashing_imports() -> None:
    assert SHIM_RECORD_SCHEMA == "bathos.exit_shim/3"
    assert '"schema": "bathos.exit_shim/3"' in SHIM_SOURCE
    assert "bathos.exit_shim/2" not in SHIM_SOURCE
    assert "hashlib" not in SHIM_SOURCE and "getsize" not in SHIM_SOURCE and "_original" not in SHIM_SOURCE


def test_no_shim_records_means_no_code_keys_field(base_env: Path) -> None:
    shim_dir = base_env / "empty"
    shim_dir.mkdir()
    merged = merge_records(shim_dir)
    assert merged["coverage"] == "none"
    assert "code_keys" not in merged


def test_records_with_packages_give_code_keys_sorted_by_package(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_lib", "X = 1\n")
    other = _module_file(base_env, "otherpkg_lib", "Y = 2\n")
    shim_dir = base_env / "rec"
    _write_process(shim_dir, 21, [["aminx", lib], ["otherpkg", other]], ["otherpkg", "aminx", "nothere"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir)
    assert merged["schema"] == "bathos.loaded_files/4"
    rows = {r["package"]: r for r in merged["code_keys"]}
    assert [r["package"] for r in merged["code_keys"]] == ["aminx", "nothere", "otherpkg"]
    assert rows["aminx"]["status"] == "ok"
    assert rows["otherpkg"]["status"] == "ok"
    assert rows["nothere"]["status"] == "failed:no_loaded_files"
    assert all(len(r.get("code_digest", "")) in (0, 64) for r in merged["code_keys"])
    assert all("key" not in r for r in merged["code_keys"])


def test_one_unreadable_record_fails_the_package_key_through_merge(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_unread", "X = 1\n")
    all_good = base_env / "all_good"
    _write_process(all_good, 71, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    ok = merge_records(all_good)
    assert ok["unreadable_records"] == 0
    assert [r["status"] for r in ok["code_keys"]] == ["ok"]

    partial = base_env / "partial"
    _write_process(partial, 72, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    (partial / "99-bad.json").write_text("{not json", encoding="utf-8")
    merged = merge_records(partial)
    assert merged["unreadable_records"] == 1
    (row,) = merged["code_keys"]
    assert row == {"package": "aminx", "status": "failed:unreadable_records"}
    assert "code_digest" not in row and "key" not in row


def test_a_v2_per_process_record_merges_without_packages(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_v2", "X = 1\n")
    shim_dir = base_env / "v2"
    _write_process(shim_dir, 31, [["aminx", lib]], None, "bathos.exit_shim/2")
    merged = merge_records(shim_dir)
    assert merged["processes"][0]["pid"] == 31
    assert merged["unreadable_records"] == 0
    assert merged["code_keys"] == []


def test_a_package_key_reads_the_same_across_two_runs_at_one_code_state(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_same", "X = 1\n")
    first, second = base_env / "one", base_env / "two"
    for shim_dir in (first, second):
        _write_process(shim_dir, 41, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    assert merge_records(first)["code_keys"] == merge_records(second)["code_keys"]


# --- the stored record and the reader ------------------------------------------------------


def _store_env(base: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], Path]:
    store = base / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    return dict(os.environ), store


def test_code_key_for_returns_the_stored_row(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, store = _store_env(base_env, monkeypatch)
    lib = _module_file(base_env, "aminx_stored", "X = 1\n")
    shim_dir = base_env / "stored"
    _write_process(shim_dir, 51, [["aminx", lib]], ["aminx", "nothere"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir)
    assert store_loaded_files(run_id="run-wp56", merged=merged, cwd=base_env, environ=env) == "stored"
    row = code_key_for(store, "run-wp56", "aminx")
    assert row == next(r for r in merged["code_keys"] if r["package"] == "aminx")
    assert code_key_for(store, "run-wp56", "nothere")["status"] == "failed:no_loaded_files"
    assert code_key_for(store, "run-wp56", "absentpkg") == {"status": "absent", "reason": "package_not_listed"}


def test_code_key_for_without_a_record_is_absent_not_an_error(base_env: Path) -> None:
    assert code_key_for(base_env / "store", "run-none", "aminx") == {
        "status": "absent",
        "reason": "no_loaded_files_record",
    }


def test_code_key_for_reports_a_non_stored_status_as_the_reason(base_env: Path) -> None:
    store = base_env / "store"
    (store / "loaded").mkdir(parents=True)
    (store / "loaded" / "run-big.json").write_text(
        json.dumps({"schema": "bathos.loaded_files/3", "run_id": "run-big", "status": "failed:record_too_large", "record_sha256": None}),
        encoding="utf-8",
    )
    assert code_key_for(store, "run-big", "aminx") == {"status": "absent", "reason": "failed:record_too_large"}


def test_a_stored_v2_record_loads_and_reads_as_absent(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, store = _store_env(base_env, monkeypatch)
    lib = _module_file(base_env, "aminx_v2s", "X = 1\n")
    shim_dir = base_env / "v2s"
    _write_process(shim_dir, 61, [["aminx", lib]], None, "bathos.exit_shim/2")
    merged = dict(merge_records(shim_dir))
    merged["schema"] = "bathos.loaded_files/2"
    merged.pop("code_keys", None)
    assert store_loaded_files(run_id="run-v2", merged=merged, cwd=base_env, environ=env) == "stored"
    assert "code_keys" not in load_loaded_files(store, "run-v2")
    assert code_key_for(store, "run-v2", "aminx") == {"status": "absent", "reason": "record_predates_code_keys"}


def test_code_key_for_reads_legacy_v3_record_with_key_field(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, store = _store_env(base_env, monkeypatch)
    legacy_row = {
        "package": "aminx",
        "status": "ok",
        "provider": "file_hash",
        "key": H1,
        "files": 1,
        "coverage": "exit_hook_only",
        "scope": "package",
    }
    merged = {
        "schema": "bathos.loaded_files/3",
        "coverage": "exit_hook_only",
        "seed_reads": "not_counted",
        "processes": [{"pid": 1, "token": "t", "chain": "absent", "module_count": 1}],
        "unreadable_records": 0,
        "modules": [{"module": "aminx", "path": "~/x.py", "sha256": H1}],
        "code_keys": [legacy_row],
    }
    assert store_loaded_files(run_id="run-v3", merged=merged, cwd=base_env, environ=env) == "stored"
    assert code_key_for(store, "run-v3", "aminx") == legacy_row


def test_a_record_that_fails_verification_still_raises(base_env: Path) -> None:
    store = base_env / "store"
    (store / "loaded").mkdir(parents=True)
    (store / "loaded" / "run-bad.json").write_text(
        json.dumps({"schema": "bathos.loaded_files/3", "run_id": "run-bad", "status": "stored", "record_sha256": "0" * 64}),
        encoding="utf-8",
    )
    with pytest.raises(ExitShimError):
        code_key_for(store, "run-bad", "aminx")


# --- a real child process ------------------------------------------------------------------


PKG = "wp56pkg"
HELPER = "wp56helper"
UNLOADED = "wp56unloaded"


def _make_project(proj: Path) -> None:
    (proj / PKG).mkdir(parents=True)
    (proj / PKG / "__init__.py").write_text("", encoding="utf-8")
    (proj / PKG / "core.py").write_text("def entry(x):\n    return x + 1\n", encoding="utf-8")
    (proj / f"{HELPER}.py").write_text("VALUE = 3\n", encoding="utf-8")
    (proj / f"{UNLOADED}.py").write_text("NEVER = 0\n", encoding="utf-8")
    (proj / "child.py").write_text(
        "import json\n"
        "from bathos.parity.compared_call import compared_call\n"
        f"import {HELPER}\n"
        f"from {PKG}.core import entry\n"
        "with compared_call(side='ours') as s:\n"
        "    s.call(entry, 1)\n"
        "    print(json.dumps(s.records[0]['code_key'], sort_keys=True))\n",
        encoding="utf-8",
    )


def _run_child(proj: Path, tmp: Path, flags: tuple[str, ...] = ()) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Run the child under the shim, merge its records, and return (the package's row, child stdout, merged)."""
    src = Path(bathos.__file__).resolve().parents[1]
    env = dict(os.environ)
    for key in ("PYTHONPATH", "BTH_SHIM_DIR", "BTH_SEED", "BTH_PARITY_STORE"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(src)
    tmp.mkdir(parents=True, exist_ok=True)
    shim_dir, status = prepare_shim(tmp, "run-wp56-e2e", env)
    assert status == "prepared", status
    assert shim_dir is not None
    proc = subprocess.run(
        [sys.executable, *flags, str(proj / "child.py")],
        env=env,
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    records = list(shim_dir.glob("*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["schema"] == SHIM_RECORD_SCHEMA
    merged = merge_records(shim_dir)
    (row,) = [r for r in merged["code_keys"] if r["package"] == PKG]
    return row, proc.stdout, merged


def _module_names(merged: dict[str, Any]) -> set[str]:
    return {m["module"] for m in merged["modules"]}


def test_real_child_gives_an_ok_key_that_tracks_package_files_only(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _make_project(proj)
    first, stdout, _ = _run_child(proj, tmp_path / "t1")
    assert first["status"] == "ok"
    assert first["files"] == 2
    assert first["coverage"] == "exit_hook_only"
    assert first["scope"] == "package"
    assert json.loads(stdout.strip().splitlines()[-1]) == {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": PKG,
    }

    again, _, _ = _run_child(proj, tmp_path / "t2")
    assert again["code_digest"] == first["code_digest"]

    (proj / PKG / "core.py").write_text("def entry(x):\n    return x + 2\n", encoding="utf-8")
    edited, _, _ = _run_child(proj, tmp_path / "t3")
    assert edited["status"] == "ok"
    assert edited["code_digest"] != first["code_digest"]


def test_real_child_key_ignores_a_loaded_module_outside_the_package(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _make_project(proj)
    first, _, _ = _run_child(proj, tmp_path / "t1")
    (proj / PKG / "core.py").write_text("def entry(x):\n    return x + 1\n", encoding="utf-8")
    (proj / f"{HELPER}.py").write_text("VALUE = 4\n", encoding="utf-8")
    edited, _, merged = _run_child(proj, tmp_path / "t2")
    assert HELPER in _module_names(merged)  # loaded by the child, so the edit is really in the record
    assert edited["code_digest"] == first["code_digest"]


def test_real_child_key_ignores_a_file_that_was_never_loaded(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _make_project(proj)
    first, _, _ = _run_child(proj, tmp_path / "t1")
    (proj / f"{UNLOADED}.py").write_text("NEVER = 1\n", encoding="utf-8")
    edited, _, merged = _run_child(proj, tmp_path / "t2")
    assert UNLOADED not in _module_names(merged)
    assert edited["code_digest"] == first["code_digest"]


# --- the compared-call pointer -------------------------------------------------------------


@pytest.fixture
def fake_package(monkeypatch: pytest.MonkeyPatch) -> str:
    name = "wp56fake"
    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setattr(compared_call, "ENTRY_PACKAGES", set())
    return name


def _entry_in(module: str):  # type: ignore[no-untyped-def]
    def entry(x):  # type: ignore[no-untyped-def]
        return x

    entry.__module__ = module
    return entry


def test_shim_inactive_keeps_the_absent_marker(monkeypatch: pytest.MonkeyPatch, fake_package: str) -> None:
    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
    with compared_call.compared_call(side="ours") as s:
        assert s.call(_entry_in(fake_package + ".sub"), 5) == 5
    assert s.records[0]["code_key"] == {"status": "absent", "reason": "no_provider"}
    assert fake_package in compared_call.ENTRY_PACKAGES


def test_shim_active_writes_the_deferred_pointer_with_the_package(
    monkeypatch: pytest.MonkeyPatch, fake_package: str, tmp_path: Path
) -> None:
    monkeypatch.setenv("BTH_SHIM_DIR", str(tmp_path))
    with compared_call.compared_call(side="ours") as s:
        s.call(_entry_in(fake_package + ".sub"), 5)
    assert s.records[0]["code_key"] == {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": fake_package,
    }


@pytest.mark.usefixtures("fake_package")
def test_shim_active_with_an_unloaded_entry_module_says_no_entry_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BTH_SHIM_DIR", str(tmp_path))
    with compared_call.compared_call(side="ours") as s:
        s.call(_entry_in("wp56_not_loaded_here.sub"), 5)
    assert s.records[0]["code_key"] == {"status": "absent", "reason": "no_entry_package"}
    assert "wp56_not_loaded_here" not in compared_call.ENTRY_PACKAGES


@pytest.mark.usefixtures("fake_package")
def test_main_stays_main() -> None:
    assert compared_call._register_entry_package(_entry_in("__main__")) == "__main__"
    assert "__main__" in compared_call.ENTRY_PACKAGES


@pytest.mark.usefixtures("fake_package")
def test_registering_never_raises_or_fails_the_call() -> None:
    class Hostile:
        def __call__(self, x):  # type: ignore[no-untyped-def]
            return x * 2

        @property
        def __module__(self) -> str:  # type: ignore[override]
            raise RuntimeError("planted")

    with compared_call.compared_call(side="ours") as s:
        assert s.call(Hostile(), 4) == 8
    assert set() == compared_call.ENTRY_PACKAGES


# --- review round 1: wrapped entries, scope, coverage, no-file members, ordering -----------


def test_ok_rows_carry_scope_coverage_and_members_without_file() -> None:
    rows = [_row("aminx", H1), _row("aminx.models", H2), _row("aminxtra", H3), _row("__main__", H1)]
    no_file = ["aminx.ns", "aminxtra.ns", "unrelated"]
    out = {r["package"]: r for r in file_hash_code_keys(rows, ["aminx", "aminxtra", "__main__"], no_file=no_file)}
    assert out["aminx"]["status"] == "ok"  # a no-file member does not fail the key
    assert out["aminx"]["scope"] == "package"
    assert out["aminx"]["coverage"] == "exit_hook_only"
    assert out["aminx"]["members_without_file"] == 1  # aminx.ns counts; aminxtra.ns does not
    assert out["aminxtra"]["members_without_file"] == 1  # only aminxtra.ns
    assert out["__main__"]["scope"] == "main_script_only"
    assert out["__main__"]["coverage"] == "exit_hook_only"
    assert out["__main__"]["members_without_file"] == 0


def test_a_lone_surrogate_module_name_gives_a_row_without_raising() -> None:
    out = _key([_row("aminx", H1), _row("aminx.\udc80", H2)])
    assert out["status"] == "ok"
    assert len(out["code_digest"]) == 64


def test_members_without_file_is_read_through_merge(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_nf", "X = 1\n")
    shim_dir = base_env / "nf"
    shim_dir.mkdir()
    body = {
        "schema": SHIM_RECORD_SCHEMA,
        "pid": 81,
        "token": "t81",
        "ppid": 1,
        "chain": "absent",
        "modules": [["aminx", lib]],
        "no_file": ["aminx.ns", "aminxtra.ns"],
        "entry_packages": ["aminx"],
    }
    (shim_dir / "81-t81.json").write_text(json.dumps(body), encoding="utf-8")
    (row,) = merge_records(shim_dir)["code_keys"]
    assert row["status"] == "ok"
    assert row["members_without_file"] == 1


def test_partial_of_a_package_function_is_attributed_to_the_package(
    monkeypatch: pytest.MonkeyPatch, fake_package: str, tmp_path: Path
) -> None:
    monkeypatch.setenv("BTH_SHIM_DIR", str(tmp_path))
    wrapped = functools.partial(_entry_in(fake_package + ".sub"), 5)
    with compared_call.compared_call(side="ours") as s:
        s.call(wrapped)
    assert fake_package in compared_call.ENTRY_PACKAGES
    assert "functools" not in compared_call.ENTRY_PACKAGES
    assert s.records[0]["code_key"] == {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": fake_package,
    }


@pytest.mark.usefixtures("fake_package")
def test_partial_of_a_builtin_is_no_entry_package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BTH_SHIM_DIR", str(tmp_path))
    with compared_call.compared_call(side="ours") as s:
        assert s.call(functools.partial(len), [1, 2]) == 2
    assert s.records[0]["code_key"] == {"status": "absent", "reason": "no_entry_package"}
    assert "functools" not in compared_call.ENTRY_PACKAGES
    assert "builtins" not in compared_call.ENTRY_PACKAGES


def test_a_wraps_decorated_function_resolves_to_the_wrapped_package(
    monkeypatch: pytest.MonkeyPatch, fake_package: str, tmp_path: Path
) -> None:
    monkeypatch.setenv("BTH_SHIM_DIR", str(tmp_path))
    target = _entry_in(fake_package + ".sub")

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        return target(*args, **kwargs)

    functools.update_wrapper(wrapper, target)
    wrapper.__module__ = __name__  # the wrapper itself lives in this test module, not the package
    assert compared_call._entry_package(wrapper) == fake_package
    with compared_call.compared_call(side="ours") as s:
        s.call(wrapper, 7)
    assert s.records[0]["code_key"]["package"] == fake_package


def test_code_key_for_reports_no_loaded_files_list_for_a_v3_record_with_coverage_none(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, store = _store_env(base_env, monkeypatch)
    empty = base_env / "none_cov"
    empty.mkdir()
    merged = merge_records(empty)
    assert merged["coverage"] == "none" and merged["schema"] == "bathos.loaded_files/4"
    assert store_loaded_files(run_id="run-none-cov", merged=merged, cwd=base_env, environ=env) == "stored"
    assert code_key_for(store, "run-none-cov", "aminx") == {"status": "absent", "reason": "no_loaded_files_list"}


def test_code_key_for_reports_malformed_code_keys_for_a_non_list(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, store = _store_env(base_env, monkeypatch)
    lib = _module_file(base_env, "aminx_mal", "X = 1\n")
    shim_dir = base_env / "mal"
    _write_process(shim_dir, 101, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    merged = dict(merge_records(shim_dir))
    merged["code_keys"] = "not-a-list"
    assert store_loaded_files(run_id="run-mal", merged=merged, cwd=base_env, environ=env) == "stored"
    assert code_key_for(store, "run-mal", "aminx") == {"status": "absent", "reason": "malformed_code_keys"}


def test_zero_budget_on_a_good_record_reads_record_and_marks_unhashed_through_merge(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_zb", "X = 1\n")
    shim_dir = base_env / "zb"
    _write_process(shim_dir, 111, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir, hash_budget_s=0.0)
    assert merged["unreadable_records"] == 0
    assert len(merged["processes"]) == 1
    assert merged["coverage"] == "exit_hook_only"
    assert merged["modules"] == [{"module": "aminx", "path": lib, "sha256": "failed:deadline"}]
    assert merged["code_keys"] == [{"package": "aminx", "status": "failed:unhashed_file"}]


def test_a_listed_missing_file_reaches_unhashed_through_merge(base_env: Path) -> None:
    shim_dir = base_env / "unh"
    _write_process(shim_dir, 121, [["aminx", str(base_env / "gone.py")]], ["aminx"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir)
    assert merged["unreadable_records"] == 0
    assert merged["code_keys"] == [{"package": "aminx", "status": "failed:unhashed_file"}]


def test_entry_package_files_are_hashed_before_the_rest(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The other file sorts first by path, so only the entry-package priority puts aminx's file first.
    other = _module_file(base_env, "a_other", "Z = 1\n")
    member = _module_file(base_env, "b_aminx", "A = 1\n")
    shim_dir = base_env / "order"
    _write_process(shim_dir, 131, [["zzother", other], ["aminx", member]], ["aminx"], SHIM_RECORD_SCHEMA)
    calls: list[str] = []
    real = exit_shim._hash_path

    def recording(raw: str, deadline: float) -> str:
        calls.append(raw)
        return real(raw, deadline)

    monkeypatch.setattr(exit_shim, "_hash_path", recording)
    merged = merge_records(shim_dir)
    assert calls == [member, other]
    assert [m["module"] for m in merged["modules"]] == ["aminx", "zzother"]


# --- review round 2: stdlib by location, resolver, truncation, malformed rows, identity -----


def test_a_user_module_named_like_a_stdlib_one_gets_its_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = types.ModuleType("profile")  # the stdlib module's name, loaded from a user directory
    user.__file__ = str(tmp_path / "profile.py")
    monkeypatch.setitem(sys.modules, "profile", user)
    assert compared_call._entry_package(_entry_in("profile.sub")) == "profile"


def test_builtin_and_stdlib_callables_get_no_package() -> None:
    import json
    import math

    assert compared_call._entry_package(math.sqrt) is None
    assert compared_call._entry_package(json.dumps) is None


def test_wraps_of_a_partial_resolves_to_the_real_function(fake_package: str) -> None:
    target = _entry_in(fake_package + ".sub")
    part = functools.partial(target, 3)

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        return part(*args, **kwargs)

    functools.update_wrapper(wrapper, part)
    wrapper.__module__ = __name__  # the wrapper lives in this test module
    assert compared_call.resolve_callable(wrapper) is target
    assert compared_call._entry_package(wrapper) == fake_package


def test_a_bound_method_resolves_to_its_function(fake_package: str) -> None:
    class Holder:
        def method(self) -> int:
            return 1

    Holder.method.__module__ = fake_package + ".sub"
    bound = Holder().method
    assert compared_call.resolve_callable(bound) is Holder.method
    assert compared_call._entry_package(bound) == fake_package


def test_a_raising_wrapped_attribute_returns_without_raising() -> None:
    class Raising:
        @property
        def __wrapped__(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("planted")

        def __call__(self) -> int:
            return 1

    obj = Raising()
    assert compared_call.resolve_callable(obj) is obj


def test_a_self_referential_wrapped_attribute_returns_without_raising() -> None:
    class Cycle:
        def __call__(self) -> int:
            return 1

    cycle = Cycle()
    cycle.__wrapped__ = cycle
    assert compared_call.resolve_callable(cycle) is cycle


def _two(x: int) -> int:
    return x * 10


def _other(x: int) -> int:
    return x + 1


def test_identity_of_a_partial_is_the_underlying_function(monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
    p1 = functools.partial(_two, 1)
    p2 = functools.partial(_two, 2)
    q = functools.partial(_other, 1)
    with compared_call.compared_call(side="ours") as s:
        r1, r2, r3 = s.call(p1), s.call(p2), s.call(q)
    assert (r1, r2, r3) == (10, 20, 2)  # the partial's result is what the call returns
    recs = s.records
    assert recs[0]["entry"]["qualname"] == f"{_two.__module__}.{_two.__qualname__}"
    assert "functools" not in recs[0]["entry"]["qualname"]
    assert re.fullmatch(r"[0-9a-f]{64}", recs[0]["entry"]["file_sha256"])
    assert [r["call_count"] for r in recs] == [1, 2, 1]  # counts are per underlying function


# --- review round 2: no-file names, truncation, malformed rows -----------------------------


def test_a_name_with_a_file_in_another_process_is_not_a_member_without_file(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_ns_here", "X = 1\n")
    ns_file = _module_file(base_env, "aminx_ns_file", "N = 1\n")
    shim_dir = base_env / "ns_split"
    _write_process(shim_dir, 151, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    body = json.loads((shim_dir / "151-t151.json").read_text(encoding="utf-8"))
    body["no_file"] = ["aminx.ns"]
    (shim_dir / "151-t151.json").write_text(json.dumps(body), encoding="utf-8")
    _write_process(shim_dir, 152, [["aminx.ns", ns_file]], None, SHIM_RECORD_SCHEMA)
    (row,) = merge_records(shim_dir)["code_keys"]
    assert row["status"] == "ok"
    assert row["members_without_file"] == 0


@pytest.mark.parametrize("truncated", [True, False])
def test_truncation_flag_is_on_every_ok_row(base_env: Path, truncated: bool) -> None:
    lib = _module_file(base_env, f"aminx_trunc_{truncated}", "X = 1\n")
    shim_dir = base_env / f"trunc_{truncated}"
    _write_process(shim_dir, 161, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    body = json.loads((shim_dir / "161-t161.json").read_text(encoding="utf-8"))
    body["no_file_truncated"] = truncated
    (shim_dir / "161-t161.json").write_text(json.dumps(body), encoding="utf-8")
    (row,) = merge_records(shim_dir)["code_keys"]
    assert row["status"] == "ok"
    assert row["members_without_file_truncated"] is truncated


def test_a_malformed_module_row_makes_its_record_unreadable_and_adds_no_rows(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_good_row", "X = 1\n")
    shim_dir = base_env / "bad_row"
    _write_process(shim_dir, 171, [["aminx", lib], ["aminx.x"]], ["aminx"], SHIM_RECORD_SCHEMA)  # one-element row
    _write_process(shim_dir, 172, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir)
    assert merged["unreadable_records"] == 1
    assert [p["pid"] for p in merged["processes"]] == [172]
    assert [m["module"] for m in merged["modules"]] == ["aminx"]
    assert merged["code_keys"] == [{"package": "aminx", "status": "failed:unreadable_records"}]


def test_a_blocked_import_is_not_listed_and_the_name_cap_sets_the_flag(tmp_path: Path) -> None:
    proj = tmp_path / "blk"
    proj.mkdir()
    (proj / "child.py").write_text(
        "import sys, types\n"
        "sys.modules['wp56blocked'] = None\n"
        "for i in range(5001):\n"
        "    m = types.ModuleType(f'wp56nofile{i}')\n"
        "    m.__file__ = None\n"
        "    sys.modules[m.__name__] = m\n",
        encoding="utf-8",
    )
    src = Path(bathos.__file__).resolve().parents[1]
    env = dict(os.environ)
    for key in ("PYTHONPATH", "BTH_SHIM_DIR", "BTH_SEED", "BTH_PARITY_STORE"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(src)
    shim_dir, status = prepare_shim(tmp_path, "run-blk", env)
    assert status == "prepared" and shim_dir is not None
    proc = subprocess.run([sys.executable, str(proj / "child.py")], env=env, cwd=proj, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    body = json.loads(next(shim_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert "wp56blocked" not in body["no_file"]
    assert "wp56blocked" not in {row[0] for row in body["modules"]}
    assert len(body["no_file"]) == 5000
    assert body["no_file_truncated"] is True


# --- review round 2: the zero-budget and unhashed paths, named exactly --------------------


def test_unreadable_status_is_reached_only_with_another_readable_record(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_unr", "X = 1\n")
    shim_dir = base_env / "unr"
    _write_process(shim_dir, 181, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    (shim_dir / "99-bad.json").write_text("{not json", encoding="utf-8")
    merged = merge_records(shim_dir)
    assert merged["unreadable_records"] == 1
    assert merged["code_keys"] == [{"package": "aminx", "status": "failed:unreadable_records"}]
