"""The reference is recognised by the content of its files too, and "shown" must be earned (G24)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity import code_origin
from bathos.parity.code_origin import FileWatch
from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader_checks import evaluate_g24_witness
from bathos.parity.own_path import (
    NOT_SHOWN,
    OTHER_WEIGHTS,
    REFERENCE,
    SHOWN,
    OwnPath,
    judge_own_path,
    judge_weights,
    own_path_lines,
    stored_own_path_lines,
)
from tests.test_parity_own_path_s211 import (
    PORT_URL,
    REF_URL,
    _graded,
    _lines,
    _repo,
    _sealed_call,
    sealed,  # noqa: F401 - a fixture
    world,  # noqa: F401 - a fixture
)

CORE = "import helperlib\ndef scores(x):\n    return helperlib.add(x, 1.0)\n"
KERNEL = '''
import collections, dataclasses, functools
import numpy as np
import helperlib
def own(x):
    return helperlib.add(x, 1.0)
def two_libraries(x):
    import otherlib, nourl
    return nourl.same(otherlib.add(x, 1.0))
def docwheel(x):
    import refdist; return refdist.scores(x)
def edited_wheel(x):
    import editedwheel; return editedwheel.scores(x)
def fork(x):
    import reffork.core; return reffork.core.scores(x)
def edited_fork(x):
    import editedfork.core; return editedfork.core.scores(x)
def vendored(x):
    from portpkg._vendor import core; return core.scores(x)
def raw_thread(x):
    import _thread, threading
    done = threading.Lock(); done.acquire()
    _thread.start_new_thread(done.release, ()); done.acquire()
    return x + 1.0
def samewheel(x):
    import samewheel; return samewheel.scores(x)
def execd(x):
    import refpkg.core
    names = {}; exec(open(refpkg.core.__file__).read(), names); return names["scores"](x)
def exec_text(x):
    names = {}; exec("def made(x):\\n    return x + 1.0\\n", names); return names["made"](x)
def exec_statements(x):
    names = {"x": x}; exec("y = x + 1.0", names); return names["y"]
@functools.lru_cache
def cached(x):
    return x + 1.0
def ordinary_classes(x):
    @dataclasses.dataclass(frozen=True, order=True)
    class Pair:
        a: float
        b: float = 1.0
    Named = collections.namedtuple("Named", "a b")
    return Pair(x).a + Named(1.0, 2.0).a
class Callable_:
    def __call__(self, x):
        return x + 1.0
instance = Callable_()
vectorized = np.vectorize(own)
'''
RECORD = '''
import json, sys
import refpkg.core, portpkg.kernel as k, refdist, installedport
from bathos.parity.compared_call import compared_call
def in_main(x):
    return k.own(x)
NAMES = ("raw_thread own two_libraries docwheel edited_wheel fork edited_fork vendored samewheel execd exec_text "
         "exec_statements cached ordinary_classes instance vectorized").split()
OURS = {n: getattr(k, n) for n in NAMES} | {
    "in_main": in_main, "installed_port": installedport.scores, "entry_docwheel": refdist.scores,
    "entry_library": refdist.other, "entry_vendored": __import__("portpkg._vendor.core", fromlist=["x"]).scores,
}
out = {}
for name, fn in OURS.items():
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(fn, 1.0)
    out[name] = cc.records
with compared_call(side="reference", frameworks=["none"]) as cc:
    cc.call(refpkg.core.scores, 1.0)
out["@reference"] = cc.records
json.dump(out, sys.stdout)
'''


def _package(site: Path, module: str, body: str, url: str = "", extra: str = "") -> None:
    (site / module).mkdir(parents=True)
    (site / module / "__init__.py").write_text(body, encoding="utf-8")
    files = f"{module}/__init__.py,,\n"
    if extra:
        (site / module / "extra.py").write_text(extra, encoding="utf-8")
        files += f"{module}/extra.py,,\n"
    info = site / f"{module}-1.0.dist-info"
    info.mkdir()
    line = f"Project-URL: Documentation, {url}\n" if url else ""
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {module}\nVersion: 1.0\n{line}", encoding="utf-8"
    )
    (info / "RECORD").write_text(files, encoding="utf-8")


@pytest.fixture(scope="module")
def places(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    top = tmp_path_factory.mktemp("places")
    ref = _repo(top / "ref", {"src/refpkg/__init__.py": "", "src/refpkg/core.py": CORE}, REF_URL)
    fork_url = "https://git.invalid/someone/fork"
    _repo(top / "fork", {"src/reffork/__init__.py": "", "src/reffork/core.py": CORE}, fork_url)
    edited = CORE + "# edited\n"
    _repo(top / "fork2", {"src/editedfork/__init__.py": "", "src/editedfork/core.py": edited}, fork_url)
    port = _repo(
        top / "port",
        {
            "src/portpkg/__init__.py": "",
            "src/portpkg/kernel.py": KERNEL,
            "src/portpkg/_vendor/__init__.py": "",
            "src/portpkg/_vendor/core.py": CORE,
            "record.py": RECORD,
            ".gitignore": "env/\n__pycache__/\n",
        },
        PORT_URL,
    )
    site = top / "port/env/lib/site-packages"
    docs = "https://refdist.docs.invalid/en/latest/"
    both = "from refdist.extra import other\nfrom refdist.core import scores\n"
    _package(site, "refdist", both, docs, "def other(x):\n    return x + 1.0\n")
    (site / "refdist/core.py").write_text(CORE, encoding="utf-8")
    with (site / "refdist-1.0.dist-info/RECORD").open("a", encoding="utf-8") as fh:
        fh.write("refdist/core.py,,\n")
    _package(site, "editedwheel", edited, docs)
    _package(site, "samewheel", edited, REF_URL)
    _package(site, "installedport", "def scores(x):\n    return x + 1.0\n", PORT_URL)
    _package(site, "helperlib", "def add(a, b):\n    return a + b\n", "https://git.invalid/h/h")
    _package(site, "otherlib", "def add(a, b):\n    return b + a\n", "https://git.invalid/o/o")
    _package(site, "nourl", "def same(x):\n    return x\n")
    paths = [top / d for d in ("ref/src", "fork/src", "fork2/src", "port/src")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (*paths, site)))}
    done = subprocess.run(
        [sys.executable, str(top / "port/record.py")], capture_output=True, text=True, env=env
    )
    assert done.returncode == 0, done.stderr
    return {"calls": json.loads(done.stdout), "ref": ref, "port": port, "paths": paths, "site": site}


def _judged(
    places: dict[str, Any],
    name: str,
    kind: str = "reference_implementation",
    *,
    impl: str = PORT_URL,
    identity: dict[str, Any] | None = None,
) -> tuple[OwnPath, bool]:
    calls = list(places["calls"][name])
    ident = {"repo": REF_URL, "commit": places["ref"]}
    if kind == "sealed_dump":
        ident = {"dump_sha256": "d" * 64, "upstream_commit": places["ref"]}
    else:
        calls += places["calls"]["@reference"]
    manifest = {"compared_calls": calls, "witnesses": {}}
    own = judge_own_path(
        manifest,
        declaration={"implementation": {"repo": impl}},
        reference={"id": "r", "kind": kind, "identity": ident | (identity or {})},
        dump={"producer": {"upstream_repo": REF_URL}},
        run_commit=places["port"],
    )
    return own, evaluate_g24_witness(manifest, ref_kind=kind, own_path=own)[0]


LIVE = ("reference_implementation", "upstream_live")


@pytest.mark.parametrize("kind", LIVE)
@pytest.mark.parametrize("name", ["docwheel", "fork", "vendored", "entry_docwheel", "entry_vendored"])
def test_an_unchanged_copy_of_the_reference_fails_wherever_it_lies(
    places: dict[str, Any], kind: str, name: str
) -> None:
    own, ok = _judged(places, name, kind)
    assert (own.status, ok) == (REFERENCE, False)
    assert "the same file content, sha256" in own.detail and "core.py" in own.detail


@pytest.mark.parametrize("name", ["docwheel", "fork", "vendored", "entry_vendored"])
def test_a_declared_executable_sha256_finds_a_copy_under_a_sealed_dump(
    places: dict[str, Any], name: str
) -> None:
    exe = hashlib.sha256(CORE.encode()).hexdigest()
    own, ok = _judged(places, name, "sealed_dump", identity={"executable_sha256": exe})
    assert (own.status, ok) == (REFERENCE, False)
    own, ok = _judged(places, "own", "sealed_dump", identity={"executable_sha256": exe})
    assert (own.status, ok) == (SHOWN, True)


@pytest.mark.parametrize(
    ("name", "named"),
    [
        ("edited_wheel", "package editedwheel 1.0"),
        ("edited_fork", "src/editedfork/core.py of another repository at commit"),
        ("two_libraries", "package nourl 1.0"),
        ("exec_text", "code compiled from text (made)"),
        ("exec_statements", "code compiled from text (<module>)"),
        ("vectorized", "package numpy"),
    ],
)
def test_other_code_beside_the_ports_own_is_named_and_does_not_fail(
    places: dict[str, Any], name: str, named: str
) -> None:
    for kind in (*LIVE, "sealed_dump"):
        own, ok = _judged(places, name, kind)
        assert (own.status, ok) == (SHOWN, True), own.detail
        assert named in own.detail
        assert ("package helperlib 1.0" in own.detail) is (
            kind == "sealed_dump" and name in ("edited_wheel", "edited_fork", "vectorized")
        )
        [line] = own_path_lines([("cell-a", own)])
        assert line.startswith("That no code of the reference ran in the port's call of cell cell-a: ")
        block = {"what_this_run_can_and_cannot_establish": {"cannot_establish": [line]}}
        assert stored_own_path_lines(block) == [line]


def test_source_text_of_the_reference_that_the_port_reads_and_runs(places: dict[str, Any]) -> None:
    own, ok = _judged(places, "execd")
    assert (own.status, ok) == (NOT_SHOWN, True)
    assert "core.py, a source file of the reference" in own.detail
    assert "code compiled from text (scores)" in own.detail


@pytest.mark.parametrize(
    "name", ["own", "in_main", "cached", "ordinary_classes", "instance", "installed_port"]
)
@pytest.mark.parametrize("kind", LIVE)
def test_an_honest_port_passes_without_a_line(places: dict[str, Any], kind: str, name: str) -> None:
    assert _judged(places, name, kind) == (OwnPath(SHOWN), True)


@pytest.mark.parametrize("kind", [*LIVE, "sealed_dump"])
def test_a_call_that_enters_another_package_is_not_shown(places: dict[str, Any], kind: str) -> None:
    own, ok = _judged(places, "entry_library", kind)
    assert (own.status, ok) == (NOT_SHOWN, True)
    assert "refdist.extra.other, is not the port's (package refdist 1.0)" in own.detail


def test_a_dispatch_counter_does_not_make_another_packages_function_the_ports(
    places: dict[str, Any],
) -> None:
    counter = {"schema_version": "g24_dispatch.v1", "kind": "dispatch_counter", "passed": True}
    own = judge_own_path(
        {
            "compared_calls": places["calls"]["entry_library"],
            "witnesses": {"g24_dispatch": counter},
        },
        declaration={"implementation": {"repo": PORT_URL}},
        reference={"kind": "sealed_dump", "identity": {"upstream_commit": places["ref"]}},
        run_commit=places["port"],
    )
    assert own.status != SHOWN


def test_one_declared_repository_does_not_make_its_wheel_the_port(places: dict[str, Any]) -> None:
    own, _ok = _judged(places, "samewheel", impl=REF_URL)
    assert own.status == NOT_SHOWN and "names the reference's repository" in own.detail


@pytest.mark.parametrize("kind", [*LIVE, "sealed_dump"])
@pytest.mark.parametrize("place", ["repository", "package"])
def test_an_equal_library_is_named_and_never_fails(kind: str, place: str) -> None:
    """The reference's entry function uses a small library that the port carries or has installed."""
    a, b, sha = "a" * 40, "b" * 40, "9" * 64
    files = {"refpkg/core.py": ["refpkg.core.scores"], "kept/lib.py": ["kept.lib.peak"]}
    ref = _one_repo_call("reference", a, files, {"kept/lib.py": sha})
    own = _one_repo_call("ours", b, {"portpkg/k.py": ["portpkg.k.f"]}, {})
    package = {"kind": "package", "name": "lib", "version": "1.2"}
    source = {"kind": "repository", "commit": b} if place == "repository" else package
    functions = [{"name": "lib.peak", "path": "lib/__init__.py"}]
    own["code_run"]["sources"].append({**source, "functions": functions, "files": {sha: "lib/__init__.py"}})
    code = {"schema": "bathos.reference_code/1", "status": "measured", "calls": [ref], "loaded": []}
    result = judge_own_path(
        {"compared_calls": [own] if kind == "sealed_dump" else [own, ref]},
        declaration={"implementation": {"repo": PORT_URL}},
        reference={"kind": kind, "identity": {"repo": REF_URL, "commit": a}},
        dump={"producer": {"upstream_repo": REF_URL, "reference_code": code}},
        run_commit=b,
    )
    assert result.status == SHOWN, result.detail
    if place == "repository":
        assert "the same content as kept/lib.py of the reference, which ran" in result.detail
        assert "let the port use its installed package" in result.detail
        assert "is not among" not in result.detail and "did not run" not in result.detail
    else:
        assert "package lib 1.2, which is not known to be the port's" in result.detail


def test_a_copy_in_the_port_fails_when_both_sides_declare_one_repository(
    places: dict[str, Any],
) -> None:
    for kind in LIVE:
        assert _judged(places, "vendored", kind, impl=REF_URL)[0].status == REFERENCE
        own, ok = _judged(places, "own", kind, impl=REF_URL)
        assert ok and "[implementation] paths is not declared" in own.detail


def test_a_thread_started_without_the_threading_module_is_disclosed(places: dict[str, Any]) -> None:
    own, _ok = _judged(places, "raw_thread", "upstream_live")
    assert own.status == NOT_SHOWN and "it used other threads" in own.detail


@pytest.mark.parametrize("remote", ["", "https://git.invalid/someone/else"])
def test_code_of_a_third_repository_is_not_the_ports_with_or_without_a_remote(remote: str) -> None:
    """What a checkout's ``origin`` is must not decide whether the port's code counts as shown."""
    origin = {"kind": "repository", "commit": "c" * 40, "path": "a.py"}
    if remote:
        origin["remote_sha256"] = hashlib.sha256(b"git.invalid/someone/else").hexdigest()
    call = {
        "side": "ours",
        "entry": {"qualname": "a.f", "file": "a.py", "file_sha256": "1" * 64, "origin": origin},
        "code_run": {
            "status": "measured",
            "sources": [{**origin, "functions": [{"name": "a.f", "path": "a.py"}]}],
        },
    }
    own = judge_own_path(
        {"compared_calls": [call]},
        declaration={},
        reference={"kind": "sealed_dump", "identity": {"repo": REF_URL}},
        run_commit="b" * 40,
    )
    assert own.status == NOT_SHOWN and "the function that it enters, a.f, is not the port's" in own.detail


# --- port and reference in one repository -------------------------------------------------------


def _one_repo_call(side: str, commit: str, files: dict[str, list[str]], shas: dict[str, str]) -> dict:
    origin = {"kind": "repository", "commit": commit}
    path, names = next(iter(files.items()))
    functions = [{"name": n, "path": p} for p, ns in files.items() for n in ns]
    table = {shas.get(p, hashlib.sha256(p.encode()).hexdigest()): p for p in files}
    sha = next(k for k, v in table.items() if v == path)
    return {
        "side": side,
        "entry": {"qualname": names[0], "file": path, "file_sha256": sha, "origin": {**origin, "path": path}},
        "code_run": {
            "status": "measured",
            "sources": [{**origin, "functions": functions, "files": table}],
        },
    }


def _one_repo(ours: dict, theirs: dict, kind: str, commit: str, run: str, **identity: str) -> OwnPath:
    return judge_own_path(
        {"compared_calls": [ours, theirs]},
        declaration={"implementation": {"repo": REF_URL, "paths": ["pkg/port.py", "pkg/copy.py", "pkg/both.py", "pkg/util.py"]}},
        reference={"kind": kind, "identity": {"repo": REF_URL, "commit": commit, **identity}},
        run_commit=run,
    )


def test_an_unchanged_helper_is_no_sign_of_the_reference_in_one_repository() -> None:
    a, b = "a" * 40, "b" * 40
    helper = {"pkg/util.py": ["pkg.util.g"]}
    new = _one_repo_call("ours", b, {"pkg/k.py": ["pkg.k.f"], **helper}, {"pkg/k.py": "1" * 64})
    old = _one_repo_call("reference", a, {"pkg/k.py": ["pkg.k.f"], **helper}, {})
    assert _one_repo(new, old, "own_prior_version", a, b) == OwnPath(SHOWN)
    own = _one_repo(new, old, "reference_implementation", a, b)
    assert own.status == NOT_SHOWN and "declare kind own_prior_version" in own.detail
    same = _one_repo_call("ours", b, {"pkg/k.py": ["pkg.k.f"], **helper}, {})
    own = _one_repo(same, old, "own_prior_version", a, b)
    assert own.status == NOT_SHOWN and "also ran in the reference's call" in own.detail


def test_two_functions_of_one_file_are_told_apart_and_a_copied_file_is_not() -> None:
    a = "a" * 40
    entry = {"entrypoint": "pkg.both:theirs", "executable_sha256": hashlib.sha256(b"pkg/both.py").hexdigest()}
    util = {"pkg/util.py": ["pkg.util.g"]}
    port = _one_repo_call("ours", a, {"pkg/both.py": ["pkg.both.ours"], **util}, {})
    ref = _one_repo_call("reference", a, {"pkg/both.py": ["pkg.both.theirs"], **util}, {})
    own = _one_repo(port, ref, "reference_implementation", a, a, **entry)
    assert own.status == NOT_SHOWN and "If one file holds both sides, split it." in own.detail
    assert _one_repo(ref | {"side": "ours"}, ref, "reference_implementation", a, a, **entry).status == REFERENCE
    copied = _one_repo_call(
        "ours", a, {"pkg/copy.py": ["pkg.copy.theirs"]}, {"pkg/copy.py": entry["executable_sha256"]}
    )
    assert _one_repo(copied, ref, "reference_implementation", a, a, **entry).status == REFERENCE


def test_a_later_commit_does_not_make_the_vendored_reference_the_port() -> None:
    """One repository, a sealed dump made at commit a, the cells run at commit b."""
    a, b = "a" * 40, "b" * 40
    identity = {"dump_sha256": "d" * 64, "upstream_commit": a, "repo": REF_URL}
    vendored = _one_repo_call("ours", b, {"vendored_ref/core.py": ["vendored_ref.core.scores"]}, {})
    port = _one_repo_call("ours", b, {"pkg/port.py": ["pkg.port.scores"]}, {})
    script = _one_repo_call(
        "ours", b, {"scripts/common.py": ["common.run"], "pkg/port.py": ["pkg.port.scores"]}, {}
    )
    both = _one_repo_call(
        "ours", b, {"pkg/port.py": ["pkg.port.f"], "vendored_ref/core.py": ["vendored_ref.core.g"]}, {}
    )

    def judged(call: dict, **more: str) -> OwnPath:
        return judge_own_path(
            {"compared_calls": [call]},
            declaration={"implementation": {"repo": REF_URL, "paths": ["pkg/port.py"]}},
            reference={"kind": "sealed_dump", "identity": identity | more},
            run_commit=b,
        )

    own = judged(vendored)
    assert own.status == NOT_SHOWN
    assert "vendored_ref/core.py is outside [implementation] paths" in own.detail
    own = judged(script)
    assert own.status == NOT_SHOWN and "common.run in scripts/common.py, which is outside" in own.detail
    assert judged(port).status == SHOWN and "could not be checked" in judged(port).detail
    own = judged(both)
    assert own.status == NOT_SHOWN and "vendored_ref/core.py, which is outside" in own.detail
    exe = hashlib.sha256(b"vendored_ref/core.py").hexdigest()
    for call in (vendored, both):
        assert judged(call, executable_sha256=exe).status == REFERENCE
    own = judged(port, executable_sha256=exe)
    assert own.status == SHOWN
    assert "Only copies of the file with the declared executable_sha256 were looked for" in own.detail


CORE_FILE, UTIL_FILE = "refpkg/core.py", "refpkg/util.py"
LIVE_PORTS = {
    "own": {"portpkg/k.py": ["portpkg.k.own"]},
    "inner": {"portpkg/k.py": ["portpkg.k.f"], CORE_FILE: ["refpkg.core.inner"]},
    "unrelated": {"portpkg/k.py": ["portpkg.k.f"], CORE_FILE: ["refpkg.core.other"]},
    "helper": {"portpkg/k.py": ["portpkg.k.f"], UTIL_FILE: ["refpkg.util.g"]},
    "outer": {"portpkg/k.py": ["portpkg.k.f"], CORE_FILE: ["refpkg.core.inner", "refpkg.core.outer"]},
    "entered": {CORE_FILE: ["refpkg.core.outer", "refpkg.core.inner"], UTIL_FILE: ["refpkg.util.g"]},
}


def _live(
    name: str, kind: str, ref_at: str, paths: list[str] | None, witness: Any = None, **identity: str
) -> OwnPath:
    """The reference is declared at commit a, the port runs at commit b of the same repository."""
    theirs = LIVE_PORTS["entered"]
    remote = {"remote_sha256": hashlib.sha256(b"git.invalid/made-up/refpkg").hexdigest()}
    calls = [_one_repo_call("ours", "b" * 40, LIVE_PORTS[name], {})]
    calls.append(_one_repo_call("reference", ref_at, theirs, {}))
    for call in calls:
        call["entry"]["origin"] |= remote
        call["code_run"]["sources"][0] |= remote
    return judge_own_path(
        {"compared_calls": calls, "witnesses": {"g24_dispatch": witness} if witness else {}},
        declaration={"implementation": {"repo": REF_URL, **({"paths": paths} if paths else {})}},
        reference={"kind": kind, "identity": {"repo": REF_URL, "commit": "a" * 40, **identity}},
        run_commit="b" * 40,
    )


@pytest.mark.parametrize("kind", LIVE)
@pytest.mark.parametrize("ref_at", ["a" * 40, "b" * 40])
@pytest.mark.parametrize("name", [n for n in LIVE_PORTS if n != "own"])
def test_declaring_more_never_hides_a_live_reference_in_one_repository(
    kind: str, ref_at: str, name: str
) -> None:
    core = {"executable_sha256": hashlib.sha256(CORE_FILE.encode()).hexdigest()}
    entry = {"entrypoint": "refpkg.core:outer"} if kind == "reference_implementation" else {}
    ranks = {}
    for exe, more in {"": {}, "right": core, "other": {"executable_sha256": "ab" * 32}}.items():
        for paths in (None, ["portpkg"]):
            own = _live(name, kind, ref_at, paths, **entry, **more)
            ranks[exe, bool(paths)] = 0 if own.status == REFERENCE else 1 if own.detail else 2
            if name == "helper":
                assert own.status != REFERENCE or paths  # it may be the port's as well
    assert 2 not in ranks.values(), ranks  # never silent, also for a function that its call did not run
    for (exe, paths), rank in ranks.items():
        assert rank <= ranks["", paths] and rank <= ranks[exe, False], ranks


@pytest.mark.parametrize("ref_at", ["a" * 40, "b" * 40])
def test_the_declared_file_is_named_with_the_function_that_ran(ref_at: str) -> None:
    exe = hashlib.sha256(CORE_FILE.encode()).hexdigest()
    identity = {"entrypoint": "refpkg.core:outer", "executable_sha256": exe}
    own = _live("inner", "reference_implementation", ref_at, None, **identity)
    assert own.status == NOT_SHOWN
    assert "refpkg.core.inner in refpkg/core.py" in own.detail and "executable_sha256" in own.detail
    assert "The port must not run that file" in own.detail
    counter = {"schema_version": "g24_dispatch.v1", "kind": "dispatch_counter", "passed": True}
    counted = _live("inner", "reference_implementation", ref_at, None, counter, **identity)
    assert counted == own  # a counter does not outweigh what was seen to run
    for name in ("outer", "entered"):  # the declared entrypoint, with the declared content
        assert _live(name, "reference_implementation", ref_at, None, **identity).status == REFERENCE
    # Paths cannot make the declared file the port's without a word.
    own = _live("inner", "reference_implementation", ref_at, ["portpkg", "refpkg"], **identity)
    assert own.status == NOT_SHOWN and "which has the declared executable_sha256" in own.detail
    own = _live("own", "reference_implementation", ref_at, ["portpkg"], **identity)
    if ref_at == "a" * 40:
        assert own == OwnPath(SHOWN)
    else:  # its util.py ran at another commit than the declared one, and only core.py is declared
        assert own.status == SHOWN and f"the declared commit is {'a' * 40}" in own.detail


def test_entering_the_references_own_checkout_without_an_entrypoint_is_disclosed() -> None:
    """One function there may start compiled code of either side, so this does not fail."""
    call = _one_repo_call("ours", "a" * 40, LIVE_PORTS["entered"], {})
    ref = call | {"side": "reference"}
    own = judge_own_path(
        {"compared_calls": [call, ref]},
        declaration={"implementation": {"repo": REF_URL}},
        reference={"kind": "upstream_live", "identity": {"repo": REF_URL, "commit": "a" * 40}},
        run_commit="b" * 40,
    )
    assert own.status == NOT_SHOWN and "the reference's and not the run's" in own.detail


def test_a_live_vendored_reference_is_known_at_a_later_commit_too() -> None:
    a, b = "a" * 40, "b" * 40
    files = {"vendored_ref/core.py": ["vendored_ref.core.scores"]}
    ref = _one_repo_call("reference", b, files, {})
    port = _one_repo_call("ours", b, {"pkg/port.py": ["pkg.port.scores"]}, {})
    assert _one_repo(port, ref, "upstream_live", a, b) == OwnPath(SHOWN)
    assert _one_repo(ref | {"side": "ours"}, ref, "upstream_live", a, b).status == REFERENCE


@pytest.mark.parametrize("kind", ["reference_implementation", "upstream_live"])
@pytest.mark.parametrize("shared", [True, False])
def test_one_function_that_starts_either_side_is_not_taken_for_the_reference(
    kind: str, shared: bool
) -> None:
    """The port is compiled or runs in a thread, so only the shared function is seen."""
    a, b = "a" * 40, "b" * 40
    run = {"scripts/common.py": ["common.run"]}
    ref = _one_repo_call("reference", b, {**run, "vendored_ref/core.py": ["vendored_ref.core.g"]}, {})
    identity = {"repo": REF_URL, "commit": a, "entrypoint": "vendored_ref.core:g"}
    for theirs in (ref, _one_repo_call("reference", b, run, {})):
        for status in ("measured", "partial"):
            ours = _one_repo_call("ours", b, run, {})
            ours["code_run"] |= {"status": status, "limits": ["it used other threads"]}
            own = judge_own_path(
                {"compared_calls": [ours, theirs]},
                declaration={
                    "implementation": {"repo": REF_URL if shared else PORT_URL, "paths": ["src/port"]}
                },
                reference={"kind": kind, "identity": identity},
                run_commit=b,
            )
            assert own.status in ((NOT_SHOWN,) if shared else (NOT_SHOWN, SHOWN)), own.detail


def test_a_helper_outside_the_declared_paths_is_no_issue_in_the_ports_own_repository() -> None:
    b = "b" * 40
    call = _one_repo_call("ours", b, {"src/port/k.py": ["port.k.f"], "tools/h.py": ["h.g"]}, {})
    own = judge_own_path(
        {"compared_calls": [call]},
        declaration={"implementation": {"repo": PORT_URL, "paths": ["src/port"]}},
        reference={"kind": "sealed_dump", "identity": {"repo": REF_URL, "upstream_commit": "a" * 40}},
        run_commit=b,
    )
    assert own.status == SHOWN and "tools/h.py" not in own.detail


@pytest.mark.parametrize(
    ("origin", "step"),
    [
        ({"kind": "unknown"}, "Commit that file"),
        ({"kind": "stdlib"}, "Pass a function of the port's repository"),
        ({"kind": "repository", "commit": "c" * 40}, "Pass a function of the port's repository"),
        ({"kind": "repository", "commit": "b" * 40}, "add it to [implementation] paths"),
        ({"kind": "repository", "commit": "a" * 40}, "add it to [implementation] paths"),
        ({"kind": "package", "name": "x", "version": "1"}, "Pass a function of the port's repository"),
        ({"kind": "package", "name": "refpkg", "version": "9"}, "without the reference's package"),
    ],
)
def test_each_reason_for_the_entered_function_has_its_own_step(origin: dict, step: str) -> None:
    call = {
        "side": "ours",
        "entry": {"qualname": "m.f", "file": "m.py", "origin": {**origin, "path": "m.py"}},
        "code_run": {
            "status": "measured",
            "sources": [{**origin, "functions": [{"name": "m.f", "path": "m.py"}]}],
        },
    }
    own = judge_own_path(
        {"compared_calls": [call]},
        declaration={"implementation": {"repo": REF_URL, "paths": ["pkg"]}},
        reference={
            "kind": "sealed_dump",
            "identity": {"repo": REF_URL, "upstream_commit": "a" * 40, "package": "refpkg", "version": "1"},
        },
        run_commit="b" * 40,
    )
    assert own.status == NOT_SHOWN and step in own.detail, own.detail


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("/srv/code/ref", "file:///srv/code/ref/.git"),
        ("/srv/code/ref.git", "/srv/code/x/../ref/"),
        ("git@box:me/ref.git", "ssh://box/me/ref"),
        ("https://u:secret@git.invalid/Me/ref", "git@git.invalid:me/ref.git"),
    ],
)
def test_repository_addresses_that_name_one_place_are_equal(one: str, other: str) -> None:
    from bathos_parity_runner.entry_origin import _remote_sha256

    assert code_origin.repo_sha256(one) == code_origin.repo_sha256(other) is not None
    assert _remote_sha256(one) == _remote_sha256(other) == code_origin.repo_sha256(one)


@pytest.mark.parametrize("url", ["", "../ref", "ref", "C:\\code\\ref", "/", "file://", "https://git.invalid/"])
def test_what_names_no_repository_has_no_digest(url: str) -> None:
    from bathos_parity_runner.entry_origin import _remote_sha256

    assert code_origin.repo_sha256(url) is None and _remote_sha256(url) is None


def test_a_reference_declared_by_its_local_folder_is_recognised(places: dict[str, Any]) -> None:
    folder = str(places["paths"][0].parent)
    for name, status in (("own", SHOWN), ("two_libraries", SHOWN), ("entry_docwheel", REFERENCE)):
        own, ok = _judged(places, name, identity={"repo": folder})
        assert (own.status, ok) == (status, status == SHOWN), own.detail
    # The folder alone, without the commit, is enough.
    call = places["calls"]["@reference"][0] | {"side": "ours"}
    own = judge_own_path(
        {"compared_calls": [call]},
        declaration={"implementation": {"repo": PORT_URL}},
        reference={"kind": "sealed_dump", "identity": {"repo": folder}},
        run_commit=places["port"],
    )
    assert own.status == REFERENCE


# --- files read ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "way",
    ["site_packages", "a+b", "O_CREAT", "r+b and changed", "read, then replaced", "/dev/fd", "copy.py",
     "copy.so", "copy.pth", "copy.pt", "copy.ckpt", "copy.safetensors", "copy.h5", "copy.pkl"],
)
def test_a_copy_of_the_dump_is_noticed_wherever_and_however_it_is_read(
    sealed: dict[str, Any], monkeypatch: pytest.MonkeyPatch, way: str  # noqa: F811
) -> None:
    top, good = sealed["top"], sealed["files"]["b"].read_bytes()
    name = "lib/python3.13/site-packages/data/ref.npz" if way == "site_packages" else "x.npz"
    copy = top / (way if way.startswith("copy.") else name)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(good)
    monkeypatch.setattr("bathos.parity.code_origin._stdlib_dirs", lambda: (str(top / "lib/python3.13"),))

    def port(_x: Any) -> Any:
        if way in ("a+b", "r+b and changed"):
            with open(copy, way[:3]) as fh:
                fh.seek(0)
                data = fh.read()
                if "changed" in way:
                    fh.write(b"more")
        elif way in ("O_CREAT", "/dev/fd"):
            fd = os.open(copy, os.O_RDONLY | (os.O_CREAT if way == "O_CREAT" else 0))
            with open(f"/dev/fd/{fd}" if way == "/dev/fd" else fd, "rb") as fh:
                data = fh.read()
        else:
            data = copy.read_bytes()
            if "replaced" in way:
                copy.write_bytes(b"")
        assert data == good
        return sealed["x"] + 2.0

    try:
        own = _sealed_call(sealed, port, sealed["x"])
    finally:
        code_origin._origin_in_state.cache_clear()  # it saw the made-up standard library
    assert own.status == REFERENCE and "holds only the reference's values" in own.detail


def test_a_dump_file_that_holds_inputs_only_is_no_issue(tmp_path: Path) -> None:
    from bathos.parity.sealed_dump import declared_dump
    from bathos.parity.sealed_dump_writer import write_sealed_dump
    from bathos.parity.store import ParityStore

    store = ParityStore(tmp_path / "store")
    (tmp_path / "make.py").write_text("# made up\n", encoding="utf-8")
    x = np.array([0.25, 1.5])
    dump = write_sealed_dump(
        store=store, upstream_repo=REF_URL, upstream_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
        producer_script=tmp_path / "make.py", producer_run_id="run-made-up-1",
        cases={"inputs": {"x": x}, "outputs": {"y": x + 1.0}},
    )
    made = {"store": store, "sha": dump.dump_sha256}
    path = store.blob_path(dump.case_bundle_sha256s["inputs"])
    with compared_call(side="ours", frameworks=["numpy"]) as cc:
        cc.call(lambda: np.load(path)["x"] + 1.0)
    reference = {"kind": "sealed_dump", "identity": {"dump_sha256": made["sha"]}}
    own = judge_own_path(
        {"compared_calls": cc.records},
        declaration={"cell_plan": [{"reference_members": {"y": "outputs/y"}}]},
        reference=reference,
        dump=declared_dump(store, reference),
    )
    assert "a file of the sealed dump" not in own.detail and own.status == NOT_SHOWN


def test_what_python_reads_and_what_the_call_itself_makes_are_not_inputs(tmp_path: Path) -> None:
    import inspect
    import linecache

    (tmp_path / "lazily_imported.py").write_text("ONE = 1\n", encoding="utf-8")
    with FileWatch() as watch:
        sys.path.insert(0, str(tmp_path))
        try:
            import lazily_imported  # ty: ignore[unresolved-import]
        finally:
            sys.path.remove(str(tmp_path))
        linecache.clearcache()
        assert "def _repo" in inspect.getsource(_repo)
        (tmp_path / "made").write_bytes(b"1")
        (tmp_path / "made").read_bytes()
        Path(json.__file__).read_bytes()
    assert lazily_imported.ONE == 1
    assert watch.result()["files"] == [] and watch.result()["status"] == "measured"


@pytest.mark.parametrize("suffix", ["pt", "pth", "ckpt"])
def test_weights_that_torch_loads_in_the_call_are_seen(tmp_path: Path, suffix: str) -> None:
    torch = pytest.importorskip("torch")
    file = tmp_path / f"model.{suffix}"
    torch.save({"w": torch.ones(2)}, file)
    with compared_call(side="ours", frameworks=["torch"]) as cc:
        cc.call(lambda: torch.load(file)["w"])
    read = [f["sha256"] for f in cc.records[0]["files_read"]["files"]]
    assert hashlib.sha256(file.read_bytes()).hexdigest() in read


def test_a_compiled_torch_module_is_known_by_the_class_it_wraps() -> None:
    torch = pytest.importorskip("torch")

    class Port(torch.nn.Module):
        def forward(self, x: Any) -> Any:
            return x + 1.0

    @torch.compile(backend="eager")
    def port(x: Any) -> Any:
        return x + 1.0

    for fn, name in ((torch.compile(Port(), backend="eager"), "Port"), (Port(), "Port"), (port, "port")):
        with compared_call(side="ours", frameworks=["torch"]) as cc:
            cc.call(fn, torch.ones(2))
        entry = cc.records[0]["entry"]
        assert entry["qualname"].endswith(name)
        assert entry["file_sha256"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


# --- weights ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("artifact", "file"),
    [("w.npy", "data/w.npy"), ("data/w.pth", "data/w.pth"), ("./w.pth", "w.pth")],
)
def test_other_weights_than_declared_are_seen_by_bare_name_and_any_suffix(
    sealed: dict[str, Any], artifact: str, file: str  # noqa: F811
) -> None:
    path = sealed["top"] / file
    path.parent.mkdir(exist_ok=True)
    declared = sealed["top"] / "declared.bin"
    for target, value in ((declared, 1.7), (path, 9.9)):
        with target.open("wb") as fh:
            np.save(fh, np.array(value))
    sha = hashlib.sha256(declared.read_bytes()).hexdigest()

    def weights(*also: Path, **kw: Any) -> OwnPath | None:
        def port(x: Any) -> Any:
            return x * [np.load(p) for p in (path, *also)][0]

        with compared_call(side="ours", frameworks=["numpy"]) as cc:
            out = cc.call(port, sealed["x"])
        _, manifest = write_cell_evidence(
            store=sealed["store"], record_id="rec-x", cell_id="c", run_id="r",
            ours_arrays={"y": out}, reference_arrays={"y": out},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=[*cc.records, {**cc.records[0], "side": "reference"}], **kw,
        )
        impl = {"weights": {"artifact_path": artifact, "artifact_sha256": sha}}
        return judge_weights(manifest, {"implementation": impl})

    own = weights()
    assert own is not None and own.status == OTHER_WEIGHTS
    own = weights(weights_path=declared)
    assert own is not None
    if "/" in artifact.removeprefix("./"):
        assert own.status == OTHER_WEIGHTS
    else:
        assert own.status == NOT_SHOWN and "a file of the same name" in own.detail
        assert weights(declared) is None


# --- parity-run ---------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["vendored", "wheel", "one_wheel", "honest"])
def test_parity_run_recognises_a_copy_of_the_reference_through_ingest(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, where: str  # noqa: F811
) -> None:
    source = world["top"] / "ref/src/refpkg/core.py"
    site = world["top"] / "port/env/lib/site-packages"
    target = "portpkg.kernel:entry"
    if where == "vendored":
        shutil.copyfile(source, world["top"] / "port/src/portpkg/copied.py")
        target = "portpkg.copied:entry"
    elif where != "honest":
        if not (site / "copywheel").exists():
            _package(site, "copywheel", source.read_text(encoding="utf-8"), "https://docs.invalid/en/x")
        target = "copywheel:entry"
    if where == "one_wheel":
        import tests.test_parity_own_path_s211 as base

        adapter = base._adapter
        monkeypatch.setattr(
            base,
            "_adapter",
            lambda path, w, name, *a, **k: adapter(
                path, w, target if name == "refpkg.core:entry" else name, *a, **k
            ),
        )
    made = _graded(tmp_path, world, target=target, monkeypatch=monkeypatch)
    [cell] = made["result"]["cells"]
    [line] = [x for x in _lines(made["result"]) if "ran its own code" in x]
    if where in ("vendored", "wheel"):
        assert (cell["verdict"], cell["flags"]) == ("fail", ["own_path_not_shown"])
        assert "the same file content, sha256" in line
    else:
        assert cell["verdict"] == "pass", cell["flags"]
        assert ("Both sides started the same file" in line) is (where == "one_wheel")


@pytest.mark.parametrize("flag", ["code_key_absent", "code_key_script_scope"])
def test_a_missing_code_key_is_explained_with_a_step_that_works(flag: str) -> None:
    from bathos.parity.headline import cell_problem_text

    text = cell_problem_text({"flags": [flag]})
    assert text.startswith(f"{flag}: ") and "a module that the script imports" in text


@pytest.mark.parametrize("kind", ["reference_implementation", "upstream_live"])
@pytest.mark.parametrize("name", ["portpkg.k.f", "portpkg.copied.scores"])
def test_a_live_reference_that_works_out_of_sight_is_disclosed_with_two_repositories(
    kind: str, name: str
) -> None:
    """A copy cannot be recognised then, so an honest port and a copy get the same line."""
    path = name.rpartition(".")[0].replace(".", "/") + ".py"
    ours = _one_repo_call("ours", "b" * 40, {path: [name]}, {})
    theirs = _one_repo_call("reference", "a" * 40, {"refpkg/run.py": ["refpkg.run.start"]}, {})

    def judged() -> OwnPath:
        return judge_own_path(
            {"compared_calls": [ours, theirs]},
            declaration={"implementation": {"repo": "https://git.invalid/made-up/port"}},
            reference={"kind": kind, "identity": {"repo": REF_URL, "commit": "a" * 40}},
            run_commit="b" * 40,
        )

    assert judged() == OwnPath(SHOWN)
    theirs["code_run"] |= {"status": "partial", "limits": ["it started another process"]}
    own = judged()
    assert own.status == SHOWN
    assert "refpkg.run.start, could not be measured in full (it started another process)" in own.detail
    assert "If the reference can only run elsewhere, this stays unknown." in own.detail


@pytest.mark.parametrize("kind", ["reference_implementation", "upstream_live"])
@pytest.mark.parametrize("owner", ["port", "library"])
def test_a_copy_in_the_ports_own_package_is_not_taken_for_a_library(kind: str, owner: str) -> None:
    """Only a package of neither side is exempt: that one is listed as other code."""
    ref_files = {"refpkg/api.py": ["refpkg.api.run"], "refpkg/core.py": ["refpkg.core.scores"]}
    theirs = _one_repo_call("reference", "a" * 40, ref_files, {})
    port_url = "https://git.invalid/made-up/port"
    urls = [hashlib.sha256(b"git.invalid/made-up/port").hexdigest()] if owner == "port" else []
    copied = hashlib.sha256(b"refpkg/core.py").hexdigest()

    def judged(*names: str) -> OwnPath:
        files = {("pk/core.py" if n == "pk.core.scores" else "pk/k.py"): [n] for n in names}
        ours = _one_repo_call("ours", "b" * 40, files, {"pk/core.py": copied})
        package = {"kind": "package", "name": "pk", "version": "1.0", "repo_sha256s": urls}
        ours["entry"]["origin"] = {**package, "path": ours["entry"]["file"]}
        [source] = ours["code_run"]["sources"]
        ours["code_run"]["sources"] = [{**source, **package, "commit": None}]
        return judge_own_path(
            {"compared_calls": [ours, theirs]},
            declaration={"implementation": {"repo": port_url}},
            reference={"kind": kind, "identity": {"repo": REF_URL, "commit": "a" * 40}},
            run_commit="b" * 40,
        )

    calls, enters = judged("pk.k.f", "pk.core.scores"), judged("pk.core.scores")
    if owner == "port":
        assert judged("pk.k.f") == OwnPath(SHOWN)
        assert calls.status == SHOWN and "pk.core.scores in pk/core.py, the same content" in calls.detail
        assert enters.status == REFERENCE
    else:
        assert calls.status != REFERENCE and "package pk 1.0" in calls.detail
        assert enters.status != REFERENCE and enters.detail
