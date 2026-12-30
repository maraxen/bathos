"""Nobody can take a key out of a result, or change a value in it, and still verify it.

The sweep takes a current passing result, deletes each key and changes each value, at every level,
one at a time, and grades again to verify. A result that is not refused is on a short list here,
with the reason.
"""

from __future__ import annotations

import copy
import functools
import json
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.parity import grader
from bathos.parity.grader import (
    ParityGradeError,
    ParityVerifyError,
    grade_parity_record,
    serialize_result,
)
from bathos.parity.headline import is_partial, partial_reason, record_headline
from bathos.parity.result_keys import ALWAYS_WRITTEN, missing_keys
from bathos.parity.store import ParityStore, ParityStoreError
from tests import test_claim_support_verifies_s211 as claims
from tests import test_parity_bundle_elsewhere as elsewhere
from tests import test_parity_headline_chain as chain
from tests import test_parity_wp51_claim_binding as wp51
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_s211_trial_refusals import _plant

INPUT = b"an input the store holds"


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "test_parity_wp51_claim_binding",
        "test_parity_headline_chain",
        "test_parity_headline",
        "test_parity_nc_controls",
        "test_parity_raised_calls",
    ):
        install_declare_seed(monkeypatch, sys.modules[f"tests.{name}"])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _holding(monkeypatch: pytest.MonkeyPatch, *held: bytes, absent: tuple[str, ...] = ()) -> None:
    """The next evidence names *held*, which the store gets, and the digests *absent*."""
    write = wp51.write_cell_evidence

    def with_inputs(**kw: Any) -> Any:
        shas = [ParityStore(kw["store"]).put_bytes(data) for data in held] + list(absent)
        return write(**{**kw, "input_sha256": {"ours": shas, "reference": shas}})

    monkeypatch.setattr(wp51, "write_cell_evidence", with_inputs)


# --- the sweep ---------------------------------------------------------------------------


def _plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _capsys: Any) -> dict[str, Any]:
    """Weights, a control, a held and an absent input, and weak gate stages."""
    (tmp_path / "repo").mkdir()
    _plant(tmp_path / "repo", "shadow")
    _holding(monkeypatch, INPUT, absent=("a" * 64,))
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    return {**fx, "path": Path(fx["graded"].result_path)}


def _chained(tmp_path: Path, _monkeypatch: pytest.MonkeyPatch, _capsys: Any) -> dict[str, Any]:
    ws = chain._two_cell_record(tmp_path)
    graded = chain._chain_link(ws, "link-0", "headline-v1", ws["graded"], 1)
    return {**ws, "path": graded.result_path, "decl_path": ws["repo"] / "link-0.parity.bth.toml"}


def _dual(tmp_path: Path, _monkeypatch: pytest.MonkeyPatch, _capsys: Any) -> dict[str, Any]:
    graded, store, cat = chain._amended_corpus(tmp_path, first_omit=2)
    path = graded.result_path
    decl = path.with_name(path.name.replace(".result.json", ".bth.toml"))
    return {"path": path, "store": store, "cat": cat, "decl_path": decl}


def _receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> dict[str, Any]:
    env = elsewhere._make(tmp_path, monkeypatch)
    store = env["store"].root
    for name in ("precision", "seed"):
        bundle = elsewhere._parity_run(env, name, f"o_{name}")
        assert claims._cli("parity", "ingest", bundle, "--parity-store", store)[0] == 0
    assert elsewhere._grade(capsys, env, store, env["cat"])[0] == 0
    return {"path": env["tmp"] / "result.json", "store": store, "cat": env["cat"], "decl_path": env["decl"]}


WORLDS: dict[str, Callable[..., dict[str, Any]]] = {
    "plain": _plain,
    "chained": _chained,
    "dual display": _dual,
    "receipts": _receipts,
}


def _places(node: Any, at: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """Every key, and the first and last element of every list and of every table by digest."""
    if isinstance(node, dict):
        keys: list[Any] = list(node)
        if len(keys) > 2 and all(re.fullmatch(r"[0-9a-f]{64}", k) for k in keys):
            keys = [keys[0], keys[-1]]
    elif isinstance(node, list):
        keys = sorted({0, len(node) - 1}) if node else []
    else:
        return
    for key in keys:
        yield (*at, key)
        yield from _places(node[key], (*at, key))


def _changed(value: Any) -> Any:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if value is None:
        return "x"
    if value in ("off", "shadow", "advisory", "enforce"):
        return "advisory" if value == "enforce" else "enforce"
    if re.fullmatch(r"[0-9a-f]{12,}", value):
        return ("0" if value[0] != "0" else "1") + value[1:]
    if re.match(r"\d{4}-\d\d-\d\dT", value):
        return (datetime.fromisoformat(value) + timedelta(days=1)).isoformat()
    return value + "x"


def _edits(result: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for place in _places(result):
        name = ".".join("*" if isinstance(k, int) else str(k) for k in place)
        for how in ("delete", "change"):
            edited = copy.deepcopy(result)
            node: Any = edited
            for key in place[:-1]:
                node = node[key]
            value = node[place[-1]]
            if how == "delete":
                del node[place[-1]]
            elif isinstance(value, dict):
                if value:
                    continue  # its own keys are changed
                node[place[-1]] = {"x": 1}
            elif isinstance(value, list):
                node[place[-1]] = [*value, *(value[-1:] or ["x"])]
            else:
                node[place[-1]] = _changed(value)
            yield f"{how} {name}", edited
            if how == "change" and value == {}:
                node[place[-1]] = {"x": ["x"]}
                yield f"fill {name}", edited


#: What a verify cannot refuse, with the reason.
NOT_REFUSED: dict[str, str] = {
    "change grade_inputs.as_of": (
        "the date is what a replay is given, so it repeats the grade as of the new date; one at "
        "which the grade differs is refused, and a claim refuses any other than the registered one"
    ),
    "change grade_inputs.comparison_backend.numpy_version": (
        "names the machine: another numpy that gives the same result is reported, not refused"
    ),
    **dict.fromkeys(
        (
            "delete grader_build",
            "change grader_build.commit",
            "change grader_build.commit_dirty",
            "change grader_build.commit_source",
        ),
        "who graded: a replay cannot measure it (a release writes none); a claim needs the registered bytes",
    ),
    "delete grade_inputs.first_nc_run_ids_by_use.u1.*": (
        "an empty list is what a grade writes when it cannot order a control and an amendment, "
        "and the results shown are recomputed the same; a claim needs the registered bytes"
    ),
}


@pytest.mark.parametrize("world", list(WORLDS))
def test_every_edit_is_refused(tmp_path, monkeypatch, capsys, world) -> None:
    fx = WORLDS[world](tmp_path, monkeypatch, capsys)
    for name in ("_load_runs_by_id", "_load_run_supersession_edges", "resolve_validity"):
        # The catalog does not change here, and opening it is nearly all the time of a replay.
        read, seen = getattr(grader, name), {}

        def once(*args: Any, _read: Any = read, _seen: Any = seen, **kw: Any) -> Any:
            at = repr((args, kw))
            if at not in _seen:
                _seen[at] = _read(*args, **kw)
            return copy.deepcopy(_seen[at])

        monkeypatch.setattr(grader, name, functools.wraps(read)(once))

    verify = functools.partial(
        grade_parity_record, fx["decl_path"], parity_store=fx["store"], catalog_dir=fx["cat"],
        output_path=fx["path"], verify=True, track_run=False,
    )  # fmt: skip
    result = json.loads(fx["path"].read_bytes())
    assert verify(stored_bytes=serialize_result(result)).verified  # so each refusal is the edit's
    accepted, silent, count = [], [], 0
    for name, edited in _edits(result):
        if world == "dual display" and " cells" in name:
            continue  # as in the others, and it has many
        count += 1
        try:
            verify(stored_bytes=serialize_result(edited))
        except (ParityVerifyError, ParityGradeError, ParityStoreError, ValueError) as exc:
            if not str(exc).strip():
                silent.append(name)
        except Exception as exc:  # noqa: BLE001 - the command would show a traceback
            silent.append(f"{name}: {type(exc).__name__} {exc}")
        else:
            accepted.append(name)
    assert count > 200
    assert not silent, silent
    survivors = [n for n in accepted if n not in NOT_REFUSED]
    assert not survivors, "\n".join(survivors)
    if world == "plain":
        stale = [n for n in NOT_REFUSED if "first_nc" not in n and n not in accepted]
        assert not stale, "refused, so take it off the list"


# --- the table, and what prints a headline -----------------------------------------------


def test_a_grade_writes_every_key_of_the_table(tmp_path, monkeypatch, capsys) -> None:
    result = json.loads(_plain(tmp_path, monkeypatch, capsys)["path"].read_bytes())
    assert missing_keys(result) == []
    for path in ALWAYS_WRITTEN:
        edited = copy.deepcopy(result)
        node: Any = edited
        *parents, last = path.split(".")
        if parents and not isinstance(node.get(parents[0]), dict):
            continue  # only where the record has one, as the dual display
        for key in parents:
            node = node[key]
        del node[last]
        assert path in missing_keys(edited), path
        head = record_headline(edited)
        assert is_partial(edited) and "lacks" in partial_reason(edited), path
        assert "lacks" in head or head == "NO RESULT", (path, head)


@pytest.mark.parametrize(
    ("version", "missing"),
    [
        ("0.23.0", 0),
        ("0.24.0", sum(v == "0.24.0" for v in ALWAYS_WRITTEN.values())),
        ("0.24.1rc2", len(ALWAYS_WRITTEN)),
        ("not a version", len(ALWAYS_WRITTEN)),
        (None, len(ALWAYS_WRITTEN)),
    ],
)
def test_only_a_grader_that_writes_a_key_is_asked_for_it(version: Any, missing: int) -> None:
    empty = {"schema_version": "", "grader_version": version, "grade_inputs": {}}
    empty["dual_display_result"] = {}
    present = {"schema_version", "grade_inputs", "dual_display_result"}
    due = missing and missing - len(present)
    assert len(missing_keys(empty)) == due, missing_keys(empty)
