"""A sealed dump records the reference's files, so an unmodified copy in the port is recognised (G24)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.own_path import (
    NOT_SHOWN,
    REFERENCE,
    SHOWN,
    OwnPath,
    judge_own_path,
    own_path_lines,
)
from bathos.parity.sealed_dump import (
    SealedDumpError,
    declared_dump,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
)
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from tests.test_parity_own_path_s211 import PORT_URL, REF_URL, _git, _repo

UNCHECKED = "whether an unmodified copy of the reference ran could not be checked"
CORE = "import numpy as np\nfrom .inner import shift\ndef scores(x):\n    return np.add(shift(x), 1.0)\n"
INNER = "def shift(x):\n    return x - 0.0\n"
SIX = "def text(x):\n    return x\n"
MAKE = '''
import subprocess, sys
from pathlib import Path
import numpy as np
{imports}
from bathos.parity.compared_call import compared_call
from bathos.parity.sealed_dump_writer import write_sealed_dump
x = np.array([0.25, 1.5])
store, commit, mode = sys.argv[1:4]
calls = []
def child(v):
    subprocess.run(["true"], check=True)
    return v + 1.0
def wrapped(v):
    return v + 1.0
if mode == "plain":
    y = reference(x)
else:
    common = getattr(sys.modules.get("common"), "ref_side", None)
    fns = {{"calls": [reference], "lambda": [lambda v: reference(v)], "dispatch": [common],
        "child": [child], "wrapped": [wrapped], "mixed": [reference, wrapped]}}[mode]
    for fn in fns:
        with compared_call(side="reference", frameworks=["none"]) as cr:
            y = cr.call(fn, x)
        calls += cr.records
print(write_sealed_dump(store=store, upstream_repo="{url}", upstream_commit=commit, producer_script=__file__,
    producer_run_id="run-made-up-1", arrays={{"x": x, "y": y}}, compared_calls=calls).dump_sha256)
'''
RECORD = '''
import json, sys
import numpy as np
{imports}
from bathos.parity.compared_call import compared_call
out = {{}}
for name, fn in {{{fns}}}.items():
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(fn, np.array([0.25, 1.5]))
    out[name] = cc.records
json.dump(out, sys.stdout)
'''


def _python(script: Path, path: list[Path], *args: str) -> str:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, path)), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run(
        [sys.executable, str(script), *args], capture_output=True, text=True, env=env, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _values(store: Any, reference: dict[str, Any]) -> Any:
    """What the grader passes as ``stored``."""
    sha = reference["identity"]["dump_sha256"]
    return lambda key: load_sealed_dump_arrays(store, sha)[key]


def _judge(
    world: dict[str, Any], name: str, dump: str, *, paths: list[str] | None = None, **identity: str
) -> OwnPath:
    reference = {"kind": "sealed_dump", "identity": {"dump_sha256": dump, **identity}}
    implementation = {"repo": world["impl"], **({"paths": paths} if paths else {})}
    return judge_own_path(
        {"compared_calls": world["calls"][name]},
        declaration={"implementation": implementation},
        reference=reference,
        dump=declared_dump(world["store"], reference),
        run_commit=world["run_commit"],
        compared={"y"},  # the dumps hold the input x too
        stored=_values(world["store"], reference),
    )


# --- two repositories --------------------------------------------------------------------------------

KERNEL = '''
import numpy as np
import helperlib
from portpkg.third_party import six
from portpkg.copied import core as copied, inner
from portpkg.edited import core as edited
def own(x):
    return np.add(x, 1.0)
def helper(x):
    return helperlib.add(x, 1.0)
def carried_library(x):
    return np.add(six.text(x), 1.0)
def copy_inside(x):
    return copied.scores(x)
def copy_of_a_part(x):
    return np.add(inner.shift(x), 1.0)
def edited_copy(x):
    return edited.scores(x)
'''


@pytest.fixture(scope="module")
def two(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    top = tmp_path_factory.mktemp("two")
    ref = _repo(
        top / "ref",
        {
            "src/refpkg/__init__.py": "VERSION = '1'\n",
            "src/refpkg/core.py": CORE,
            "src/refpkg/inner.py": INNER,
            "src/refpkg/_vendor/__init__.py": "",
            "src/refpkg/_vendor/six.py": SIX,
        },
        REF_URL,
    )
    port = _repo(
        top / "port",
        {
            **{f"src/portpkg/{d}__init__.py": "" for d in ("", "third_party/", "copied/", "edited/")},
            "src/portpkg/kernel.py": KERNEL,
            "src/portpkg/third_party/six.py": SIX,
            "src/portpkg/copied/core.py": CORE,
            "src/portpkg/copied/inner.py": INNER,
            "src/portpkg/edited/core.py": CORE + "# edited\n",
            "src/portpkg/edited/inner.py": INNER + "# edited\n",
            "make.py": MAKE.format(
                imports="import helperlib, refpkg._vendor.six\nfrom refpkg.core import scores as reference",
                url=REF_URL,
            ),
            "elsewhere.py": MAKE.format(imports="reference = lambda x: x + 1.0", url=REF_URL),
            "only_init.py": MAKE.format(
                imports="import refpkg\nreference = lambda x: x + 1.0", url=REF_URL
            ),
            "record.py": RECORD.format(
                imports="import portpkg.kernel as k",
                fns=", ".join(
                    f'"{n}": k.{n}'
                    for n in ("own", "helper", "carried_library", "copy_inside", "copy_of_a_part", "edited_copy")
                )
                + ', "entered": k.copied.scores',
            ),
            ".gitignore": "env/\n",
        },
        PORT_URL,
    )
    site = top / "port/env/lib/site-packages"
    (site / "helperlib-1.0.dist-info").mkdir(parents=True)
    (site / "helperlib.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (site / "helperlib-1.0.dist-info/METADATA").write_text(
        "Metadata-Version: 2.1\nName: helperlib\nVersion: 1.0\n", encoding="utf-8"
    )
    (site / "helperlib-1.0.dist-info/RECORD").write_text("helperlib.py,,\n", encoding="utf-8")
    store = ParityStore(top / "store")
    path = [Path(__file__).parents[1] / "src", top / "ref/src", top / "port/src", site]
    dumps = {
        mode: _python(top / "port/make.py", path, str(store.root), ref, mode)
        for mode in ("plain", "calls", "lambda", "mixed")
    }
    for mode in ("plain", "child", "wrapped"):  # the reference itself ran in another process
        dumps[f"init_{mode}"] = _python(top / "port/only_init.py", path, str(store.root), ref, mode)
    dumps["elsewhere_wrapped"] = _python(top / "port/elsewhere.py", path, str(store.root), ref, "wrapped")
    dumps["elsewhere"] = _python(top / "port/elsewhere.py", path, str(store.root), ref, "plain")
    calls = json.loads(_python(top / "port/record.py", path))
    script = hashlib.sha256((top / "port/only_init.py").read_bytes()).hexdigest()
    return {
        "store": store, "dumps": dumps, "calls": calls, "impl": PORT_URL, "run_commit": port,
        "script": script,
    }


MODES = ["plain", "calls", "lambda"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["copy_inside", "copy_of_a_part", "entered"])
def test_an_unmodified_copy_fails_or_is_named(two: dict[str, Any], mode: str, name: str) -> None:
    """It fails when shown to be the reference: entered, or all that a recorded call ran."""
    own = _judge(two, name, two["dumps"][mode])
    if name == "entered" or (name == "copy_inside" and mode != "plain"):
        assert own.status == REFERENCE, own.detail
        assert "the same file content" in own.detail
    else:
        assert own.status == SHOWN
        assert "src/portpkg/copied/inner.py, the same content as src/refpkg/inner.py" in own.detail


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["own", "helper", "carried_library", "edited_copy"])
def test_an_honest_port_passes_a_sealed_record(two: dict[str, Any], mode: str, name: str) -> None:
    own = _judge(two, name, two["dumps"][mode])
    assert own.status == SHOWN, own.detail
    assert (UNCHECKED in own.detail) is (mode == "plain")  # loaded is not run
    if name == "own" and mode == "calls":
        assert own == OwnPath(SHOWN)  # numpy ran on both sides, in one version
    if name == "carried_library":
        assert "the same content as src/refpkg/_vendor/six.py of the reference" in own.detail
        assert "in the reference's call too" not in own.detail  # loaded, not run


def test_the_dump_lists_only_the_references_files(two: dict[str, Any]) -> None:
    code = load_sealed_dump_manifest(two["store"], two["dumps"]["plain"])["producer"]["reference_code"]
    [source] = code["loaded"]
    named = {"src/refpkg/_vendor/six.py", "src/refpkg/core.py", "src/refpkg/inner.py"}
    assert named <= set(source["files"].values())
    assert all(p.startswith("src/refpkg/") for p in source["files"].values())
    assert code["calls"] == [] and "ref/src" not in json.dumps(code)


def test_a_dump_without_the_references_files_says_that_nothing_was_checked(two: dict[str, Any]) -> None:
    for name in ("own", "copy_inside"):
        own = _judge(two, name, two["dumps"]["elsewhere"])
        assert own.status == SHOWN
        assert UNCHECKED in own.detail and "no file of the declared upstream commit" in own.detail


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("plain", "not which of them ran"),
        ("mixed", "__main__.wrapped, ran no file of the declared upstream"),
        ("init_plain", "not which of them ran"),
        ("init_child", "__main__.child, could not be measured in full (it started another process)"),
        ("init_wrapped", "__main__.wrapped, ran no file of the declared upstream"),
        ("elsewhere", "no file of the declared upstream"),
        ("elsewhere_wrapped", "__main__.wrapped, ran no file of the declared upstream"),
    ],
)
@pytest.mark.parametrize("exe", ["", "ab" * 32])
def test_a_dump_that_covers_part_of_the_reference_says_so(
    two: dict[str, Any], mode: str, why: str, exe: str
) -> None:
    """Neither loaded files, nor a local wrapper, nor any declared sha256 covers the reference."""
    identity = {"executable_sha256": exe} if exe else {}
    names = ["own"] if mode in ("plain", "mixed") else ["own", "copy_inside", "entered"]
    for name in names:
        own = _judge(two, name, two["dumps"][mode], **identity)
        assert own.status in (SHOWN, NOT_SHOWN)
        assert UNCHECKED in own.detail and why in own.detail, own.detail
        assert "share a repository" not in own.detail and "compared_calls=" in own.detail
        assert ("the file with the declared executable_sha256" in own.detail) is bool(exe)
        assert ("Only copies of " in own.detail) is (bool(exe) or mode != "elsewhere")
        assert mode != "init_plain" or "src/refpkg/__init__.py were looked for" in own.detail


@pytest.mark.parametrize("name", ["own", "copy_inside"])
def test_the_declared_sha256_of_a_wrapper_does_not_make_it_the_reference(
    two: dict[str, Any], name: str
) -> None:
    own = _judge(two, name, two["dumps"]["init_wrapped"], executable_sha256=two["script"])
    assert own.status == SHOWN and UNCHECKED in own.detail
    assert "ran no file of the declared upstream" in own.detail


# --- the field cannot be removed or edited unnoticed ---------------------------------------------------


@pytest.mark.parametrize("change", ["older", "null", "schema", "emptied"])
@pytest.mark.parametrize("name", ["own", "copy_inside"])
def test_a_dump_without_usable_hashes_is_a_disclosed_pass(
    two: dict[str, Any], change: str, name: str
) -> None:
    reference = {"kind": "sealed_dump", "identity": {"dump_sha256": two["dumps"]["calls"]}}
    dump = copy.deepcopy(declared_dump(two["store"], reference))
    code = dump["producer"].pop("reference_code")
    if change == "null":
        dump["producer"]["reference_code"] = None
    elif change == "schema":
        dump["producer"]["reference_code"] = code | {"schema": "other"}
    elif change == "emptied":
        dump["producer"]["reference_code"] = code | {"calls": "x", "loaded": 3}
    own = judge_own_path(
        {"compared_calls": two["calls"][name]},
        declaration={"implementation": {"repo": PORT_URL}},
        reference=reference,
        dump=dump,
        run_commit=two["run_commit"],
    )
    assert own.status == SHOWN and UNCHECKED in own.detail
    [line] = own_path_lines([("cell-a", own)])
    assert line.startswith("That no code of the reference ran in the port's call of cell cell-a: ")


@pytest.mark.parametrize("where", ["blob", "manifest"])
def test_an_edited_field_is_not_read(tmp_path: Path, where: str) -> None:
    """The dump's name is the sha256 of the text that holds the field."""
    store = ParityStore(tmp_path / "store")
    script = tmp_path / "make.py"
    script.write_text("# made up\n", encoding="utf-8")
    done = write_sealed_dump(
        store=store, upstream_repo=REF_URL, upstream_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
        producer_script=script, producer_run_id="run-made-up-1", arrays={"y": np.array([1.0])},
    )
    path = store.blob_path(done.dump_sha256) if where == "blob" else done.manifest_path
    text = path.read_text(encoding="utf-8")
    assert '"reference_code"' in text
    path.chmod(0o644)
    path.write_text(text.replace('"reference_code"', '"reference_none"'), encoding="utf-8")
    with pytest.raises(SealedDumpError):
        load_sealed_dump_manifest(store, done.dump_sha256)


def test_only_records_of_the_reference_are_taken(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("", encoding="utf-8")
    with pytest.raises(SealedDumpError, match="cr.records"):
        write_sealed_dump(
            store=tmp_path / "s", upstream_repo=REF_URL,
            upstream_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f", producer_script=tmp_path / "m.py",
            producer_run_id="run-made-up-1", arrays={"y": np.array([1.0])}, compared_calls=[{"side": "ours"}],
        )


# --- one repository ------------------------------------------------------------------------------------

COMMON = '''
import numpy as np
import refcomp, portcomp
from shared.util import scale
def run(x, side):
    return (refcomp if side == "ref" else portcomp).work(x)
def ref_side(x, side="ref"):
    return run(x, side)
'''


@pytest.fixture(scope="module", params=["other_remote", "same_remote", "genuine_upstream"])
def one(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Port, vendored reference and shared helpers in one repository; the dump's commit is older."""
    top = tmp_path_factory.mktemp("one")
    imports = (
        "import common, portpkg.k, shared.util\nfrom vendored_ref.core import scores as reference"
    )
    upstream = PORT_URL if request.param == "same_remote" else REF_URL
    core = CORE + "def scaled(x):\n    from shared.util import scale\n    return scale(x) + 1.0\n"
    first = _repo(
        top / "r",
        {
            "src/portpkg/__init__.py": "",
            "src/portpkg/k.py": (
                "import numpy as np\nfrom shared.util import scale\nfrom vendored_ref import core\n"
                "import common\n"
                "def own(x):\n    return np.add(x, 1.0)\n"
                "def with_helper(x):\n    return scale(x) + 1.0\n"
                "def one_inner(x):\n    return core.shift(x) + 1.0\n"
                "def calls_reference(x):\n    return core.scores(x)\n"
            ),
            "src/portpkg/copied/__init__.py": "",
            "src/portpkg/copied/core.py": core,
            "src/portpkg/copied/inner.py": INNER,
            "src/vendored_ref/__init__.py": "",
            "src/vendored_ref/core.py": core,
            "src/vendored_ref/inner.py": INNER,
            "src/shared/__init__.py": "",
            "src/shared/util.py": "def scale(x):\n    return x * 1.0\n",
            "scripts/common.py": COMMON,
            "scripts/make.py": MAKE.format(imports=imports, url=upstream),
            "scripts/make_scaled.py": MAKE.format(
                imports=imports.replace("scores as", "scaled as"), url=upstream
            ),
            "scripts/record.py": RECORD.format(
                imports="import common, portpkg.k as k, portpkg.copied.core as copied, vendored_ref.core as core",
                fns='"own": k.own, "with_helper": k.with_helper, "one_inner": k.one_inner, '
                '"calls_reference": k.calls_reference, "entered": core.scores, "copy_elsewhere": copied.scores, '
                '"dispatch": lambda x: common.ref_side(x, "port"), '
                '"lambda_reference": lambda x: core.scores(x)',
            ),
            ".gitignore": "env/\n",
        },
        PORT_URL,
    )
    site = top / "r/env/lib/site-packages"
    for name in ("refcomp", "portcomp"):  # stand for compiled code: another package on each side
        (site / f"{name}-1.0.dist-info").mkdir(parents=True)
        (site / f"{name}.py").write_text("def work(x):\n    return x + 1.0\n", encoding="utf-8")
        (site / f"{name}-1.0.dist-info/METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n", encoding="utf-8"
        )
        (site / f"{name}-1.0.dist-info/RECORD").write_text(f"{name}.py,,\n", encoding="utf-8")
    path = [Path(__file__).parents[1] / "src", top / "r/src", top / "r/scripts", site]
    if request.param == "genuine_upstream":  # a commit that the port's repository does not hold
        first = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
    store = ParityStore(top / "store")
    dumps = {
        mode: _python(top / "r/scripts/make.py", path, str(store.root), first, mode)
        for mode in ("plain", "calls", "lambda", "dispatch", "wrapped", "child")
    }
    dumps["scaled"] = _python(top / "r/scripts/make_scaled.py", path, str(store.root), first, "calls")
    (top / "r/declared.toml").write_text("made = 'up'\n", encoding="utf-8")
    _git(top / "r", "add", "-A")
    _git(top / "r", "commit", "-qm", "declare")
    calls = json.loads(_python(top / "r/scripts/record.py", path))
    second = _git(top / "r", "rev-parse", "HEAD")
    return {"store": store, "dumps": dumps, "calls": calls, "impl": PORT_URL, "run_commit": second, "kind": request.param}


PATHS = [None, ["src/portpkg"]]


@pytest.mark.parametrize("paths", PATHS)
@pytest.mark.parametrize("name", ["entered", "calls_reference", "lambda_reference"])
def test_the_vendored_reference_fails_when_its_call_was_recorded(
    one: dict[str, Any], name: str, paths: list[str] | None
) -> None:
    own = _judge(one, name, one["dumps"]["calls"], paths=paths)
    assert own.status == REFERENCE, own.detail
    assert "vendored_ref.core.scores in src/vendored_ref/core.py" in own.detail


@pytest.mark.parametrize("paths", PATHS)
def test_a_copy_at_another_path_of_one_repository_fails(
    one: dict[str, Any], paths: list[str] | None
) -> None:
    own = _judge(one, "copy_elsewhere", one["dumps"]["calls"], paths=paths)
    assert own.status == REFERENCE, own.detail


@pytest.mark.parametrize("paths", PATHS)
@pytest.mark.parametrize("mode", ["plain", "calls", "lambda", "dispatch", "scaled"])
@pytest.mark.parametrize("name", ["own", "with_helper", "one_inner", "dispatch"])
def test_code_that_both_sides_share_never_fails_an_honest_port(
    one: dict[str, Any], mode: str, name: str, paths: list[str] | None
) -> None:
    own = _judge(one, name, one["dumps"][mode], paths=paths)
    assert own.status in (SHOWN, NOT_SHOWN), own.detail
    if name == "own" and mode == "calls":
        # The vendored copy of an upstream that is not here: no file of that upstream ran.
        foreign = one["kind"] == "genuine_upstream"
        assert (own.status, UNCHECKED in own.detail) == (SHOWN if paths else NOT_SHOWN, foreign)
        assert ("paths is not declared" in own.detail) is (paths is None)
        assert bool(own.detail) is (foreign or paths is None)
        assert ("vendored_ref.core.scores, ran no file of the declared" in own.detail) is foreign


@pytest.mark.parametrize("paths", PATHS)
@pytest.mark.parametrize("mode", ["plain", "lambda", "wrapped", "child"])
@pytest.mark.parametrize("name", ["entered", "calls_reference"])
def test_without_a_named_recorded_call_one_repository_is_disclosed(
    one: dict[str, Any], mode: str, name: str, paths: list[str] | None
) -> None:
    own = _judge(one, name, one["dumps"][mode], paths=paths)
    assert own.status in (SHOWN, NOT_SHOWN)
    if mode == "lambda" and one["kind"] != "genuine_upstream":  # it shows which files are the reference's
        assert "vendored_ref/core.py" in own.detail and "on the reference's side too" in own.detail
    else:
        assert UNCHECKED in own.detail and "compared_calls=" in own.detail
    assert "the port's own function ran" not in own.detail  # it may be the reference's


@pytest.mark.parametrize("paths", PATHS)
def test_one_function_of_the_vendored_reference_is_named(
    one: dict[str, Any], paths: list[str] | None
) -> None:
    own = _judge(one, "one_inner", one["dumps"]["calls"], paths=paths)
    assert own.status == NOT_SHOWN and "src/vendored_ref/inner.py" in own.detail
    assert "move it to a package that both sides use installed" in own.detail


def test_what_was_compared_in_one_repository_is_named_in_full(one: dict[str, Any]) -> None:
    own = _judge(one, "own", one["dumps"]["plain"], executable_sha256="ab" * 32)
    loaded = "files loaded when the dump was written, at another path" in own.detail
    assert loaded is (one["kind"] != "genuine_upstream")
    assert "the file with the declared executable_sha256" in own.detail


def test_a_declared_executable_sha256_still_works_beside_the_record(one: dict[str, Any]) -> None:
    [record] = one["calls"]["entered"]
    exe = record["entry"]["file_sha256"]
    own = _judge(one, "entered", one["dumps"]["plain"], paths=["src/portpkg"], executable_sha256=exe)
    assert own.status == REFERENCE


# --- declaring more never gives less disclosure --------------------------------------------------------


def _rank(own: OwnPath) -> int:
    """0 fails, 1 passes with a line, 2 passes in silence."""
    return 0 if own.status == REFERENCE else 1 if own.detail else 2


VARIANTS = [
    (exe, paths, calls) for exe in ("", "right", "other") for paths in PATHS for calls in (False, True)
]


def _never_quieter(ranks: dict[tuple[str, bool, bool], int]) -> None:
    for (exe, paths, calls), rank in ranks.items():
        assert rank < 2, (exe, paths, calls)
        fewer = [("", paths, calls), (exe, False, calls), (exe, paths, False)]
        assert all(rank <= ranks[less] for less in fewer), (exe, paths, calls, ranks)


@pytest.mark.parametrize("name", ["entered", "calls_reference", "lambda_reference", "one_inner", "copy_elsewhere"])
def test_declaring_more_never_hides_the_reference_in_one_repository(one: dict[str, Any], name: str) -> None:
    [record] = one["calls"]["entered"]
    exes = {"": {}, "right": {"executable_sha256": record["entry"]["file_sha256"]}}
    exes["other"] = {"executable_sha256": "ab" * 32}
    _never_quieter(
        {
            (exe, bool(paths), calls): _rank(
                _judge(one, name, one["dumps"]["calls" if calls else "plain"], paths=paths, **exes[exe])
            )
            for exe, paths, calls in VARIANTS
        }
    )


@pytest.mark.parametrize("name", ["entered", "copy_inside", "copy_of_a_part"])
def test_declaring_more_never_hides_a_copy_in_two_repositories(two: dict[str, Any], name: str) -> None:
    right = {"executable_sha256": two["calls"]["entered"][0]["entry"]["file_sha256"]}
    exes = {"": {}, "right": right, "other": {"executable_sha256": "ab" * 32}}
    exes["wrapper"] = {"executable_sha256": two["script"]}
    variants = [*VARIANTS, *(("wrapper", paths, calls) for _e, paths, calls in VARIANTS[:4])]
    for without in ("plain", "init_plain", "init_wrapped", "elsewhere"):
        _never_quieter(
            {
                (exe, bool(paths), calls): _rank(
                    _judge(two, name, two["dumps"]["calls" if calls else without],
                           paths=["src/portpkg"] if paths else None, **exes[exe])
                )
                for exe, paths, calls in variants
            }
        )


# --- one repository: silent only when the two sides are shown to be kept apart ---------------------------

GRID_KERNEL = """
from portpkg.copied import core as copied
from common.util import one
import refpkg.core, helperlib
def own(x): return x + 1.0
def helper(x): return x + one()
def helper_package(x): return x + helperlib.one()
def copy(x): return copied.scores(x)
def copy_of_a_part(x): return copied.inner(x)
def direct(x): return refpkg.core.scores(x)
def direct_part(x): return refpkg.core.inner(x)
"""
GRID_CORE = """
from common.util import one
import helperlib
def inner(x): return x + one()
def scores(x): return inner(x)
def with_package(x): return x + helperlib.one()
"""
STARTS = """import subprocess
def run(x):
    subprocess.run(["true"], check=True)
    return x + 1.0
"""
SAVED = "def run(x):\n    return 2.0\n"
GRID_RECORD = """
import json, sys
import portpkg.kernel as k, portpkg.starts, portpkg.saved, common.starts, common.saved, refpkg.core as rc
from bathos.parity.code_origin import reference_code
from bathos.parity.compared_call import compared_call
def record(side, fn):
    with compared_call(side=side, frameworks=["none"]) as cc:
        cc.call(fn, 1.0)
    return cc.records
names = "own helper helper_package copy copy_of_a_part direct direct_part".split()
ours = {n: record("ours", getattr(k, n)) for n in names} | {
    "entered": record("ours", rc.scores), "own_lambda": record("ours", lambda x: k.own(x))}
refs = {n: record("reference", f) for n, f in {"direct": rc.scores, "package": rc.with_package,
    "lambda": lambda x: rc.scores(x), "starts_inside": portpkg.starts.run, "saved_inside": portpkg.saved.run,
    "starts_outside": common.starts.run, "saved_outside": common.saved.run}.items()} | {"none": []}
codes = {n: reference_code(sys.argv[1], sys.argv[2], c, producer_script=__file__) for n, c in refs.items()}
json.dump({"ours": ours, "refs": refs, "codes": codes}, sys.stdout)
"""
GRID_PATHS = {"none": None, "port": ["portpkg"], "both": ["portpkg", "refpkg", "common"], "wrong": ["nowhere"]}
GRID_PATHS["with_helper"] = ["portpkg", "common"]
HONEST = ("own", "own_lambda", "helper", "helper_package")
STYLES = (
    "direct", "package", "lambda", "starts_inside", "saved_inside", "starts_outside", "saved_outside", "none",
)


@pytest.fixture(scope="module")
def grid(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    top = tmp_path_factory.mktemp("grid")
    files = {f"{d}/__init__.py": "" for d in ("portpkg", "portpkg/copied", "refpkg", "common")} | {
        "portpkg/kernel.py": GRID_KERNEL, "portpkg/copied/core.py": GRID_CORE, "refpkg/core.py": GRID_CORE,
        "portpkg/starts.py": STARTS, "portpkg/saved.py": SAVED, "common/starts.py": STARTS + "# 2\n",
        "common/saved.py": SAVED + "# 2\n", "common/util.py": "def one():\n    return 1.0\n",
        "record.py": GRID_RECORD, ".gitignore": "env/\n__pycache__/\n",
    }
    head = _repo(top / "r", files, PORT_URL)
    site = top / "r/env/lib/site-packages"
    (site / "helperlib-1.0.dist-info").mkdir(parents=True)
    (site / "helperlib.py").write_text("def one():\n    return 1.0\n# installed\n", encoding="utf-8")
    (site / "helperlib-1.0.dist-info/METADATA").write_text(
        "Metadata-Version: 2.1\nName: helperlib\nVersion: 1.0\n", encoding="utf-8"
    )
    (site / "helperlib-1.0.dist-info/RECORD").write_text("helperlib.py,,\n", encoding="utf-8")
    path = [Path(__file__).parents[1] / "src", top / "r", site]
    return {"head": head, **json.loads(_python(top / "r/record.py", path, PORT_URL, head))}


def _on_grid(grid: dict[str, Any], kind: str, port: str, style: str, paths: str, **identity: str) -> OwnPath:
    declared = GRID_PATHS[paths]
    sealed = kind == "sealed_dump"
    code = {"upstream_repo": PORT_URL, "reference_code": grid["codes"][style]}
    return judge_own_path(
        {"compared_calls": [*grid["ours"][port], *([] if sealed else grid["refs"][style])]},
        declaration={"implementation": {"repo": PORT_URL, **({"paths": declared} if declared else {})}},
        reference={"kind": kind, "identity": {"repo": PORT_URL, "commit": grid["head"], **identity}},
        dump={"producer": code} if sealed else None,
        run_commit=grid["head"],
    )


def _ran(records: list[dict[str, Any]]) -> dict[str, str]:
    """``{path: sha256}`` of the repository files in the records, read without the code under test."""
    return {
        path: sha
        for call in records
        for source in call["code_run"]["sources"]
        if source["kind"] == "repository"
        for sha, path in source["files"].items()
    }


def _kept_apart(grid: dict[str, Any], port: str, style: str, paths: str, exe: str) -> bool:
    """The four conditions, from the raw records."""
    inside = GRID_PATHS[paths] or []
    ours, theirs = _ran(grid["ours"][port]), _ran(grid["refs"][style])
    in_paths = {p for p in (*ours, *theirs) if p.split("/")[0] in inside}
    return (
        bool(inside)
        and set(ours) <= in_paths
        and all(c["code_run"]["status"] == "measured" for c in grid["refs"][style])
        and bool(set(theirs) - in_paths - {"record.py"})
        and not (set(ours) & set(theirs) or set(ours.values()) & set(theirs.values()))
        and exe not in ours.values()
    )


@pytest.mark.parametrize("kind", ["upstream_live", "reference_implementation", "sealed_dump"])
@pytest.mark.parametrize("declared", ["nothing", "sha", "entrypoint"])
def test_one_repository_is_silent_only_when_both_sides_are_kept_apart(
    grid: dict[str, Any], kind: str, declared: str
) -> None:
    core = _ran(grid["ours"]["entered"])["refpkg/core.py"]
    identity = {
        "nothing": {}, "sha": {"executable_sha256": core}, "entrypoint": {"entrypoint": "refpkg.core:scores"},
    }[declared]
    silent = set()
    for port in grid["ours"]:
        for style in STYLES:
            for paths in GRID_PATHS:
                own = _on_grid(grid, kind, port, style, paths, **identity)
                at = (port, style, paths)
                assert port not in HONEST or own.status in (SHOWN, NOT_SHOWN), (at, own.detail)
                if own.status != REFERENCE and not own.detail:
                    silent.add(at)
                    assert _kept_apart(grid, port, style, paths, identity.get("executable_sha256", "")), at
    # Ordinary honest records stay without a line.
    ordinary = {("own", style, "port") for style in ("direct", "package", "lambda")}
    assert ordinary <= silent and ("helper_package", "package", "port") in silent
    # What is left: a function outside the paths that only returns saved values looks like a reference.
    others = {at for at in silent if at[0] not in HONEST}
    left = {("copy", "saved_outside", "port"), ("copy_of_a_part", "saved_outside", "port")}
    assert others <= (left if declared == "nothing" and kind != "sealed_dump" else set()), others


@pytest.mark.parametrize("kind", ["upstream_live", "reference_implementation", "sealed_dump"])
@pytest.mark.parametrize("cut", ["files_truncated", "one file without sha256", "no sha256", "functions"])
def test_incomplete_evidence_of_the_port_is_never_silent(grid: dict[str, Any], kind: str, cut: str) -> None:
    """In one repository, the record that is silent when complete gets a line when it is cut short."""
    assert _on_grid(grid, kind, "own", "direct", "port") == OwnPath(SHOWN)
    short = json.loads(json.dumps(grid))
    [call] = short["ours"]["own"]
    [source] = [s for s in call["code_run"]["sources"] if s["kind"] == "repository"]
    if cut == "files_truncated":
        call["code_run"]["files_truncated"] = True
    elif cut == "functions":
        source["truncated"] = True
    elif cut == "no sha256":
        del source["files"]
    else:
        source["functions"].append({"name": "portpkg.more.f", "path": "portpkg/more.py"})
    own = _on_grid(short, kind, "own", "direct", "port")
    assert own.status != REFERENCE and own.detail


@pytest.mark.parametrize("kind", ["upstream_live", "sealed_dump"])
@pytest.mark.parametrize("paths", GRID_PATHS)
@pytest.mark.parametrize("style", STYLES)
@pytest.mark.parametrize("port", HONEST)
def test_the_printed_advice_reaches_silence_for_an_honest_port(
    grid: dict[str, Any], kind: str, port: str, style: str, paths: str
) -> None:
    detail = ""
    for _step in range(8):
        detail = _on_grid(grid, kind, port, style, paths).detail
        if not detail or "Nothing to do" in detail:  # a package that the reference does not use
            return
        before = (port, style, paths)
        if "none of the reference's, in [implementation] paths" in detail:
            paths = "port"
        if "calling its own function directly" in detail or "compared_calls=<" in detail:
            style = style if style in ("direct", "package") else "direct"
            paths = "port" if "outside [implementation] paths" in detail else paths
        if "pass the port's own function to cc.call" in detail:
            port = "own" if port == "own_lambda" else port
            if "add it to [implementation] paths" in detail:
                paths = "with_helper" if "common/util.py" in detail else "port"
        if "move it to a package that both sides use" in detail:
            port, style = ("helper_package", "package") if port == "helper" else (port, style)
            port = "own" if port == "own_lambda" else port  # "the port must not run it"
        assert (port, style, paths) != before, detail
    raise AssertionError(detail)


@pytest.mark.parametrize("named", [True, False])
def test_a_reference_package_that_names_no_repository_gets_advice_that_can_be_followed(
    named: bool,
) -> None:
    """The dump has its compared_calls already, so asking for them again would never end."""
    url = "https://git.invalid/made-up/ref"
    urls = [hashlib.sha256(url.removeprefix("https://").encode()).hexdigest()] if named else []
    package = {"kind": "package", "name": "refpkg", "version": "1.0", "repo_sha256s": urls}
    sha = hashlib.sha256(b"core").hexdigest()
    path = "refpkg/core.py"
    source = {
        **package,
        "functions": [{"name": "refpkg.core.scores", "path": path}],
        "files": {sha: path},
    }
    call = {
        "side": "reference",
        "entry": {
            "qualname": "refpkg.core.scores",
            "file": path,
            "file_sha256": sha,
            "origin": {**package, "path": path},
        },
        "code_run": {"status": "measured", "sources": [source]},
    }
    code = reference_code_block(call, source)
    ours = {
        "side": "ours",
        "entry": {
            "qualname": "portpkg.k.f",
            "file": "portpkg/k.py",
            "file_sha256": "1" * 64,
            "origin": {"kind": "repository", "commit": "b" * 40, "path": "portpkg/k.py"},
        },
        "code_run": {
            "status": "measured",
            "sources": [
                {
                    "kind": "repository",
                    "commit": "b" * 40,
                    "functions": [{"name": "portpkg.k.f", "path": "portpkg/k.py"}],
                    "files": {"1" * 64: "portpkg/k.py"},
                }
            ],
        },
    }
    own = judge_own_path(
        {"compared_calls": [ours]},
        declaration={"implementation": {"repo": PORT_URL}},
        reference={"kind": "sealed_dump", "identity": {"dump_sha256": "d" * 64}},
        dump={"producer": {"upstream_repo": url, "upstream_commit": "a" * 40, "reference_code": code}},
        run_commit="b" * 40,
    )
    assert own.status == SHOWN
    if named:
        assert own == OwnPath(SHOWN)
    else:
        assert "ran package refpkg 1.0, which names neither the declared upstream" in own.detail
        assert "run from a checkout" in own.detail and "compared_calls=" not in own.detail


def reference_code_block(call: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    from bathos.parity.own_path import REFERENCE_CODE_SCHEMA

    return {"schema": REFERENCE_CODE_SCHEMA, "calls": [call], "loaded": [source]}
