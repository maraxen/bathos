"""The port's counted call must run the port's code: identity, disclosure, measured input shapes."""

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

import bathos.parity.grader as grader
from bathos.cli_cyclopts import app
from bathos.errors import ParityVerifyError
from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import load_cell_evidence_for_record, write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_checks import evaluate_g24_witness
from bathos.parity.grader_registry import check_cell_tier_bounds
from bathos.parity.ingest import ingest_parity_bundle
from bathos.parity.own_path import (
    CONTROL,
    DECLARED,
    MIXED_READ,
    NOT_APPLICABLE,
    NOT_SHOWN,
    OTHER_WEIGHTS,
    REFERENCE,
    SHOWN,
    OwnPath,
    judge_own_path,
    judge_weights,
    own_path_lines,
    stored_cell_notes,
)
from bathos.parity.sealed_dump import declared_dump, load_sealed_dump_arrays
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from bathos.registry.models import AxisBounds, AxisEntry, ReferenceSurface, RegistrySnapshot
from tests._cyclopts_runner import CyclopticRunner
from tests.test_parity_wp32 import (
    _default_judgements,
    _make_control_declaration,
    _seed_registry_and_nc,
    _setup_store,
    _write_judgements_jsonl,
)

REF_URL = "https://git.invalid/made-up/refpkg.git"
PORT_URL = "https://git.invalid/made-up/portpkg"

REF_CORE = """
import functools
def scores(x):
    return x + 1.0
def entry(*, inputs, knobs):
    return {"scores": [2.0 * v for v in inputs["vec"]]}
class Model:
    def run(self, x):
        return x + 1.0
cached = functools.lru_cache(scores)
"""
PORT_KERNEL = """
import functools, subprocess, threading
import numpy as np
import helperlib
def scores(x):
    return float(np.add(x, 1.0))
def entry(*, inputs, knobs):
    return {"scores": [v + v for v in inputs["vec"]]}
def with_helper(x):
    return helperlib.add(x, 1.0)
def local_import(x):
    import refpkg
    return refpkg.scores(x)
def through_cache(x):
    import refpkg.core
    return refpkg.core.cached(x)
def imports_only(x):
    import refpkg.constants
    return x + refpkg.constants.ONE
def child(x):
    subprocess.run(["true"], check=True)
    return x + 1.0
def threaded(x):
    t = threading.Thread(target=lambda: None); t.start(); t.join()
    return x + 1.0
def logged(fn):
    @functools.wraps(fn)
    def inner(*a, **k):
        return fn(*a, **k)
    return inner
decorated = logged(scores)
class Model:
    def run(self, x):
        return x + 1.0
"""
COMMAND = """
import json, sys
vec = json.load(sys.stdin)["inputs"]["vec"]
json.dump({"scores": [2.0 * v for v in vec]}, sys.stdout)
"""
RECORDER = """
import functools, json, sys
import refpkg, refpkg.core, portpkg.kernel as k, portpkg.refpkg_like as like, wheelref
from bathos.parity.compared_call import compared_call
refpkg.core.cached(1.0)  # already computed, so a call of it runs no Python function
OURS = {
    "own": k.scores, "helper": k.with_helper, "similar": like.scores, "imports": k.imports_only,
    "partial": functools.partial(k.scores), "method": k.Model().run, "decorated": k.decorated,
    "lambda": lambda x: k.scores(x),
    "reference": refpkg.scores, "ref_partial": functools.partial(refpkg.scores),
    "ref_method": refpkg.core.Model().run, "ref_lambda": lambda x: refpkg.scores(x),
    "ref_wrapped": k.logged(refpkg.scores), "local_import": k.local_import,
    "through_cache": k.through_cache, "wheel": wheelref.scores,
    "child": k.child, "threaded": k.threaded,
}
out = {}
for name, fn in OURS.items():
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(fn, 1.0)
    out[name] = cc.records
with compared_call(side="reference", frameworks=["none"]) as cc:
    cc.call(refpkg.scores, 1.0)
out["@reference"] = cc.records
json.dump(out, sys.stdout)
"""


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    who = ["-c", "user.name=t", "-c", "user.email=t@invalid"]
    done = subprocess.run(
        ["git", "-C", str(root), *who, *args], check=True, capture_output=True, text=True, env=env
    )
    return done.stdout.strip()


def _repo(root: Path, files: dict[str, str], url: str = "") -> str:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    if url:
        _git(root, "remote", "add", "origin", url)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "files")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    top = tmp_path_factory.mktemp("own_path")
    ref_commit = _repo(
        top / "ref",
        {
            "src/refpkg/__init__.py": "from refpkg.core import scores\n",
            "src/refpkg/core.py": REF_CORE,
            "src/refpkg/constants.py": "ONE = 1.0\n",
            "src/refpkg/main.py": COMMAND,
            "tools/run_ref.py": COMMAND,
        },
    )
    port_commit = _repo(
        top / "port",
        {
            "src/portpkg/__init__.py": "",
            "src/portpkg/kernel.py": PORT_KERNEL,
            "src/portpkg/refpkg_like.py": "def scores(x):\n    return x + 1.0\n",
            "record.py": RECORDER,
            "tools/run_port.py": COMMAND,
            ".gitignore": "env/\n__pycache__/\n",
        },
        PORT_URL,
    )
    # An environment inside the port's checkout: the packages there are not the port.
    site = top / "port/env/lib/site-packages"
    for name, module, body, url in (
        ("Ref-Wheel", "wheelref", "def scores(x):\n    return x + 1.0\n", REF_URL),
        ("helper-lib", "helperlib", "def add(a, b):\n    return a + b\n", "https://git.invalid/h/h"),
    ):
        (site / module).mkdir(parents=True)
        (site / module / "__init__.py").write_text(body, encoding="utf-8")
        info = site / f"{module}-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\nProject-URL: Source, {url}\n",
            encoding="utf-8",
        )
        (info / "RECORD").write_text(f"{module}/__init__.py,,\n", encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(str(p) for p in (top / "ref/src", top / "port/src", site)),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    done = subprocess.run(
        [sys.executable, str(top / "port/record.py")], capture_output=True, text=True, env=env
    )
    assert done.returncode == 0, done.stderr
    return {
        "top": top,
        "calls": json.loads(done.stdout),
        "ref_commit": ref_commit,
        "port_commit": port_commit,
    }


def _reference(world: dict[str, Any], kind: str) -> dict[str, Any]:
    commit = world["ref_commit"]
    identity = {
        "sealed_dump": {"dump_sha256": "d" * 64, "upstream_commit": commit},
        "upstream_live": {"repo": REF_URL, "commit": commit},
        "reference_implementation": {
            "repo": REF_URL,
            "commit": commit,
            "entrypoint": "refpkg.core:scores",
        },
        "chained_record": {"repo": REF_URL, "commit": commit},
    }[kind]
    return {"id": "ref", "kind": kind, "identity": identity}


def _judge(
    world: dict[str, Any],
    name: str,
    kind: str = "reference_implementation",
    *,
    witness: dict[str, Any] | None = None,
    parity: dict[str, Any] | None = None,
) -> tuple[OwnPath, bool]:
    manifest: dict[str, Any] = {
        "compared_calls": [*world["calls"][name], *world["calls"]["@reference"]],
        "witnesses": {"g24_dispatch": witness} if witness else {},
    }
    if kind == "sealed_dump":
        manifest["compared_calls"] = world["calls"][name]
    own = judge_own_path(
        manifest,
        declaration={"implementation": {"repo": PORT_URL}, "parity": parity or {}},
        reference=_reference(world, kind),
        dump={"producer": {"upstream_repo": REF_URL}},
        run_commit=world["port_commit"],
    )
    return own, evaluate_g24_witness(manifest, ref_kind=kind, own_path=own)[0]


KINDS = ("sealed_dump", "upstream_live", "reference_implementation", "chained_record")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "name",
    ["reference", "ref_partial", "ref_method", "ref_lambda", "ref_wrapped", "local_import",
     "through_cache"],
)
def test_the_references_own_code_never_passes_as_the_port(
    world: dict[str, Any], kind: str, name: str
) -> None:
    passed = {"dispatch_count": 1, "delegated_to_reference": False, "passed": True}
    own, ok = _judge(world, name, kind, witness=passed)
    assert (own.status, ok) == (REFERENCE, False)
    assert "refpkg.core." in own.detail and "src/refpkg/core.py" in own.detail
    assert "Record a call of the port's own function" in own.detail


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "name",
    ["own", "helper", "similar", "imports", "partial", "method", "decorated", "lambda"],
)
def test_the_ports_own_code_is_shown_without_a_witness(
    world: dict[str, Any], kind: str, name: str
) -> None:
    own, ok = _judge(world, name, kind)
    assert (own.status, ok) == (SHOWN, True), world["calls"][name]
    # A library that did not run in a recorded call of the reference is named, and nothing more.
    named = {"similar": "", "method": "", "imports": "", "helper": "package helper-lib 1.0"}
    assert named.get(name, "package numpy") in own.detail
    old_dump = "could not be checked: the sealed dump does not record" in own.detail
    assert old_dump is (kind == "sealed_dump")
    assert bool(own.detail) is (bool(named.get(name, "numpy")) or old_dump)


@pytest.mark.parametrize("name", ["child", "threaded", "wheel"])
def test_what_cannot_be_told_is_disclosed_and_never_fails(
    world: dict[str, Any], name: str
) -> None:
    for kind in KINDS:
        own, ok = _judge(world, name, kind)
        assert (own.status, ok) == (NOT_SHOWN, True)
    step = {
        "child": "Call the port's function directly",
        "threaded": "Run the port in one thread",
        "wheel": "Run the port from its own checkout",
    }[name]
    assert step in own.detail
    assert "Record the port's call with compared_call" not in own.detail  # that was done
    [line] = own_path_lines([("cell-a", own), ("cell-b", own)])
    assert line.startswith("That the port ran its own code in cells cell-a, cell-b: ")


def test_a_hand_written_witness_is_disclosed_as_declared(world: dict[str, Any]) -> None:
    witness = {"dispatch_count": 1, "delegated_to_reference": False, "passed": True}
    own, ok = _judge(world, "child", witness=witness)
    assert (own.status, ok) == (DECLARED, True)
    assert "declared by the user, not measured" in own.detail


def test_a_control_record_may_compare_the_reference_with_itself(world: dict[str, Any]) -> None:
    own, ok = _judge(world, "reference", parity={"control": True})
    assert (own.status, ok) == (CONTROL, True)


def test_a_reference_that_is_not_code_needs_no_own_path(world: dict[str, Any]) -> None:
    manifest = {"compared_calls": world["calls"]["own"]}
    own = judge_own_path(manifest, declaration={}, reference={"kind": "published_values"})
    assert own.status == NOT_APPLICABLE


def _call(name: str, path: str, commit: str, **origin: Any) -> dict[str, Any]:
    source = {"kind": "repository", "commit": commit, **origin}
    return {
        "side": "ours",
        "entry": {"qualname": name, "file": path, "origin": {**source, "path": path}},
        "code_run": {
            "status": "measured",
            "sources": [{**source, "functions": [{"name": name, "path": path}]}],
        },
    }


@pytest.mark.parametrize(
    ("name", "path", "status"),
    [
        ("pkg.port:f", "pkg/port.py", SHOWN),
        ("pkg.ref:f", "pkg/ref.py", REFERENCE),
        ("pkg.util:f", "pkg/util.py", NOT_SHOWN),
    ],
)
def test_a_port_in_the_references_repository(name: str, path: str, status: str) -> None:
    identity = {"repo": REF_URL, "commit": "a" * 40, "entrypoint": "pkg.ref:f"}
    reference_call = {**_call("pkg.ref:f", "pkg/ref.py", "a" * 40), "side": "reference"}
    own = judge_own_path(
        {"compared_calls": [_call(name, path, "a" * 40), reference_call]},
        declaration={"implementation": {"repo": REF_URL, "paths": ["pkg/port.py"]}},
        reference={"kind": "reference_implementation", "identity": identity},
        run_commit="a" * 40,
    )
    assert own.status == status


def test_a_newer_commit_of_the_same_repository_is_not_the_prior_version() -> None:
    reference_call = {**_call("pkg.f", "pkg.py", "a" * 40), "side": "reference"}
    own = judge_own_path(
        {"compared_calls": [_call("pkg.f", "pkg.py", "b" * 40), reference_call]},
        declaration={"implementation": {"repo": REF_URL}},
        reference={"kind": "own_prior_version", "identity": {"repo": REF_URL, "commit": "a" * 40}},
        run_commit="b" * 40,
    )
    assert own == OwnPath(SHOWN)


def test_a_missing_git_leaves_the_wrapped_call_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.parity import code_origin
    from bathos.parity.compared_call import compared_call

    monkeypatch.setenv("PATH", "")
    code_origin._repository.cache_clear()
    code_origin._origin_in_state.cache_clear()
    with compared_call(side="ours", frameworks=["none"]) as cc:
        assert cc.call(type, 1) is int
        assert cc.call(lambda x: x, 2) == 2
    assert cc.records[1]["entry"]["origin"] == {"kind": "unknown"}
    code_origin._repository.cache_clear()
    code_origin._origin_in_state.cache_clear()


# --- parity-run, ingest, grade, history ---------------------------------------------------------


def _adapter(
    path: Path,
    world: dict[str, Any],
    target: str,
    commit: str,
    io_extra: str = "",
    command: list[str] | None = None,
) -> Path:
    kind = "cli" if command else "python_callable"
    what = f"argv = {json.dumps(command)}" if command else f'callable = "{target}"'
    if command:
        io_extra = f'input_mode = "json_stdin"\n{io_extra}'
    top = world["top"]
    site = top / "port/env/lib/site-packages"
    pythonpath = os.pathsep.join(str(p) for p in (top / "ref/src", top / "port/src", site))
    path.write_text(
        f'[adapter]\nkind = "{kind}"\ninstrumentation = "black_box"\n[target]\n'
        f'name = "t"\n{what}\ncommit = "{commit}"\ndeterminism_reruns = 2\n'
        f'[io]\noutput_format = "json"\n{io_extra}\n[knobs]\nprecision = "--precision"\n'
        f'[env]\nversion_cmd = ["{sys.executable}", "--version"]\n[env.env]\n'
        f'PYTHONPATH = "{pythonpath}"\n',
        encoding="utf-8",
    )
    return path


def _graded(
    tmp_path: Path,
    world: dict[str, Any],
    *,
    target: str = "portpkg.kernel:entry",
    tier: str = "toy",
    bounds: dict[str, tuple[int, int]] | None = None,
    io_extra: str = "",
    command: list[str] | None = None,
    old_runner: bool = False,
    declare: dict[str, dict[str, Any]] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    from bathos_parity_runner import _unit_worker, bundle

    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    store = _setup_store(tmp_path)
    decl = _make_control_declaration(record_id="own-path", control=False)
    decl["parity"]["badge_min_tier"] = tier
    decl["cell_plan"][0]["data_tier"] = tier
    decl["assumption"] = [
        {
            "id": "same-inputs",
            "text": "Both sides get the same inputs",
            "load_bearing": False,
            "status": "probed",
            "evidence": "tests/x.py:1",
        }
    ]
    decl["implementation"] |= {"repo": PORT_URL, "paths": ["src/portpkg/kernel.py"]}
    decl["reference"][0]["identity"] |= {
        "commit": world["ref_commit"],
        "repo": REF_URL,
        "entrypoint": "refpkg.core:entry",
    }
    for name, extra in (declare or {}).items():
        decl[name] |= extra
    real_build = RegistrySnapshot.build
    if bounds is not None:
        axis = AxisEntry(
            name="input",
            kind="custom",
            values=("sample_a",),
            tier="production_shape",
            bounds=AxisBounds(shapes=bounds),
        )
        monkeypatch.setattr(
            RegistrySnapshot,
            "build",
            lambda _s, _a, _x: real_build(
                ReferenceSurface(commits={"model": world["ref_commit"]}, knobs=()), (), (axis,)
            ),
        )
    _seed_registry_and_nc(store, decl, tmp_path / "cat")
    if old_runner:
        monkeypatch.setattr(bundle, "RUNNER_VERSION", "0.1.0")
        monkeypatch.setattr(_unit_worker, "entry_origin", lambda *_a, **_k: None)
    run = bundle.run_standalone_bundle(
        declaration=decl,
        adapter=_adapter(tmp_path / "ours.toml", world, target, world["port_commit"], io_extra, command),
        reference_adapter=_adapter(tmp_path / "ref.toml", world, "refpkg.core:entry", world["ref_commit"]),
        out_dir=tmp_path / "out",
        judgements_path=_write_judgements_jsonl(tmp_path / "j.jsonl", _default_judgements()),
        base_dir=tmp_path,
    )
    ingested = ingest_parity_bundle(run.bundle_dir, parity_store=store.root)
    made = {"store": store, "decl": ingested["declaration_path"], "cat": tmp_path / "cat"}
    out = store.root / "results" / "own-path.json"
    return made | {"out": out, "result": _grade(made, out)}


def _grade(made: dict[str, Any], out: Path, *, verify: bool = False) -> dict[str, Any]:
    return grade_parity_record(
        made["decl"],
        parity_store=made["store"].root,
        catalog_dir=made["cat"],
        output_path=out,
        verify=verify,
    ).result


def _lines(result: dict[str, Any]) -> list[str]:
    return result["what_this_run_can_and_cannot_establish"]["cannot_establish"]


def test_parity_run_of_the_port_passes_and_says_what_was_not_measured(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _graded(tmp_path, world, monkeypatch=monkeypatch)
    [cell] = made["result"]["cells"]
    assert cell["verdict"] == "pass", cell["flags"]
    [line] = [x for x in _lines(made["result"]) if "ran its own code" in x]
    assert "parity-run starts the port as a separate program" in line
    evidence = load_cell_evidence_for_record(made["store"], "own-path")
    [stored] = evidence if isinstance(evidence, list) else list(evidence.values())
    stored = stored[0] if isinstance(stored, list) else stored
    assert "g24_dispatch" not in stored["witnesses"]
    assert {c["code_run"]["status"] for c in stored["compared_calls"]} == {"not_measured"}
    assert stored["input_shapes"] == {"vec.0": 3}
    _grade(made, made["out"], verify=True)

    shown = CyclopticRunner().invoke(
        app,
        ["parity", "history", "--parity-store", str(made["store"].root)]
    )
    assert shown.exit_code == 0, shown.output
    assert f"cannot establish: {line}" in shown.output


def test_parity_run_of_the_reference_as_the_port_fails(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _graded(tmp_path, world, target="refpkg.core:entry", monkeypatch=monkeypatch)
    [cell] = made["result"]["cells"]
    assert (cell["verdict"], cell["flags"]) == ("fail", ["own_path_not_shown"])
    assert any("refpkg.core:entry" in x and "reference's own code" in x for x in _lines(made["result"]))


@pytest.mark.parametrize("old_runner", [False, True])
def test_a_production_shape_bundle_gets_its_shapes_from_the_bundled_inputs(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, old_runner: bool
) -> None:
    made = _graded(
        tmp_path,
        world,
        tier="production_shape",
        bounds={"items": (3, 3)},
        old_runner=old_runner,
        monkeypatch=monkeypatch,
    )
    [cell] = made["result"]["cells"]
    assert cell["verdict"] == "pass", cell["flags"]
    assert any("matched by length alone (items = vec.0)" in x for x in _lines(made["result"]))


def test_a_length_outside_the_bounds_fails_and_says_how_to_go_on(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _graded(
        tmp_path,
        world,
        tier="production_shape",
        bounds={"items": (16, 32)},
        io_extra='input_dims = { items = "vec.0" }',
        monkeypatch=monkeypatch,
    )
    [cell] = made["result"]["cells"]
    assert (cell["verdict"], cell["flags"]) == ("fail", ["tier_shortfall"])
    [line] = [x for x in _lines(made["result"]) if "at production shape" in x]
    assert "input_shapes['items']=3 outside bounds [16, 32]" in line and "[io.input_dims]" in line


@pytest.mark.parametrize(
    ("bounds", "shapes", "fits"),
    [
        ({"items": (16, 16), "classes": (12, 12)}, {"x.0": 16, "x.1": 12, "w.0": 12}, True),
        ({"items": (1, 64), "classes": (12, 12)}, {"x.0": 16, "x.1": 12}, False),  # two choices
        ({"residues": (128, 1024)}, {"x.0": 4, "x.1": 512}, False),  # an axis nobody names
        ({"items": (10, 20)}, {"x.0": 16, "y.0": 12}, False),  # two lengths for one name
        ({"items": (1, 64)}, {"items": 80, "x.0": 16}, False),  # a given name is not replaced
    ],
)
def test_axes_get_names_by_length_only_when_one_choice_is_left(
    bounds: dict[str, tuple[int, int]], shapes: dict[str, int], fits: bool
) -> None:
    axis = AxisEntry(
        name="input", kind="custom", values=("a",), tier="production_shape",
        bounds=AxisBounds(shapes=bounds),
    )
    snapshot = RegistrySnapshot.build(
        ReferenceSurface(commits={"model": "a" * 40}, knobs=()), (), (axis,)
    )
    notes: list[str] = []
    verdict, _ = check_cell_tier_bounds(
        {"data_tier": "production_shape", "axis_value": {"input": "a"}},
        [{"input_shapes": shapes, "adapter": {"name": "bathos-parity-runner"}}],
        snapshot,
        notes_out=notes,
        cell_id="c",
    )
    assert (verdict is None) is fits
    assert len(notes) == 1


@pytest.mark.parametrize(
    ("target", "refused"), [("portpkg.kernel:entry", False), ("refpkg.core:entry", True)]
)
def test_a_result_from_before_the_rule_verifies_or_is_refused_by_name(
    tmp_path: Path,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    refused: bool,
) -> None:
    build = grader._build_result_payload
    with monkeypatch.context() as old:
        old.setattr(grader, "judge_own_path", lambda *_a, **_k: OwnPath(NOT_APPLICABLE))
        old.setattr(
            grader,
            "_build_result_payload",
            lambda **k: build(**{**k, "own_path_notes": False}),
        )
        old.setattr(
            "bathos.parity.grader_checks.not_shown_blocks", lambda *_a: False
        )
        made = _graded(tmp_path, world, target=target, monkeypatch=old)
    assert made["result"]["cells"][0]["verdict"] == "pass"
    assert "own_path_rule" not in made["result"]["grade_inputs"]
    if not refused:
        _grade(made, made["out"], verify=True)
        return
    with pytest.raises(ParityVerifyError, match="port ran its own code .G24. does not pass for cell") as err:
        _grade(made, made["out"], verify=True)
    assert "Regrade the record" in str(err.value)


def test_blocking_what_is_not_shown_is_one_edit(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    build = grader._build_result_payload
    with monkeypatch.context() as old:
        old.setattr(
            grader,
            "_build_result_payload",
            lambda **k: build(**{**k, "own_path_notes": False}),
        )
        made = _graded(tmp_path, world, monkeypatch=old)
    monkeypatch.setattr("bathos.parity.grader_checks.not_shown_blocks", lambda *_a: True)
    with pytest.raises(ParityVerifyError, match="port ran its own code .G24. does not pass for cell"):
        _grade(made, made["out"], verify=True)
    [cell] = _grade(made, tmp_path / "new.json")["cells"]
    assert (cell["verdict"], cell["flags"]) == ("fail", ["own_path_not_shown"])


@pytest.mark.parametrize(
    ("argv", "verdict"),
    [
        (["{ref}/tools/run_ref.py"], "fail"),
        (["{port}/tools/run_port.py"], "pass"),
        (["-m", "refpkg.main"], "pass"),  # which file that is, is not measured
    ],
)
def test_a_command_that_is_the_references_script(
    tmp_path: Path,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    verdict: str,
) -> None:
    dirs = {"ref": world["top"] / "ref", "port": world["top"] / "port"}
    command = [sys.executable, *(a.format(**dirs) for a in argv)]
    made = _graded(tmp_path, world, command=command, monkeypatch=monkeypatch)
    [cell] = made["result"]["cells"]
    assert cell["verdict"] == verdict, cell["flags"]
    [line] = [x for x in _lines(made["result"]) if "ran its own code" in x]
    if verdict == "fail":
        assert cell["flags"] == ["own_path_not_shown"]
        assert "tools/run_ref.py" in line and "reference's own code" in line
    else:
        assert "does not see what it calls" in line


def test_the_witness_that_older_ingests_wrote_counts_as_not_measured() -> None:
    invented = {
        "dispatch_count": 1,
        "delegated_to_reference": False,
        "reference_calls_during_ours": 0,
        "passed": True,
    }
    own = judge_own_path(
        {
            "adapter": {"name": "bathos-parity-runner"},
            "witnesses": {"g24_dispatch": invented},
            "compared_calls": [{"side": "ours", "entry": {"qualname": "f", "file": "cli"}}],
        },
        declaration={},
        reference={"kind": "reference_implementation", "identity": {}},
    )
    assert own.status == NOT_SHOWN


def test_a_replay_keeps_the_lines_of_a_cell_whose_evidence_was_withheld() -> None:
    lines = [
        "That the port ran its own code in cells aaaaaaaaaaaa, bbbbbbbbbbbb: no: colon lost.",
        "That cell aaaaaaaaaaaa ran at production shape: no bounds.",
        "That the input axes of cell bbbbbbbbbbbb are the ones the registry names: by length.",
        "Another line.",
    ]
    result = {"what_this_run_can_and_cannot_establish": {"cannot_establish": lines}}
    own_a, tier_a = stored_cell_notes(result, "a" * 64)
    own_b, tier_b = stored_cell_notes(result, "b" * 64)
    assert own_path_lines([*own_a, *own_b]) == lines[:1]
    assert (tier_a, tier_b) == (lines[1:2], lines[2:3])
    assert stored_cell_notes(result, "c" * 64) == ([], [])


# --- files that the port reads during its call --------------------------------------------------


@pytest.fixture
def sealed(tmp_path: Path) -> dict[str, Any]:
    """A store with a sealed dump of two outputs beside their input, and that input on its own."""
    store = ParityStore(tmp_path / "store")
    script = tmp_path / "make.py"
    script.write_text("# made up\n", encoding="utf-8")
    x = np.array([0.25, 1.5, 3.0])
    dump = write_sealed_dump(
        store=store,
        upstream_repo=REF_URL,
        upstream_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
        producer_script=script,
        producer_run_id="run-made-up-1",
        cases={"a": {"x": x, "y": x + 1.0}, "b": {"y": x + 2.0}},
    )
    np.save(tmp_path / "x.npy", x)
    blob = store.put_bytes((tmp_path / "x.npy").read_bytes())
    return {
        "store": store,
        "sha": dump.dump_sha256,
        "files": {k: store.blob_path(v) for k, v in dump.case_bundle_sha256s.items()},
        "x": x,
        "input": store.blob_path(blob),
        "top": tmp_path,
    }


def _sealed_call(sealed: dict[str, Any], fn: Any, *args: Any) -> OwnPath:
    with compared_call(side="ours", frameworks=["numpy"]) as cc:
        out = cc.call(fn, *args)
    _, manifest = write_cell_evidence(
        store=sealed["store"],
        record_id="rec-x",
        cell_id="c",
        run_id="r",
        ours_arrays={"y": out},
        reference_dump_sha256=sealed["sha"],
        reference_dump_keys={"y": "a/y"},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=cc.records,
    )
    reference = {"kind": "sealed_dump", "identity": {"dump_sha256": sealed["sha"]}}
    return judge_own_path(
        manifest,
        declaration={"cell_plan": [{"reference_members": {"y": k}} for k in ("a/y", "b/y")]},
        reference=reference,
        dump=declared_dump(sealed["store"], reference),
    )


@pytest.mark.parametrize("way", ["store", "packed", "file", "copy"])
def test_a_port_that_reads_a_file_of_reference_values_only_fails(
    sealed: dict[str, Any], way: str
) -> None:
    copy = shutil.copy(sealed["files"]["b"], sealed["top"] / "expected.npz")
    if way == "packed":
        sealed["store"].pack_cas_blobs()

    def port(_x: Any) -> Any:
        if way in ("store", "packed"):  # reads every file of the dump
            return load_sealed_dump_arrays(sealed["store"], sealed["sha"])["b/y"]
        with np.load(sealed["files"]["b"] if way == "file" else copy) as npz:
            return npz["y"]

    own = _sealed_call(sealed, port, sealed["x"])
    assert own.status == REFERENCE and "holds only the reference's values" in own.detail
    assert "load every input before the call, pass it as an argument" in own.detail
    assert way != "copy" or "expected.npz" in own.detail


@pytest.mark.parametrize("member", ["y", "x"])
def test_what_a_port_took_from_a_file_that_also_holds_inputs_cannot_be_told(
    sealed: dict[str, Any], member: str
) -> None:
    """Copying ``y`` and computing it from ``x`` give the same evidence."""

    def port(one: Any) -> Any:
        with np.load(sealed["files"]["a"]) as npz:
            return npz["y"] if member == "y" else npz["x"] + one

    own = _sealed_call(sealed, port, np.ones(3))
    assert own.status == MIXED_READ
    assert sealed["files"]["a"].name[:12] in own.detail
    assert "holds both the reference's values and other arrays" in own.detail
    assert "Pass the inputs to the port as arguments, or store them in a file of" in own.detail


def test_a_port_may_read_an_input_that_is_stored_on_its_own(sealed: dict[str, Any]) -> None:
    own = _sealed_call(sealed, lambda: np.load(sealed["input"]) + 1.0)
    assert own.status == NOT_SHOWN and "a file of the sealed dump" not in own.detail


@pytest.mark.parametrize(
    ("extra", "shift", "verdict", "flag"),
    [
        (False, 0.0, "fail", "own_path_not_shown"),
        (True, 0.0, "inconclusive", "dump_read_unclear"),
        (True, 9.0, "fail", "dump_read_unclear"),  # what differs still fails
    ],
)
def test_the_grade_of_a_port_that_reads_the_sealed_dump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: bool,
    shift: float,
    verdict: str,
    flag: str,
) -> None:
    from tests import test_parity_nc_controls as nc

    out = np.array([100.0, 200.0], dtype=np.float32)
    dump = {"out": out} | ({"inputs": np.array([5.0, 6.0], dtype=np.float32)} if extra else {})
    both_sides, write = nc.matching_both_sides, nc.write_cell_evidence

    def reads_the_dump(_ours: dict[str, Any]) -> list[dict[str, Any]]:
        def port() -> Any:
            with np.load(tmp_path / "dump.npz") as npz:
                return npz["out"] + np.float32(shift)

        with compared_call(side="ours", frameworks=["none"]) as cc:
            cc.call(port)
        return cc.records

    with monkeypatch.context() as patch:
        patch.setattr(nc, "matching_both_sides", reads_the_dump)
        patch.setattr(
            nc,
            "write_cell_evidence",
            lambda **k: write(**{**k, "ours_arrays": {"scores": out + np.float32(shift)}}),
        )
        store, cat, decl, _cids = nc._sealed_record(tmp_path, dump, ["out"])
    assert nc.matching_both_sides is both_sides
    nc._write_control(store, out + 50.0, out)
    result = nc._graded(store, cat, decl)
    [cell] = result["cells"]
    assert cell["verdict"] == verdict, cell["flags"]
    assert flag in cell["flags"]
    [line] = [x for x in _lines(result) if "ran its own code" in x]
    assert "dump.npz" in line
    grade_parity_record(decl, parity_store=store, catalog_dir=cat, verify=True, track_run=False)
    shown = CyclopticRunner().invoke(
        app,
        ["parity", "grade", str(decl), "--parity-store", str(store), "--catalog-dir", str(cat)],
    )
    assert f"NOT PASSED [{cell['cell_id'][:12]}]: {verdict}" in shown.output


def test_a_mixed_read_keeps_the_holm_family_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import test_parity_stored_mask_4482 as masks

    masks.freeze_ledger_clock(monkeypatch)
    masks.install_declare_seed(monkeypatch, masks)
    judge = grader.judge_own_path
    monkeypatch.setattr(
        grader,
        "judge_own_path",
        lambda m, **k: OwnPath(MIXED_READ, "x") if m["run_id"] == "run-second" else judge(m, **k),
    )
    cells = "".join(
        '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "model"\n'
        f'knob_setting = {{ case = "{case}" }}\naxis_value = "{case}"\n'
        'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
        for case in ("a", "b")
    )
    same = ({"samples": masks._values()}, {"samples": masks._values()})
    graded, *_ = masks._grade(tmp_path, [same], multiplicity="holm", cells=cells, second=same)
    by_axis = {c["axis_value"]: c for c in graded.result["cells"]}
    assert by_axis["b"]["verdict"] == "inconclusive", by_axis["b"]["flags"]
    assert by_axis["a"]["verdict"] == "pass", by_axis["a"]["flags"]
    assert "dump_read_unclear" in by_axis["b"]["flags"] and by_axis["b"]["achieved_kinds"] == []
    assert by_axis["a"]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)


def test_files_read_outside_the_call_or_by_the_reference_are_not_recorded(
    sealed: dict[str, Any],
) -> None:
    def read(x: Any) -> Any:
        return np.load(sealed["input"]) + x

    with compared_call(side="reference", frameworks=["numpy"]) as cc:
        cc.call(read, 1.0)
    assert "files_read" not in cc.records[0]
    with compared_call(side="ours", frameworks=["numpy"]) as cc:
        np.load(sealed["input"])
        cc.call(np.add, 1.0, 2.0)
        with pytest.raises(FileNotFoundError):
            cc.call(np.load, sealed["top"] / "missing.npy")
        cc.call(read, 1.0)
    first, missing, last = (r["files_read"] for r in cc.records)
    assert (first["status"], first["files"]) == ("measured", [])
    assert (missing["status"], missing["not_hashed"]) == ("partial", 1)
    assert [f["sha256"] for f in last["files"]] == [sealed["input"].name]


# --- weights ------------------------------------------------------------------------------------


def test_weights_are_shown_not_shown_or_other_than_declared(sealed: dict[str, Any]) -> None:
    file = sealed["top"] / "data/w.npy"
    file.parent.mkdir()
    np.save(file, np.array(1.7))
    good = file.read_bytes()

    def judge(**kw: Any) -> OwnPath | None:
        with compared_call(side="ours", frameworks=["numpy"]) as cc:
            out = cc.call(kw.pop("fn", lambda x: x * 1.7), sealed["x"])
        with compared_call(side="reference", frameworks=["numpy"]) as cr:
            ref = cr.call(np.multiply, sealed["x"], 1.7)
        _, manifest = write_cell_evidence(
            store=sealed["store"], record_id="rec-x", cell_id="c", run_id="r",
            ours_arrays={"y": out}, reference_arrays={"y": ref},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=[*cc.records, *cr.records], **kw,
        )
        weights = {"artifact_path": "data/w.npy", "artifact_sha256": hashlib.sha256(good).hexdigest()}
        return judge_weights(manifest, {"implementation": {"weights": weights}})

    def loads(x: Any) -> Any:
        return x * np.load(file)

    assert judge(fn=loads) is None
    assert judge(weights_path=file) is None
    silent = judge()
    assert silent is not None and silent.status == NOT_SHOWN
    assert "weights_path=" in silent.detail
    np.save(file, np.array(1.7 + 1e-8))
    for other in (judge(fn=loads), judge(weights_path=file)):
        assert other is not None and other.status == OTHER_WEIGHTS
        assert hashlib.sha256(good).hexdigest()[:12] in other.detail


def _weights_declared(tmp_path: Path) -> tuple[str, dict[str, Any]]:
    file = tmp_path / "w.bin"
    file.write_bytes(b"made-up weights")
    sha = hashlib.sha256(file.read_bytes()).hexdigest()
    weights = {
        "artifact_path": str(file),
        "artifact_sha256": sha,
        "source_checkpoint_status": "rederived",
    }
    return sha, {"implementation": {"loads_trained_parameters": True, "weights": weights}}


def _report_other_weights(store: Any) -> None:
    """Rewrite the stored evidence as a script that reported other weights would have written it."""
    [index] = (store.root / "evidence" / "own-path").glob("*/*.json")
    body = json.loads(index.read_text()) | {"weights_sha256": "e" * 64}
    body.pop("manifest_sha256")
    blob = json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n"
    stored = store.put_bytes(blob.encode())
    index.write_text(json.dumps({"manifest_sha256": stored, **body}), encoding="utf-8")


def test_a_grade_discloses_unknown_weights_and_fails_other_weights(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sha, declare = _weights_declared(tmp_path)
    made = _graded(tmp_path, world, declare=declare, monkeypatch=monkeypatch)
    [cell] = made["result"]["cells"]
    assert cell["verdict"] == "pass", cell["flags"]
    [line] = [x for x in _lines(made["result"]) if "declared weights" in x]
    assert "does not say which weights the port loaded" in line
    _grade(made, made["out"], verify=True)
    own, _ = stored_cell_notes(made["result"], cell["cell_id"])
    assert line in own_path_lines(own)

    _report_other_weights(made["store"])
    result = _grade(made, tmp_path / "other.json")
    [cell] = result["cells"]
    assert (cell["verdict"], cell["flags"]) == ("fail", ["declared_weights_not_used"])
    assert any("eeeeeeeeeeee" in x and sha[:12] in x for x in _lines(result))


@pytest.mark.parametrize("other", [False, True])
def test_an_older_result_with_declared_weights_verifies_or_is_refused_by_name(
    tmp_path: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, other: bool
) -> None:
    _sha, declare = _weights_declared(tmp_path)
    build = grader._build_result_payload
    with monkeypatch.context() as old:
        old.setattr(grader, "judge_weights", lambda *_a, **_k: None)
        old.setattr("bathos.parity.own_path.judge_weights", lambda *_a, **_k: None)
        old.setattr(
            grader, "_build_result_payload", lambda **k: build(**{**k, "own_path_notes": False})
        )
        made = _graded(tmp_path, world, declare=declare, monkeypatch=old)
        if other:
            _report_other_weights(made["store"])
            made["result"] = _grade(made, made["out"])
    assert made["result"]["cells"][0]["verdict"] == "pass"
    assert not any("declared weights" in x for x in _lines(made["result"]))
    if not other:
        _grade(made, made["out"], verify=True)
        return
    with pytest.raises(ParityVerifyError, match="ran with the declared weights does not pass for cell") as err:
        _grade(made, made["out"], verify=True)
    assert "G24" not in str(err.value) and "Regrade the record" in str(err.value)


# --- parity-run: frameworks, and the reference adapter's folder ---------------------------------


@pytest.mark.parametrize(
    ("ours", "reference", "command", "verdict", "says"),
    [
        (["numpy"], [], False, "pass", ""),
        ([], ["numpy"], False, "inconclusive", "reference, numpy: numpy was not loaded"),
        (["numpy"], [], True, "inconclusive", "ours, numpy: not recorded"),
        (["numpy", "torch"], [], False, "inconclusive", "ours, torch: not recorded, only bathos's"),
    ],
)
def test_parity_run_records_the_declared_frameworks_it_can_see(
    tmp_path: Path,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    ours: list[str],
    reference: list[str],
    command: bool,
    verdict: str,
    says: str,
) -> None:
    script = str(world["top"] / "port/tools/run_port.py")
    made = _graded(
        tmp_path,
        world,
        command=[sys.executable, script] if command else None,
        declare={"environment": {"frameworks": {"ours": ours, "reference": reference}}},
        monkeypatch=monkeypatch,
    )
    [cell] = made["result"]["cells"]
    assert cell["verdict"] == verdict, cell["flags"]
    lines = [x for x in _lines(made["result"]) if x.startswith("The state of every declared")]
    assert [says in x for x in lines] == ([True] if says else [])
    err = capfd.readouterr().err
    assert ("cannot look inside a cli program" in err) is command
    assert ("does not read the state of torch" in err) is ("torch" in ours)


@pytest.mark.parametrize("own_folder", [True, False])
def test_the_reference_adapters_target_is_looked_for_beside_it(
    tmp_path: Path, own_folder: bool
) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    def side(name: str, module: str, factor: float) -> Path:
        folder = tmp_path / name
        folder.mkdir(exist_ok=True)
        where = folder if own_folder else tmp_path / "ours"
        (where / f"{module}.py").write_text(
            f"def f(*, inputs, knobs):\n    return {{'y': [{factor} * v for v in inputs['vec']]}}\n",
            encoding="utf-8",
        )
        path = folder / "adapter.toml"
        path.write_text(
            '[adapter]\nkind = "python_callable"\ninstrumentation = "black_box"\n'
            f'[target]\ncallable = "{module}:f"\n[io]\noutput_format = "json"\n'
            '[knobs]\nprecision = "--precision"\n',
            encoding="utf-8",
        )
        return path

    run = run_standalone_bundle(
        declaration=_make_control_declaration(record_id="two-folders"),
        adapter=side("ours", "target", 2.0),
        reference_adapter=side("theirs", "target" if own_folder else "target_ref", 3.0),
        out_dir=tmp_path / "out",
        judgements_path=_write_judgements_jsonl(tmp_path / "j.jsonl", _default_judgements()),
    )
    [reference] = run.work_dir.glob("units/*/reference/y.npy")
    assert np.load(reference).tolist() == [3.0, 6.0, 9.0]
