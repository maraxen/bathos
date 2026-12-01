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
        "key": expected,
        "files": 2,
        "coverage": "exit_hook_only",
        "scope": "package",
        "members_without_file": 0,
    }


def test_a_member_hash_change_changes_the_key() -> None:
    before = _key([_row("aminx", H1), _row("aminx.models", H2)])
    after = _key([_row("aminx", H1), _row("aminx.models", H3)])
    assert before["key"] != after["key"]


def test_a_row_outside_the_package_does_not_change_the_key() -> None:
    base = [_row("aminx", H1), _row("aminx.models", H2)]
    added = base + [_row("otherpkg.x", H3)]
    changed = base + [_row("otherpkg.x", H1)]
    assert _key(base)["key"] == _key(added)["key"] == _key(changed)["key"]


def test_a_prefix_without_a_dot_is_not_a_member() -> None:
    base = [_row("aminx", H1)]
    with_lookalike = base + [_row("aminxtra", H2)]
    assert _key(base)["key"] == _key(with_lookalike)["key"]
    assert _key([_row("aminxtra", H2)]) == {"package": "aminx", "status": "failed:no_loaded_files"}


def test_no_members_is_failed_and_carries_no_key() -> None:
    out = _key([_row("otherpkg", H1)])
    assert out == {"package": "aminx", "status": "failed:no_loaded_files"}
    assert "key" not in out


def test_one_unhashed_member_is_failed_and_carries_no_key() -> None:
    out = _key([_row("aminx", H1), _row("aminx.models", "failed:FileNotFoundError")])
    assert out == {"package": "aminx", "status": "failed:unhashed_file"}
    assert "key" not in out


def test_one_module_with_two_hashes_is_inconsistent_and_carries_no_key() -> None:
    out = _key([_row("aminx", H1), _row("aminx.models", H2), _row("aminx.models", H3, path="/other.py")])
    assert out == {"package": "aminx", "status": "failed:inconsistent_hashes"}
    assert "key" not in out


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
    assert "key" not in out[0]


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
    assert merged["schema"] == "bathos.loaded_files/3"
    rows = {r["package"]: r for r in merged["code_keys"]}
    assert [r["package"] for r in merged["code_keys"]] == ["aminx", "nothere", "otherpkg"]
    assert rows["aminx"]["status"] == "ok"
    assert rows["otherpkg"]["status"] == "ok"
    assert rows["nothere"]["status"] == "failed:no_loaded_files"
    assert all(len(r.get("key", "")) in (0, 64) for r in merged["code_keys"])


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
    assert "key" not in row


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
    assert again["key"] == first["key"]

    (proj / PKG / "core.py").write_text("def entry(x):\n    return x + 2\n", encoding="utf-8")
    edited, _, _ = _run_child(proj, tmp_path / "t3")
    assert edited["status"] == "ok"
    assert edited["key"] != first["key"]


def test_real_child_key_ignores_a_loaded_module_outside_the_package(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _make_project(proj)
    first, _, _ = _run_child(proj, tmp_path / "t1")
    (proj / PKG / "core.py").write_text("def entry(x):\n    return x + 1\n", encoding="utf-8")
    (proj / f"{HELPER}.py").write_text("VALUE = 4\n", encoding="utf-8")
    edited, _, merged = _run_child(proj, tmp_path / "t2")
    assert HELPER in _module_names(merged)  # loaded by the child, so the edit is really in the record
    assert edited["key"] == first["key"]


def test_real_child_key_ignores_a_file_that_was_never_loaded(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _make_project(proj)
    first, _, _ = _run_child(proj, tmp_path / "t1")
    (proj / f"{UNLOADED}.py").write_text("NEVER = 1\n", encoding="utf-8")
    edited, _, merged = _run_child(proj, tmp_path / "t2")
    assert UNLOADED not in _module_names(merged)
    assert edited["key"] == first["key"]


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
    assert len(out["key"]) == 64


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
    assert merged["coverage"] == "none" and merged["schema"] == "bathos.loaded_files/3"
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


def test_zero_budget_on_a_good_record_is_unreadable_through_merge(base_env: Path) -> None:
    lib = _module_file(base_env, "aminx_zb", "X = 1\n")
    shim_dir = base_env / "zb"
    _write_process(shim_dir, 111, [["aminx", lib]], ["aminx"], SHIM_RECORD_SCHEMA)
    merged = merge_records(shim_dir, hash_budget_s=0.0)
    # Actual outcome: the zero deadline makes the record unreadable before it is parsed. No process
    # survives, so coverage is "none" and no code_keys is written at all. The failed:unreadable_records
    # status is NOT what a zero budget produces; see the report.
    assert merged["unreadable_records"] == 1
    assert merged["processes"] == []
    assert merged["coverage"] == "none"
    assert "code_keys" not in merged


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
