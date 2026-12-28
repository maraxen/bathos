"""The port's counted call must run the port's code: identity, disclosure, measured input shapes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import bathos.parity.grader as grader
from bathos.cli_cyclopts import app
from bathos.errors import ParityVerifyError
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_checks import evaluate_g24_witness
from bathos.parity.grader_registry import check_cell_tier_bounds
from bathos.parity.ingest import ingest_parity_bundle
from bathos.parity.own_path import (
    CONTROL,
    DECLARED,
    NOT_APPLICABLE,
    NOT_SHOWN,
    REFERENCE,
    SHOWN,
    OwnPath,
    judge_own_path,
    own_path_lines,
    stored_cell_notes,
)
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
        ref_repo=REF_URL,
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
    assert _judge(world, name, kind) == (OwnPath(SHOWN), True), world["calls"][name]


@pytest.mark.parametrize("name", ["child", "threaded", "wheel"])
def test_what_cannot_be_told_is_disclosed_and_blocks_only_where_it_did(
    world: dict[str, Any], name: str
) -> None:
    own, ok = _judge(world, name, "upstream_live")
    assert (own.status, ok) == (NOT_SHOWN, True)
    own, ok = _judge(world, name, "reference_implementation")
    assert (own.status, ok) == (NOT_SHOWN, False)
    assert 'compared_call(side="ours")' in own.detail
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
    with pytest.raises(ParityVerifyError, match="port ran its own code .G24. fails cell") as err:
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
    with pytest.raises(ParityVerifyError, match="port ran its own code .G24. fails cell"):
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
