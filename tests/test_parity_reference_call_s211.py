"""What else the reference's recorded call shows: code of the port, another commit, compiled code (G24)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.own_path import NOT_SHOWN, REFERENCE, SHOWN, OwnPath, judge_own_path
from bathos.parity.sealed_dump import declared_dump
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from tests.test_parity_own_path_s211 import PORT_URL, REF_URL, _git, _repo
from tests.test_parity_own_path_sealed_code_s211 import _python, _values

A = """
import numpy as np
def load(x):
    return x * 1.0
def score(x):
    return np.add(x, 1.0)
"""
KERNEL = """
import numpy as np
from . import vendored, a_copy, both_copy
import refpkg.a
def own(x):
    return np.subtract(x, -1.0)
def shares(x):
    return vendored.core(x)
def delegates(x):
    return refpkg.a.score(x)
def copies(x):
    return a_copy.score(x)
def copies_shared(x):
    return both_copy.shared(x)
def copies_unshared(x):
    return both_copy.port_side(x)
"""
BOTH = """
import numpy as np
import refpkg.a
def shared(x):
    return np.multiply(x, 3.0)
def ref_side(x):
    return shared(refpkg.a.load(x))
def ref_alone(x):
    return refpkg.a.score(x)
def port_side(x):
    return np.add(x, x)
def port_shares(x):
    return shared(x)
"""
RECORD = """
import json, sys
import numpy as np
import refpkg.a as a, portpkg.kernel as k, portpkg.vendored as v, portpkg.both as both
from bathos.parity.compared_call import compared_call
from bathos.parity.sealed_dump_writer import write_sealed_dump
X = np.array([0.25, 1.5])
def with_core(x):
    return v.core(a.score(x))
def script_only(x):
    return a.score(x)
def record(side, fn):
    with compared_call(side=side, frameworks=["none"]) as cc:
        out = cc.call(fn, X)
    return cc.records[0], out
store, commit = sys.argv[1:3]
refs, dumps, outs = {}, {}, {}
for fn in (with_core, script_only, a.score, both.ref_side, both.ref_alone):
    call, out = record("reference", fn)
    refs[fn.__name__], outs[fn.__name__] = call, out.tolist()
    dumps[fn.__name__] = write_sealed_dump(store=store, upstream_repo=sys.argv[3], upstream_commit=commit,
        producer_script=__file__, producer_run_id="run-made-up-1", arrays={"y": out}, compared_calls=[call]).dump_sha256
ours = {fn.__name__: record("ours", fn)[0] for fn in (k.own, k.shares, k.delegates, k.copies, k.copies_shared, k.copies_unshared, both.port_side, both.port_shares)}
json.dump({"refs": refs, "ours": ours, "dumps": dumps, "outs": outs}, sys.stdout)
"""


def _world(top: Path, *, edit: str = "", newer: str = "") -> dict[str, Any]:
    """Both repositories and their records; the reference may run with an edit or be older than declared."""
    ref = _repo(top / "ref", {"refpkg/__init__.py": "", "refpkg/a.py": A}, REF_URL)
    ran = ref
    a_file = top / "ref/refpkg/a.py"
    if newer:
        a_file.write_text(newer, encoding="utf-8")
        _git(top / "ref", "commit", "-qam", "newer")
        ref = _git(top / "ref", "rev-parse", "HEAD").strip()
        _git(top / "ref", "checkout", "-q", ran)
    if edit:
        a_file.write_text(A + edit, encoding="utf-8")
    port = _repo(
        top / "port",
        {
            "portpkg/__init__.py": "",
            "portpkg/a_copy.py": newer or A,
            "portpkg/vendored.py": "import numpy as np\ndef core(x):\n    return np.multiply(x, 3.0)\n",
            "portpkg/kernel.py": KERNEL,
            "portpkg/both.py": BOTH,
            "portpkg/both_copy.py": BOTH,
            "record.py": RECORD,
        },
        PORT_URL,
    )
    path = [Path(__file__).parents[1] / "src", top / "ref", top / "port"]
    out = _python(top / "port/record.py", path, str(top / "store"), ref, REF_URL)
    return {"top": top, "ref": ref, "ran": ran, "run_commit": port, **json.loads(out)}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return _world(tmp_path_factory.mktemp("w"))


def _judge(
    world: dict[str, Any],
    call: str,
    port: str,
    processes: int = 1,
    paths: list[str] | None = None,
    record: dict[str, Any] | None = None,
) -> OwnPath:
    store = ParityStore(world["top"] / "store")
    sha = world["dumps"].get(call)
    if processes == 2 or record:  # written here, where nothing of the reference is loaded
        sha = write_sealed_dump(
            store=store,
            upstream_repo=REF_URL,
            upstream_commit=world["ref"],
            producer_script=world["top"] / "port/record.py",
            producer_run_id="run-made-up-1",
            arrays={"y": np.array(world["outs"][call])},
            compared_calls=[record or world["refs"][call]],
        ).dump_sha256
    reference = {
        "kind": "sealed_dump",
        "identity": {"dump_sha256": sha, "upstream_commit": world["ref"]},
    }
    implementation = {"repo": PORT_URL, **({"paths": paths} if paths else {})}
    return judge_own_path(
        {"compared_calls": [world["ours"][port]]},
        declaration={"implementation": implementation},
        reference=reference,
        dump=declared_dump(store, reference),
        run_commit=world["run_commit"],
        stored=_values(store, reference),
    )


# --- code of the port's repository in the reference's call ----------------------------------------------

SIDE = "which ran on the reference's side too"
both_ways = pytest.mark.parametrize("processes", [1, 2])


@both_ways
@pytest.mark.parametrize("paths", [None, ["portpkg"]])
def test_code_of_the_port_that_ran_on_both_sides_is_named(
    world: dict[str, Any], processes: int, paths: list[str] | None
) -> None:
    own = _judge(world, "with_core", "shares", processes, paths)
    assert own.status == NOT_SHOWN
    assert f"it ran portpkg.vendored.core in portpkg/vendored.py, {SIDE}" in own.detail


@both_ways
def test_a_shared_function_in_the_file_that_the_call_enters_is_named(
    world: dict[str, Any], processes: int
) -> None:
    own = _judge(world, "ref_side", "port_shares", processes)
    assert f"it ran portpkg.both.shared in portpkg/both.py, {SIDE}" in own.detail


def test_a_copy_of_the_file_that_the_call_enters_is_looked_for(world: dict[str, Any]) -> None:
    own = _judge(world, "ref_side", "copies_shared", 2)
    assert own.status == NOT_SHOWN
    assert "portpkg.both_copy.shared in portpkg/both_copy.py, which ran on the reference's side too" in own.detail
    assert _judge(world, "ref_side", "copies_unshared", 2) == OwnPath(SHOWN)


def test_a_shared_helper_under_a_sealed_dump_needs_a_new_dump(world: dict[str, Any]) -> None:
    own = _judge(world, "with_core", "shares", 2)
    assert "The sealed dump holds the reference's recorded call" in own.detail
    assert "Declare the new dump in a new record" in own.detail


def test_one_repository_and_a_dump_of_another_process_says_what_is_missing(
    world: dict[str, Any],
) -> None:
    store = ParityStore(world["top"] / "store")
    sha = write_sealed_dump(
        store=store,
        upstream_repo=PORT_URL,
        upstream_commit=world["run_commit"],
        producer_script=world["top"] / "port/record.py",
        producer_run_id="run-made-up-1",
        arrays={"y": np.array(world["outs"]["ref_side"])},
        compared_calls=[world["refs"]["ref_side"]],
    ).dump_sha256
    reference = {
        "kind": "sealed_dump",
        "identity": {"dump_sha256": sha, "upstream_commit": world["run_commit"]},
    }
    own = judge_own_path(
        {"compared_calls": [world["ours"]["own"]]},
        declaration={"implementation": {"repo": PORT_URL, "paths": ["portpkg/kernel.py"]}},
        reference=reference,
        dump=declared_dump(store, reference),
        run_commit=world["run_commit"],
        stored=_values(store, reference),
    )
    assert "was loaded when the dump was written" in own.detail
    assert "lies outside [implementation] paths" not in own.detail


@both_ways
@pytest.mark.parametrize(
    ("call", "port"),
    [
        ("with_core", "own"),
        ("script_only", "own"),
        ("score", "own"),
        ("ref_alone", "own"),
        ("ref_alone", "port_side"),
        ("ref_side", "port_side"),
        ("script_only", "shares"),
    ],
)
def test_a_wrapper_or_an_unused_helper_is_no_shared_code(
    world: dict[str, Any], call: str, port: str, processes: int
) -> None:
    assert _judge(world, call, port, processes) == OwnPath(SHOWN)


@both_ways
@pytest.mark.parametrize("call", ["with_core", "script_only", "score", "ref_alone"])
@pytest.mark.parametrize("port", ["delegates", "copies"])
def test_the_reference_in_the_port_still_fails(
    world: dict[str, Any], call: str, port: str, processes: int
) -> None:
    assert _judge(world, call, port, processes).status == REFERENCE


# --- the commit that the recorded call ran ------------------------------------------------------------


@both_ways
def test_another_commit_than_the_declared_one_is_named(tmp_path: Path, processes: int) -> None:
    world = _world(tmp_path, newer=A.replace("import", "# release 2\nimport"))
    for port in ("own", "copies"):
        own = _judge(world, "score", port, processes)
        assert own.status == SHOWN
        assert f"ran it at commit {world['ran']}" in own.detail
        assert f"the declared commit is {world['ref']}" in own.detail
        assert "clean checkout of the declared commit" in own.detail


@both_ways
def test_uncommitted_changes_of_the_reference_are_named(tmp_path: Path, processes: int) -> None:
    world = _world(tmp_path, edit="# edited\n")
    own = _judge(world, "score", "own", processes)
    assert f"at commit {world['ref']} with uncommitted changes in refpkg/a.py" in own.detail
    assert "copies" in own.detail


def test_a_changed_script_of_the_port_is_not_the_reference(world: dict[str, Any]) -> None:
    call = copy.deepcopy(world["refs"]["script_only"])
    [script] = [s for s in call["code_run"]["sources"] if s.get("commit") == world["run_commit"]]
    script["changed"] = ["record.py"]
    assert _judge(world, "script_only", "own", record=call) == OwnPath(SHOWN)


# --- compiled code ------------------------------------------------------------------------------------

SOURCE, OURS, THEIRS = "a" * 64, "b" * 64, "c" * 64
CANNOT = "two builds of one source differ"


def _call(side: str, origin: dict[str, Any], path: str, sha: str, others: Any) -> dict[str, Any]:
    source = {
        **origin,
        "functions": [{"name": "pkg._fast.fast", "path": path}],
        "files": {sha: path},
        **({} if others is None else {"compiled": {sha: others}}),
    }
    return {
        "side": side,
        "entry": {
            "qualname": "pkg._fast.fast",
            "file_sha256": sha,
            "origin": {**origin, "path": path},
        },
        "code_run": {
            "schema": "bathos.code_run/1",
            "status": "measured",
            "sources": [source],
        },
    }


WHEEL = {"kind": "package", "name": "refpkg", "version": "1.0"}
CHECKOUT = {"kind": "repository", "commit": "d" * 40}
PYX, SO = "pkg/_fast.pyx", "pkg/_fast.cpython-313-x86_64-linux-gnu.so"


def _compiled(port: tuple[Any, ...], reference: tuple[Any, ...], extra: Any = ()) -> OwnPath:
    ours = _call("ours", CHECKOUT, *port)
    theirs = _call("reference", WHEEL, *reference)
    theirs["code_run"]["sources"] += list(extra)
    return judge_own_path(
        {"compared_calls": [ours, theirs]},
        declaration={"implementation": {"repo": PORT_URL}},
        reference={"kind": "upstream_live", "identity": {"package": "refpkg", "version": "1.0"}},
        run_commit="d" * 40,
    )


@pytest.mark.parametrize(
    "reference",
    [(PYX, SOURCE, [THEIRS]), (SO, THEIRS, [SOURCE]), (SO, OURS, []), (SO, OURS, None)],
)
def test_compiled_code_is_compared_by_source_or_by_built_file(reference: tuple[Any, ...]) -> None:
    assert _compiled((PYX, SOURCE, [OURS]), reference).status == REFERENCE


@pytest.mark.parametrize("reference", [(SO, THEIRS, []), (SO, THEIRS, None)])
def test_a_reference_known_only_as_a_built_file_gets_a_line(reference: tuple[Any, ...]) -> None:
    own = _compiled((PYX, SOURCE, [OURS]), reference)
    assert own.status == SHOWN and CANNOT in own.detail
    assert "pkg._fast.fast" in own.detail and "build it in place" in own.detail
    assert "Cython" in own.detail and "another language" in own.detail


def test_compiled_code_that_can_be_compared_or_is_of_neither_side_gets_no_line() -> None:
    other = (PYX, "e" * 64, ["f" * 64])
    assert _compiled(other, (PYX, SOURCE, [THEIRS])) == OwnPath(SHOWN)
    assert _compiled(("pkg/own.py", "e" * 64, None), (SO, THEIRS, [])) == OwnPath(SHOWN)
    numpy = _call("reference", WHEEL | {"name": "numpy"}, "numpy/_g.so", THEIRS, [])
    numpy_source = numpy["code_run"]["sources"]
    assert _compiled(other, ("refpkg/a.py", SOURCE, None), numpy_source) == OwnPath(SHOWN)


# --- an installed package that names the repository -----------------------------------------------------


@both_ways
def test_a_package_that_names_the_repository_is_the_reference(
    world: dict[str, Any], tmp_path: Path, processes: int
) -> None:
    """Its commit is not known. That is said nowhere, and never as another commit."""
    top = tmp_path / "w"
    shutil.copytree(world["top"], top)
    site = top / "site-packages"
    shutil.copytree(top / "ref/refpkg", site / "refpkg")
    info = site / "refpkg-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: refpkg\nVersion: 1.0\nProject-URL: Source, {REF_URL}\n"
    )
    (info / "RECORD").write_text("refpkg/__init__.py,,\nrefpkg/a.py,,\n")
    path = [Path(__file__).parents[1] / "src", site, top / "port"]
    out = _python(top / "port/record.py", path, str(top / "store"), world["ref"], REF_URL)
    made = {**world, "top": top, **json.loads(out)}
    assert _judge(made, "score", "own", processes) == OwnPath(SHOWN)
    assert _judge(made, "score", "copies", processes).status == REFERENCE
