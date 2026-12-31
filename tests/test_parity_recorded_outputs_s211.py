"""A sealed dump's reference values must be what its recorded calls returned, or a line says so (G24)."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import pytest

from bathos.parity.compared_call import MAX_OUTPUT_ARRAYS, compared_call
from bathos.parity.grader import _compared_dump_members
from bathos.parity.npy_stdlib import StringArray
from bathos.parity.own_path import (
    REFERENCE,
    SHOWN,
    OwnPath,
    judge_own_path,
    own_path_lines,
)
from bathos.parity.recorded_outputs import is_blank
from bathos.parity.sealed_dump import declared_dump
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from tests.test_parity_own_path_s211 import PORT_URL, REF_URL, _repo
from tests.test_parity_own_path_sealed_code_s211 import UNCHECKED, _python, _values

COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"

# --- what a record holds of a returned value -----------------------------------------------------------


class Pair(NamedTuple):
    scores: Any
    mask: Any


@dataclasses.dataclass
class Output:
    scores: Any
    count: int


def _torch(make: str) -> Any:
    torch = pytest.importorskip("torch")
    return {
        "grad": lambda: torch.ones(3, requires_grad=True) * 1.5,
        "slice": lambda: torch.arange(6.0).reshape(2, 3).T,
        "bf16": lambda: torch.tensor([1.5, 2.0], dtype=torch.bfloat16),
    }[make]()


F8 = np.array([[0.25, 1.5], [2.0, -0.0]])
FORMS: dict[str, tuple[Callable[[], Any], Callable[[Any], dict[str, Any]]]] = {
    **{
        dtype: (lambda d=dtype: F8.astype(d), lambda r: {"y": r})
        for dtype in ("<f2", "<f4", "<f8", ">f8", ">i4", "|b1", "<i8", "<c16")
    },
    "fortran": (lambda: np.asfortranarray(F8), lambda r: {"y": r}),
    "sliced": (lambda: F8[:, 1], lambda r: {"y": r}),
    "empty": (lambda: np.zeros((0, 3)), lambda r: {"y": r}),
    "0-d": (lambda: np.array(1.5), lambda r: {"y": r}),
    "numpy scalars": (
        lambda: (np.float64(1.5), np.float32(2.5), np.bool_(True)),
        lambda r: dict(zip("abc", r)),
    ),
    "python scalars": (
        lambda: (1.5, 3, True, "helix"),
        lambda r: {k: np.asarray(v) for k, v in zip("abcd", r)},
    ),
    "python lists": (
        lambda: {"a": [1.5, 2.5], "b": [[1, 2], [3, 4]], "c": ["a", "bc"]},
        lambda r: {k: np.asarray(v) for k, v in r.items()},
    ),
    "strings": (lambda: np.array(["a", "bcd"]), lambda r: {"y": r}),
    "bytes": (lambda: np.array([b"a", b"bcd"]), lambda r: {"y": r}),
    "string array": (lambda: StringArray(shape=(2,), values=("a", "b")), lambda r: {"y": r}),
    "tuple": (lambda: (F8, F8 > 1.0), lambda r: {"y": r[0], "m": r[1]}),
    "namedtuple": (lambda: Pair(F8, F8 > 1.0), lambda r: {"y": r.scores, "m": r.mask}),
    "dataclass": (lambda: Output(F8, 7), lambda r: {"y": r.scores, "n": np.asarray(r.count)}),
    "nested": (
        lambda: {"a": [F8, {"b": (F8 + 1.0,)}]},
        lambda r: {"y": r["a"][0], "z": r["a"][1]["b"][0]},
    ),
    "torch grad": (lambda: _torch("grad"), lambda r: {"y": r.detach().numpy()}),
    "torch slice": (lambda: _torch("slice"), lambda r: {"y": r.numpy()}),
    "torch bf16": (lambda: _torch("bf16"), lambda r: {"y": r}),
    "torch in a dict": (lambda: {"y": _torch("grad")}, lambda r: {"y": r["y"].detach().numpy()}),
}


def _dump(tmp_path: Path, arrays: dict[str, Any], calls: Any = ()) -> dict[str, Any]:
    (tmp_path / "make.py").write_text("# made up\n", encoding="utf-8")
    store = ParityStore(tmp_path / "store")
    done = write_sealed_dump(
        store=store,
        upstream_repo=REF_URL,
        upstream_commit=COMMIT,
        producer_script=tmp_path / "make.py",
        producer_run_id="run-made-up-1",
        arrays=arrays,
        compared_calls=calls,
    )
    return declared_dump(
        store, {"kind": "sealed_dump", "identity": {"dump_sha256": done.dump_sha256}}
    )


@pytest.mark.parametrize("form", FORMS)
def test_a_record_holds_the_digest_that_the_dump_stores(tmp_path: Path, form: str) -> None:
    make, stored = FORMS[form]
    with compared_call(side="reference", frameworks=["none"]) as cc:
        result = cc.call(make)
    [record] = json.loads(json.dumps(cc.records))
    dump = _dump(tmp_path, stored(result), cc.records)
    digests = {m["canonical_digest"] for m in dump["members"].values()}
    assert record["output_arrays"]["status"] == "measured"
    assert digests <= set(record["output_arrays"]["sha256s"])
    [kept] = dump["producer"]["reference_code"]["calls"]
    assert (kept["outcome"], kept["output_arrays"]) == ("returned", record["output_arrays"])


def test_only_the_reference_side_holds_them() -> None:
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(lambda: F8)
    assert "output_arrays" not in cc.records[0]


def test_what_cannot_be_read_is_said_and_never_fails_the_call() -> None:
    class Device:
        dtype, shape, device = np.dtype("<f8"), (2,), "cuda:0"

        def numpy(self) -> Any:
            raise AssertionError("a device array must not be moved")

    class Odd:
        @property
        def shape(self) -> Any:
            raise RuntimeError("made up")

    loop: list[Any] = [F8]
    loop.append(loop)
    for value in ((F8, Device()), (F8, np.array([None])), (F8, Odd()), loop):
        with compared_call(side="reference", frameworks=["none"]) as cc:
            assert cc.call(lambda v=value: v) is value
        assert cc.records[0]["output_arrays"]["status"] == "partial"
        assert len(cc.records[0]["output_arrays"]["sha256s"]) == 1


def test_a_long_list_does_not_hide_the_arrays_beside_it() -> None:
    last = F8 + 5.0
    many = [F8 + i for i in range(MAX_OUTPUT_ARRAYS + 5)]
    with compared_call(side="reference", frameworks=["none"]) as cc:
        cc.call(lambda: ([float(i) for i in range(5000)], last))
        cc.call(lambda: many)
        cc.call(lambda: last)
    scalars, arrays, alone = (r["output_arrays"] for r in cc.records)
    assert alone["sha256s"][0] in scalars["sha256s"] and len(scalars["sha256s"]) < 100
    assert arrays["status"] == "partial" and len(arrays["sha256s"]) <= MAX_OUTPUT_ARRAYS


# --- the line ------------------------------------------------------------------------------------------

A = """
import dataclasses
import numpy as np
@dataclasses.dataclass
class Hit:
    index: int
    score: float
def score(x):
    return np.add(x, 1.0)
def mask(x):
    return np.asarray(x) > 100.0
def both(x):
    return score(x), mask(x)
def table(x):
    return {"s": score(x), "m": mask(x)}
def zeros(x):
    return np.zeros(np.shape(x))
def numbers(x):
    return [float(v) * 2.0 for v in x]
def rows(x):
    return [[1.5, 2.5], (3.5, 4.5)]
def mixed(x):
    return [1, 2.5]
def small(x):
    return [np.float32(2.5), np.asarray(7.5)]
def ragged(x):
    return [[1.5, 2.5], [3.5]]
def pairs(x):
    return [(1, 2.5), (2, np.float32(3.5))]
def tables(x):
    return [{"score": 2.5, "row": [4.5, 5.5]}, {"score": np.float64(3.5)}]
def hits(x):
    return [Hit(1, 2.5), Hit(2, 3.5)]
def named(x):
    return [("made up", 2.5, np.asarray(x) * 2.0)]
def gives_back(x):
    return x, np.zeros(2)
def makes(x):
    x += 1.0
    return x, np.zeros(2)
def many(x):
    return {f"a{i}": np.asarray(x) + i for i in range(1100)}
def fails(x):
    raise ValueError("made up")
"""
B = """
import numpy as np
def score2(x):
    return np.multiply(x, 3.0)
def mask2(x):
    return np.asarray(x) > 200.0
"""
RECORD = """
import json, sys
import numpy as np
import refpkg.a as a, refpkg.b as b, portpkg.kernel as k, portpkg.b_copy as copied
from bathos.parity.compared_call import compared_call
X, Z = np.array([0.25, 1.5]), np.array([4.0, 7.5])
def record(side, fn, *args):
    with compared_call(side=side, frameworks=["none"]) as cc:
        cc.call(fn, *args)
    return cc.records[0]
def stacked(x, z):
    return np.stack([b.score2(x), b.score2(z)]).astype("<f4")
def by_hand(x):
    out = np.empty(2); out[:] = b.score2(x); return out
refs = {f"{fn.__name__} {n}": record("reference", fn, v) for n, v in (("x", X), ("z", Z))
    for fn in (a.score, a.mask, a.both, a.table, a.zeros, b.score2, b.mask2, by_hand)}
refs |= {fn.__name__: record("reference", fn, X.copy()) for fn in
    (a.numbers, a.rows, a.mixed, a.small, a.ragged, a.pairs, a.tables, a.hits, a.named, a.gives_back, a.makes, a.many)}
refs["lambda score"] = record("reference", lambda v: a.score(v), X)
refs["lambda zeros"], refs["lambda both"] = (record("reference", f, X) for f in (lambda v: a.zeros(v), lambda v: (a.score(v), a.zeros(v))))
with compared_call(side="reference", frameworks=["none"]) as failed:
    try:
        failed.call(a.fails, X)
    except ValueError:
        refs["fails"] = failed.records[0]
refs["stacked"] = record("reference", stacked, X, Z)
ours = {"own": record("ours", k.own, X), "copy": record("ours", copied.score2, X), "wrapped": record("ours", k.wrapped, X)}
json.dump({"refs": refs, "ours": ours}, sys.stdout)
"""
X, Z = np.array([0.25, 1.5]), np.array([4.0, 7.5])


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    top = tmp_path_factory.mktemp("w")
    ref = _repo(
        top / "ref", {"refpkg/__init__.py": "", "refpkg/a.py": A, "refpkg/b.py": B}, REF_URL
    )
    port = _repo(
        top / "port",
        {
            "portpkg/__init__.py": "",
            "portpkg/b_copy.py": B,
            "portpkg/kernel.py": "import numpy as np\nfrom . import b_copy\ndef own(x):\n    return np.add(x, x)\n"
            "def wrapped(x):\n    return b_copy.score2(x)\n",
            "record.py": RECORD,
        },
        PORT_URL,
    )
    path = [Path(__file__).parents[1] / "src", top / "ref", top / "port"]
    made = json.loads(_python(top / "port/record.py", path))
    return {"top": top, "ref": ref, "run_commit": port, **made}


def _judge(
    world: dict[str, Any],
    cases: dict[str, Any],
    calls: list[Any],
    port: str = "own",
    compared: set[str] | None = None,
    plan: Any = (),
) -> OwnPath:
    """The dump is written here, where nothing of the reference is loaded: the second process."""
    store = ParityStore(world["top"] / "store")
    done = write_sealed_dump(
        store=store,
        upstream_repo=REF_URL,
        upstream_commit=world["ref"],
        producer_script=world["top"] / "port/record.py",
        producer_run_id="run-made-up-1",
        cases=cases,
        compared_calls=[world["refs"][c] if isinstance(c, str) else c for c in calls],
    )
    reference = {"kind": "sealed_dump", "identity": {"dump_sha256": done.dump_sha256}}
    return judge_own_path(
        {"compared_calls": [world["ours"][port]]},
        declaration={"implementation": {"repo": PORT_URL}, "cell_plan": list(plan)},
        reference=reference,
        dump=declared_dump(store, reference),
        run_commit=world["run_commit"],
        compared=compared,
        stored=_values(store, reference),
    )


Y = X * 3.0
FEW = "no recorded call of the reference"


@pytest.mark.parametrize("port", ["own", "copy", "wrapped"])
def test_records_of_another_function_give_a_line(world: dict[str, Any], port: str) -> None:
    own = _judge(world, {"c": {"x": X, "y": Y}}, ["score x"], port, {"c/y"})
    assert own.status == SHOWN and UNCHECKED in own.detail
    assert FEW in own.detail and "c/y" in own.detail and "c/x" not in own.detail
    assert "refpkg.a.score" in own.detail and "every function and case" in own.detail


@pytest.mark.parametrize("calls", [["score2 x"], ["score x", "score2 x"]])
def test_the_right_records_stay_silent_and_find_the_copy(
    world: dict[str, Any], calls: list[str]
) -> None:
    cases = {"c": {"x": X, "y": Y}}
    assert _judge(world, cases, calls, "own", {"c/y"}) == OwnPath(SHOWN)
    for port in ("copy", "wrapped"):
        assert _judge(world, cases, calls, port, {"c/y"}).status == REFERENCE


@pytest.mark.parametrize("call", ["both x", "table x"])
def test_an_output_of_several_arrays_is_silent(world: dict[str, Any], call: str) -> None:
    cases = {"c": {"x": X, "s": X + 1.0, "m": X > 100.0}}
    assert _judge(world, cases, [call], "own", {"c/s", "c/m"}) == OwnPath(SHOWN)


def test_a_case_without_a_call_is_named(world: dict[str, Any]) -> None:
    cases = {
        n: {"y": v}
        for n, v in (("a", X + 1.0), ("b", Z + 1.0), ("d", Z * 3.0), ("e", X * 3.0), ("f", X - 9.0))
    }
    own = _judge(world, cases, ["score x", "score2 x"], "own")
    assert "3 stored arrays (b/y, d/y, f/y)" in own.detail
    own = _judge(world, cases, ["mask x"], "own")
    assert "5 stored arrays (a/y, b/y, d/y, 2 more)" in own.detail


def test_only_cells_that_compare_such_an_array_get_the_line_and_they_share_it(
    world: dict[str, Any],
) -> None:
    cases = {n: {"y": v} for n, v in (("a", X + 1.0), ("b", Z + 1.0), ("d", Z * 3.0))}
    plan = [{"reference_members": {"y": f"{n}/y"}} for n in cases]
    found = [(n * 12, _judge(world, cases, ["score x"], "own", {f"{n}/y"}, plan)) for n in cases]
    assert found[0][1] == OwnPath(SHOWN)
    [line] = own_path_lines(found)
    assert line.startswith(
        "That no code of the reference ran in the port's call of cells bbbbbbbbbbbb, dddddddddddd: "
    )


def test_an_equal_mask_does_not_cover_the_main_output(world: dict[str, Any]) -> None:
    """``both`` returned an equal all-false mask; the stored scores are those of ``score2``."""
    cases = {"c": {"s": Y, "m": X > 200.0}}
    own = _judge(world, cases, ["both x"], "own", {"c/s", "c/m"})
    assert "c/s" in own.detail
    own = _judge(world, cases, ["both x"], "own", {"c/m"})  # a cell of the mask alone
    assert "c/m" in own.detail and "all zeros" in own.detail


def test_a_plain_value_counts_for_a_function_whose_other_values_are_stored(
    world: dict[str, Any],
) -> None:
    cases = {"c": {"s": X + 1.0, "m": X > 100.0}}
    assert _judge(world, cases, ["both x"], "own", {"c/m"}) == OwnPath(SHOWN)
    # As the only output of a reference, it cannot show which function made it.
    own = _judge(world, {"c": {"y": np.zeros(2)}}, ["zeros x"], "own")
    assert "this stays unknown" in own.detail


def test_an_output_changed_after_the_call_gets_a_line_that_can_be_followed(
    world: dict[str, Any],
) -> None:
    after = np.stack([X * 3.0, Z * 3.0]).astype("<f4")
    for stored in (after, Y.astype("<f4"), Y[:1], Y[None]):
        own = _judge(world, {"c": {"y": stored}}, ["score2 x", "score2 z"])
        assert (
            FEW in own.detail and "record one named function that calls the reference" in own.detail
        )
    own = _judge(world, {"c": {"y": after}}, ["stacked"])
    assert own == OwnPath(SHOWN), own.detail
    assert _judge(world, {"c": {"y": after}}, ["stacked"], "copy").status == REFERENCE


def test_an_input_that_a_cell_compares_is_named_as_one_way_out(world: dict[str, Any]) -> None:
    own = _judge(world, {"c": {"x": X, "y": Y}}, ["score2 x"])
    assert "c/x" in own.detail and "c/y" not in own.detail
    assert "reference_members" in own.detail


# --- older records and dumps ---------------------------------------------------------------------------


def _older(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k != "output_arrays"}


def test_an_older_record_matches_by_its_whole_digest(world: dict[str, Any]) -> None:
    one, table, both = (_older(world["refs"][n]) for n in ("score2 x", "table x", "both x"))
    assert _judge(world, {"c": {"x": X, "y": Y}}, [one], "own", {"c/y"}) == OwnPath(SHOWN)
    pair = {"s": X + 1.0, "m": X > 100.0}
    assert _judge(world, {"c": pair}, [table]) == OwnPath(SHOWN)
    for call, cases in ((both, {"c": pair}), (table, {"c": pair | {"x": X}})):
        own = _judge(world, cases, [call], "own", {"c/s"})
        assert FEW in own.detail and "record the other calls again" in own.detail


def test_a_dump_that_does_not_hold_what_the_calls_returned_says_so(world: dict[str, Any]) -> None:
    """As 0.24.1rc2 wrote it: the calls hold no outcome and no output."""
    kept = {k: world["refs"]["score2 x"][k] for k in ("side", "entry", "code_run")}
    cases = {n: {"y": v} for n, v in (("a", Y), ("b", Z))}
    found = [_judge(world, cases, [kept], "own", {f"{n}/y"}) for n in cases]
    assert found[0] == found[1] and UNCHECKED in found[0].detail
    assert "older bathos" in found[0].detail and "a/y" not in found[0].detail
    assert "write a new dump with this version" in found[0].detail
    assert _judge(world, cases, [kept], "copy", {"a/y"}).status == REFERENCE  # as before


def test_a_call_that_raised_returned_nothing(world: dict[str, Any]) -> None:
    raised = copy.deepcopy(world["refs"]["score2 x"]) | {"outcome": "raised"}
    assert FEW in _judge(world, {"c": {"y": Y}}, [raised]).detail


def test_the_line_says_that_the_record_stays_valid_before_any_advice(world: dict[str, Any]) -> None:
    """A new dump in the same record makes a claim refuse it, so the way out is a new record."""
    kept = {k: world["refs"]["score2 x"][k] for k in ("side", "entry", "code_run")}
    details = [
        _judge(world, {"c": {"y": Y}}, [kept]).detail,
        _judge(world, {"c": {"y": Y}}, ["score x"]).detail,
        _judge(world, {"c": {"y": np.zeros(2)}}, ["zeros x"]).detail,
        _judge(world, {"c": {"y": Y}}, []).detail,
    ]
    for detail in details:
        stays, advice = (
            detail.index("A record that passes, and its claims, stay valid with this line."),
            detail.index("To have it checked"),
        )
        assert stays < advice
        assert "Declare the new dump in a new record" in detail
        assert "declare the new dump." not in detail


def test_which_older_records_can_be_used_again(world: dict[str, Any]) -> None:
    kept = {k: world["refs"]["score2 x"][k] for k in ("side", "entry", "code_run")}
    detail = _judge(world, {"c": {"y": Y}}, [kept]).detail
    assert "if each call returned one NumPy array of numbers, or a mapping of such arrays" in detail


def test_older_forms_that_do_not_match_are_named_as_such(world: dict[str, Any]) -> None:
    """The text must hold for them: record these calls again."""
    call = _older(world["refs"]["numbers"])
    own = _judge(world, {"c": {"y": X * 2.0}}, [call])
    assert FEW in own.detail and "record the other calls again" in own.detail


def test_a_call_that_raised_does_not_make_the_records_older(world: dict[str, Any]) -> None:
    assert "output_arrays" not in world["refs"]["fails"]
    own = _judge(world, {"c": {"y": Y}}, ["score x", "fails"])
    assert FEW in own.detail and "older bathos" not in own.detail
    assert _judge(world, {"c": {"y": Y}}, ["score2 x", "fails"]) == OwnPath(SHOWN)


def test_too_many_arrays_in_one_output_has_its_own_way_out(world: dict[str, Any]) -> None:
    own = _judge(world, {"c": {"y": X + 1090.0}}, ["many"])
    assert "return fewer arrays in one call" in own.detail
    assert "host arrays" not in own.detail
    assert UNCHECKED not in _judge(world, {"c": {"y": X + 5.0}}, ["many"]).detail


def test_an_input_is_not_named_because_another_cell_has_no_member_map(
    world: dict[str, Any],
) -> None:
    plan = [{"reference_members": {"y": "c/y"}}, {"use_id": "made up"}]
    own = _judge(world, {"c": {"x": X, "y": Y}}, ["score x"], "own", {"c/y"}, plan)
    assert "1 stored array (c/y)" in own.detail


# --- lists, blank arrays and functions without a name -------------------------------------------------


@pytest.mark.parametrize(
    ("call", "stored"),
    [
        ("numbers", 3.0),
        ("rows", [1.5, 2.5]),
        ("rows", [3.5, 4.5]),
        ("rows", 4.5),
        ("mixed", 2.5),
        ("small", np.float32(2.5)),
        ("small", 7.5),
        ("ragged", [1.5, 2.5]),
        ("pairs", 2.5),
        ("pairs", np.float32(3.5)),
        ("tables", 2.5),
        ("tables", [4.5, 5.5]),
        ("tables", 3.5),
        ("hits", 2.5),
        ("named", 2.5),
    ],
)
def test_a_number_or_row_of_a_list_is_no_output(
    world: dict[str, Any], call: str, stored: Any
) -> None:
    """Another function may return the largest item or the last row of that list."""
    assert FEW in _judge(world, {"c": {"y": np.asarray(stored)}}, [call]).detail


def test_arrays_and_text_below_a_list_count(world: dict[str, Any]) -> None:
    for stored in (X * 2.0, np.asarray("made up")):
        assert UNCHECKED not in _judge(world, {"c": {"y": stored}}, ["named"]).detail


@pytest.mark.parametrize(
    ("call", "stored"), [("numbers", X * 2.0), ("rows", [[1.5, 2.5], [3.5, 4.5]])]
)
def test_a_list_is_one_array(world: dict[str, Any], call: str, stored: Any) -> None:
    assert UNCHECKED not in _judge(world, {"c": {"y": np.asarray(stored)}}, [call]).detail


def test_blank_is_judged_by_value() -> None:
    nan = float("nan")
    signed = np.array([0xFFF8 << 48, 0x7FF8 << 48, (0x7FF8 << 48) + 5], dtype="<u8").view("<f8")
    blank = [
        np.zeros((0, 3)), np.zeros(3), -np.zeros(3), np.array([0.0, -0.0]), np.ones(3), signed,
        np.full(3, -nan), np.array([nan, nan], dtype="<f2"), np.zeros(2, dtype=complex),
        np.ones(2, dtype=complex), np.zeros(2, dtype=bool), np.ones(2, dtype="<i4"),
        StringArray(shape=(0,), values=()), None,
    ]  # fmt: skip
    assert [is_blank(v) for v in blank] == [True] * len(blank)
    full = [
        np.array([0.0, 1.0]), np.array([nan, 0.0]), np.array([0.0, nan]), np.full(3, 2.0),
        np.array([True, False]), StringArray(shape=(1,), values=("a",)),
    ]  # fmt: skip
    assert [is_blank(v) for v in full] == [False] * len(full)


def test_another_nan_or_a_negative_zero_does_not_vouch(world: dict[str, Any]) -> None:
    for value in (-np.zeros(2), np.full(2, -float("nan"))):
        call = copy.deepcopy(world["refs"]["zeros x"])
        with compared_call(side="reference", frameworks=["none"]) as cc:
            cc.call(lambda v=value: v)
        call["output_arrays"] = cc.records[0]["output_arrays"]
        assert "this stays unknown" in _judge(world, {"c": {"y": value}}, [call]).detail


def test_two_lambdas_are_two_functions(world: dict[str, Any]) -> None:
    cases = {"c": {"s": X + 1.0, "y": np.zeros(2)}}
    own = _judge(world, cases, ["lambda score", "lambda zeros"])
    assert "c/y" in own.detail and "this stays unknown" in own.detail
    assert _judge(world, cases, ["lambda both"]) == OwnPath(SHOWN)
    # Two on one line, and records that do not say where the lambda is.
    zeros, both = world["refs"]["lambda zeros"], world["refs"]["lambda both"]
    assert zeros["entry"]["at"] != both["entry"]["at"]
    bare = [copy.deepcopy(world["refs"][n]) for n in ("lambda score", "lambda zeros")]
    for call in bare:
        del call["entry"]["at"]
    assert "this stays unknown" in _judge(world, cases, bare).detail


def test_an_input_that_came_back_does_not_make_the_function_known(world: dict[str, Any]) -> None:
    cases = {"c": {"x": X, "y": np.zeros(2)}}
    own = _judge(world, cases, ["gives_back"], "own", {"c/y"})
    assert "this stays unknown" in own.detail
    # An argument that the call changed is its own work.
    cases = {"c": {"x": X + 1.0, "y": np.zeros(2)}}
    assert UNCHECKED not in _judge(world, cases, ["makes"], "own", {"c/y"}).detail


# --- which arrays a cell compares ----------------------------------------------------------------------


def test_the_compared_members_are_those_that_the_grader_pairs() -> None:
    a, b = "a" * 64, "b" * 64
    members = {k: {} for k in (f"{a}/y", f"{a}/x", f"{b}/y", f"{b}/x")}
    dump = {"members": members}
    per_input = {"per_input": {a: {}, b: {}}}
    assert _compared_dump_members({}, {"reference_members": {"y": f"{a}/y"}}, dump) == {f"{a}/y"}
    assert _compared_dump_members({}, {}, dump) == set(members)
    template = {"reference_members": {"y": "{input_sha256}/y"}}
    assert _compared_dump_members(per_input, template, dump) == {f"{a}/y", f"{b}/y"}
    assert _compared_dump_members({"per_input": {a: {}}}, {}, dump) == {f"{a}/y", f"{a}/x"}
    nested = {"reference_members": {b: {"y": f"{b}/y"}}}
    assert _compared_dump_members(per_input, nested, dump) == {f"{b}/y"}
    assert _compared_dump_members({}, {}, {}) is None


def test_a_script_that_calls_the_reference_does_not_make_the_repositories_one(
    world: dict[str, Any],
) -> None:
    """Its record names the port's repository too, and nothing is loaded where the dump is written."""
    own = _judge(world, {"c": {"y": Y}}, ["by_hand x"])
    assert own == OwnPath(SHOWN), own.detail
