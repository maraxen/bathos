"""A compiled function is traced to its module's file, not to the source name it was built from."""

from __future__ import annotations

import hashlib
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.compared_call import compared_call
from tests.test_parity_own_path_s211 import PORT_URL, _repo


def _text(source: str) -> Callable[..., Any]:
    """The function that *source* defines. It has no file, so it adds nothing to what is measured."""
    made: dict[str, Any] = {"np": np}
    exec(source, made)  # noqa: S102
    return made["f"]


class Compiled:
    """Like a Cython function: not a Python function, with a ``__code__`` that names its source."""

    def __init__(self, source: str, module: str, namespace: dict[str, Any]) -> None:
        plain: dict[str, Any] = {}
        exec(compile("def fast(x):\n    return x\n", source, "exec"), plain)  # noqa: S102
        self.__code__ = plain["fast"].__code__
        self.__globals__ = namespace
        self.__module__ = module
        self.__name__ = self.__qualname__ = "fast"

    __call__ = _text("def f(self, x): return x")


def _record(fn: Callable[..., Any], *args: Any) -> dict[str, Any]:
    with compared_call(side="reference", frameworks=["none"]) as cc:
        cc.call(fn, *args)
    return cc.records[0]


def _run(record: dict[str, Any]) -> dict[str, Any]:
    return record["code_run"]


DRAW = "def f(n): return np.random.default_rng(0).normal(size=n)"
OLD_DRAW = "def f(n): return np.random.RandomState(0).permutation(n)"
GLOBAL_DRAW = "def f(n): return np.random.normal(size=n)"


@pytest.mark.parametrize("draw", [DRAW, OLD_DRAW, GLOBAL_DRAW])
def test_numpy_random_is_from_the_installed_numpy(draw: str) -> None:
    run = _run(_record(_text(draw), 3))
    assert run["status"] == "measured", run
    numpy = [s for s in run["sources"] if s.get("name") == "numpy"]
    assert numpy and numpy[0]["version"] == np.__version__
    assert any(p.startswith("numpy/random/") for p in numpy[0]["files"].values())


SEEDED = "def f(n): np.random.seed(0); return np.random.normal(size=n)"


@pytest.mark.parametrize("side", ["reference", "ours"])
@pytest.mark.parametrize("draw", [DRAW, OLD_DRAW, SEEDED])
def test_numpy_random_on_either_side(side: str, draw: str) -> None:
    with compared_call(side=side, frameworks=["none"]) as cc:
        cc.call(_text(draw), 3)
    assert _run(cc.records[0])["status"] == "measured", cc.records[0]


def test_a_generator_that_is_an_argument() -> None:
    rng = np.random.default_rng(0)
    run = _run(_record(_text("def f(rng, n): return rng.normal(size=n)"), rng, 3))
    assert run["status"] == "measured", run


@pytest.mark.parametrize(
    ("package", "source"),
    [
        ("pyarrow", "import pyarrow\ndef f(x): return pyarrow.array(x).to_numpy()"),
        ("PyYAML", "from yaml import _yaml\ndef f(x): return _yaml.get_version()"),
        ("scipy", "from scipy.stats import _stats\ndef f(x): return _stats.von_mises_cdf(1.0, x)"),
        ("scipy", "from scipy import ndimage\ndef f(x): return ndimage.label(x)"),
    ],
)
def test_other_cython_packages(package: str, source: str) -> None:
    pytest.importorskip({"PyYAML": "yaml"}.get(package, package))
    run = _run(_record(_text(source), np.array([1.0, 2.0])))
    assert run["status"] == "measured", run
    named = {str(s.get("name")).lower() for s in run["sources"]}
    assert package.lower() in named, run


def test_a_compiled_entry_has_its_package_as_origin() -> None:
    record = _record(np.random.default_rng, 0)
    assert record["entry"]["origin"]["name"] == "numpy"
    assert len(record["entry"]["file_sha256"]) == 64
    assert _run(record)["status"] == "measured"


def test_a_file_of_that_name_in_the_current_directory_is_not_taken_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _repo(tmp_path / "r", {"numpy/random/_generator.pyx": "# another file\n"}, PORT_URL)
    monkeypatch.chdir(tmp_path / "r")
    run = _run(_record(_text(DRAW), 3))
    assert run["status"] == "measured"
    assert not [
        s for s in run["sources"] if s.get("commit") == head and "random" in str(s["files"])
    ]


@pytest.fixture
def built(tmp_path: Path) -> dict[str, Any]:
    """A repository with an extension that was built in place; git does not track the built file."""
    files = {
        "src/pkg/__init__.py": "",
        "src/pkg/_fast.pyx": "def fast(x): return x\n",
        ".gitignore": "*.so\n",
    }
    head = _repo(tmp_path / "r", files, PORT_URL)
    made = tmp_path / "r/src/pkg/_fast.cpython-313-x86_64-linux-gnu.so"
    made.write_bytes(b"made up")
    return {"root": tmp_path / "r", "head": head, "so": made}


@pytest.mark.parametrize("named", ["src/pkg/_fast.pyx", "pkg/_fast.pyx", "_fast.pyx"])
def test_an_extension_built_in_place_is_of_its_repository(
    built: dict[str, Any], named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # the module is not in sys.modules either
    record = _record(Compiled(named, "pkg._fast", {"__file__": str(built["so"])}), 1.0)
    run = _run(record)
    assert run["status"] == "measured", run
    origin = record["entry"]["origin"]
    assert (origin["commit"], origin["path"]) == (built["head"], "src/pkg/_fast.pyx")
    [source] = [s for s in run["sources"] if s.get("commit") == built["head"]]
    assert source["functions"] == [{"name": "pkg._fast.fast", "path": "src/pkg/_fast.pyx"}]
    assert record["entry"]["qualname"] == "pkg._fast.fast"


def test_an_extension_without_a_tracked_source_stays_a_limit(
    built: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    run = _run(_record(Compiled("pkg/other.pyx", "pkg.other", {"__file__": str(built["so"])}), 1.0))
    assert run["limits"] == ["it ran pkg.other.fast, from no repository or installed package"]


def test_the_module_table_is_asked_when_the_function_names_no_file(
    built: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    module = types.ModuleType("made_up_fast")
    module.__file__ = str(built["so"])
    monkeypatch.setitem(sys.modules, "made_up_fast", module)
    assert _run(_record(Compiled("pkg/_fast.pyx", "made_up_fast", {}), 1.0))["status"] == "measured"


def test_a_function_from_nowhere_stays_a_limit(
    built: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when the current directory holds a tracked file of the name it was built from."""
    monkeypatch.chdir(built["root"] / "src")
    record = _record(Compiled("pkg/_fast.pyx", "not_loaded", {}), 1.0)
    assert _run(record)["limits"] == [
        "it ran not_loaded.fast, from no repository or installed package"
    ]
    assert "origin" not in record["entry"] or record["entry"]["origin"]["kind"] == "unknown"


def _hashes(source: dict[str, Any]) -> dict[str, list[str]]:
    return source["compiled"]


def test_source_and_built_file_are_both_kept(built: dict[str, Any]) -> None:
    record = _record(Compiled("pkg/_fast.pyx", "pkg._fast", {"__file__": str(built["so"])}), 1.0)
    [source] = [s for s in _run(record)["sources"] if s.get("commit") == built["head"]]
    pyx = hashlib.sha256((built["root"] / "src/pkg/_fast.pyx").read_bytes()).hexdigest()
    assert _hashes(source) == {pyx: [hashlib.sha256(b"made up").hexdigest()]}
    assert source["files"] == {pyx: "src/pkg/_fast.pyx"}


@pytest.mark.parametrize("ships", [True, False])
def test_an_installed_extension(tmp_path: Path, ships: bool) -> None:
    """Its source is known only when the package ships it."""
    site = tmp_path / "site-packages"
    (site / "pkg").mkdir(parents=True)
    (site / "pkg-1.0.dist-info").mkdir()
    (site / "pkg-1.0.dist-info/METADATA").write_text(
        "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
    )
    (site / "pkg-1.0.dist-info/RECORD").write_text("pkg/_fast.so,,\npkg/_fast.pyx,,\n")
    (site / "pkg/_fast.so").write_bytes(b"made up")
    if ships:
        (site / "pkg/_fast.pyx").write_text("def fast(x): return x\n")
    record = _record(
        Compiled("pkg/_fast.pyx", "pkg._fast", {"__file__": str(site / "pkg/_fast.so")}), 1.0
    )
    [source] = [s for s in _run(record)["sources"] if s.get("name") == "pkg"]
    so = hashlib.sha256(b"made up").hexdigest()
    if ships:
        assert list(_hashes(source).values()) == [[so]]
    else:
        assert _hashes(source) == {so: []}
