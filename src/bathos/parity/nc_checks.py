"""When a G23 negative control counts as having run (debt 4440).

A control counts only when it cites a finished run and carries recorded calls (``compared_call``) that
produced the arrays it stores. Under a sealed reference only the port's call is required, and the
control's reference arrays must always be members of the dump. A recorded reference call is also
checked against them, and does not lift the dump check.

None of this proves that the code ran: a call record is written by the caller. It refuses a control
that records nothing, or whose records do not fit what it stores.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bathos.parity.npy_stdlib import BF16_DTYPE, RawArray
from bathos.parity.raised_calls import is_listed_rejection, listed_rejections

NO_CONTROL = "no_control_recorded"
UNREADABLE = "control_unreadable"
RUN_NOT_FINISHED = "run_not_finished"
CRASHED = "control_crashed"
DEFECT_OUTSIDE = "defect_outside_implementation"
ACTOR_NOT_INDEPENDENT = "actor_not_independent"
NO_CALLS = "no_recorded_calls"
CALLS_MISMATCH = "calls_do_not_match"
REFERENCE_NOT_SEALED = "reference_not_sealed"
DID_NOT_FAIL = "did_not_fail"
OTHER_RUN = "calls_from_another_run"
NOT_BROKEN = "port_not_broken"
PER_INPUT_REFUSED = "per_input_not_accepted"

_PHRASES = {
    NO_CONTROL: "no control is recorded",
    UNREADABLE: "the control's stored record cannot be read",
    RUN_NOT_FINISHED: "the control does not cite a finished run of this project",
    CRASHED: "the control crashed",
    DEFECT_OUTSIDE: "the planted defect is not in the implementation",
    ACTOR_NOT_INDEPENDENT: "the control's actor is not shown to differ from the metric chooser",
    NO_CALLS: "the control has no recorded call",
    CALLS_MISMATCH: "the control's recorded calls do not match what it stores",
    REFERENCE_NOT_SEALED: "the control's reference arrays are not the sealed reference",
    DID_NOT_FAIL: "the control did not fail the use's metric",
    OTHER_RUN: "the control's calls belong to another run",
    NOT_BROKEN: "the control's port arrays are not a defective port's",
    PER_INPUT_REFUSED: "per-input statuses are not accepted for this use",
}


@dataclass(frozen=True)
class SealedReference:
    """The sealed dump one use's control is held to.

    *arrays* is ``None`` if the dump cannot be read. *cells* maps each cell id of the use to its
    ``reference_members`` (``None`` when it declares none: the cell then pairs every member by name).
    """

    arrays: Mapping[str, Any] | None
    cells: Mapping[str, Mapping[str, str] | None] = field(default_factory=dict)


class _ByUse:
    """Per use id; an id the plan does not name is held to every cell's pairing, never to none."""

    def __init__(self, items: Mapping[str, SealedReference], fallback: SealedReference) -> None:
        self.items = dict(items)
        self.fallback = fallback

    def get(self, use_id: str) -> SealedReference:
        return self.items.get(use_id, self.fallback)


def load_sealed_reference(
    store: Any, declaration: Mapping[str, Any]
) -> _ByUse | None:
    """Per use id, the sealed reference of *declaration*; ``None`` if its reference is not sealed."""
    from bathos.parity.grader import compute_cell_id
    from bathos.parity.schema import resolve_authoritative_reference
    from bathos.parity.sealed_dump import SealedDumpError, load_sealed_dump_arrays

    ref = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    if str(ref.get("kind", "")) != "sealed_dump":
        return None
    ident = ref.get("identity")
    sha = str(ident.get("dump_sha256", "")) if isinstance(ident, Mapping) else ""
    try:
        arrays = load_sealed_dump_arrays(store, sha.strip().lower())
    except (SealedDumpError, OSError, ValueError):
        arrays = None
    by_use: dict[str, dict[str, Mapping[str, str] | None]] = {}
    every: dict[str, Mapping[str, str] | None] = {}
    for cell in declaration.get("cell_plan") or ():
        if not isinstance(cell, Mapping):
            continue
        cid = compute_cell_id(
            str(cell.get("component_id", "")),
            str(cell.get("use_id", "")),
            cell.get("knob_setting"),
            cell.get("axis_value"),
            str(cell.get("data_tier", "")),
            str(cell.get("pairing", "")),
        )
        rm = cell.get("reference_members")
        members = {str(k): str(v) for k, v in rm.items()} if isinstance(rm, Mapping) and rm else None
        by_use.setdefault(str(cell.get("use_id", "")), {})[cid] = members
        every[cid] = members
    return _ByUse(
        {u: SealedReference(arrays, cells) for u, cells in by_use.items()},
        SealedReference(arrays, every),
    )


_NEXT_STEPS = {
    NO_CONTROL: "Record one with `bth parity nc record`",
    CRASHED: "Plant a defect that runs to the end, and record the control from a new finished run",
    DEFECT_OUTSIDE: "Plant the defect in the port's executed path and record the control again",
    ACTOR_NOT_INDEPENDENT: "Have a different agent session or person record it",
    DID_NOT_FAIL: "Plant a defect that makes this use fail, and record it from a new finished run",
}


EXPECT_CELLS_HINT = (
    "A control is compared with every passing cell of the use; if the defect changes only some "
    "cells, name them in expect_cells and record the control cell by cell"
)


def problem(reason: str, detail: str = "") -> dict[str, str]:
    """One reason a control does not count, as stored in the result."""
    phrase = _PHRASES.get(reason, reason)
    text = f"{phrase}: {detail}" if detail else phrase
    if reason in _NEXT_STEPS:
        text = f"{text}. {_NEXT_STEPS[reason]}"
    return {"reason": reason, "detail": text}


def record_hint(sealed: bool) -> str:
    ours = (
        "run the control's code inside bathos.parity.compared_call.compared_call(side='ours') with "
        "cc.call, save cc.records as a JSON array and pass it (--compared-calls, or compared_calls=)"
    )
    if sealed:
        return ours + "; store the sealed dump members as the reference arrays (no reference call needed)"
    return ours + "; record the reference the same way with side='reference'"


def _raised_problem(
    records: Sequence[Mapping[str, Any]], sides: Sequence[str], use: Mapping[str, Any]
) -> dict[str, str] | None:
    """A call that raised is a crash, not a discrimination, unless it is a listed rejection."""
    listed = listed_rejections(use)
    for c in records:
        if (
            str(c.get("side", "")) in sides
            and str(c.get("outcome", "")) == "raised"
            and not is_listed_rejection(c, listed)
        ):
            return problem(
                CRASHED,
                f"a call on side={c.get('side')!r} raised; record a control whose code returns",
            )
    return None


def stamp_problem(calls: Any, run_ids: Collection[str]) -> dict[str, str] | None:
    """Refuse calls that ``compared_call`` stamped with a run other than the control's."""
    other = sorted(
        {
            str(c["bth_run_id"])
            for c in _records(calls)
            if c.get("bth_run_id") and str(c["bth_run_id"]) not in run_ids
        }
    )
    if other:
        return problem(
            OTHER_RUN,
            f"they were made in run {', '.join(other)}, and the control cites "
            f"{', '.join(sorted(run_ids))}; cite the run that made the calls",
        )
    return None


def unbroken_problem(
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    passing: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
) -> dict[str, str] | None:
    """Refuse a control whose port arrays are the ones the unbroken port passed with.

    *passing* is every passing cell the control is not tied away from: a control that names no cell
    is compared with all of the use's, so one cell's output paired with another's reference is
    refused. A defect that yields another cell's output has to be recorded cell by cell.
    """
    from bathos.parity.grader_kinds import _array_digest

    def digests(arrays: Mapping[str, Any]) -> dict[str, str]:
        return {k: _array_digest(v) for k, v in _typed(arrays).items()}

    if not ours_arrays or not passing:
        return None
    ours = digests(ours_arrays)

    def same(other: Mapping[str, str]) -> bool:
        # By output name, so that swapped outputs differ; renaming them alone breaks nothing.
        if len(ours) > 1 and set(ours) == set(other):
            return ours == other
        return sorted(ours.values()) == sorted(other.values())

    if same(digests(ref_arrays)) or any(same(digests(p[0])) for p in passing):
        return problem(
            NOT_BROKEN,
            "they are identical to port arrays that passed for this use; "
            "store what the defective port returned",
        )
    return None


def _records(calls: Any) -> list[Mapping[str, Any]]:
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        return []
    return [c for c in calls if isinstance(c, Mapping)]


def _typed(arrays: Mapping[str, Any]) -> dict[str, Any]:
    """Give two-byte void arrays, which is how stored bfloat16 decodes, their dtype back."""
    return {
        k: RawArray(dtype=BF16_DTYPE, shape=tuple(v.shape), data=v.tobytes())
        if getattr(getattr(v, "dtype", None), "kind", "") == "V" and v.dtype.itemsize == 2
        else v
        for k, v in arrays.items()
    }


def calls_problem(
    calls: Any,
    *,
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    use: Mapping[str, Any],
    sealed: SealedReference | None,
    loaded_files: Mapping[str, Any] | None,
    input_sha256: Any = None,
    stored_ref_arrays: Mapping[str, Any] | None = None,
    cell_id: str | None = None,
) -> dict[str, str] | None:
    """Check a control's recorded calls against its arrays; ``None`` when they fit.

    *stored_ref_arrays* are the whole stored reference arrays, when *ref_arrays* is one cell's slice.
    """
    from bathos.parity.grader_kinds import _matching_side_calls, check_g25_manifest

    ours_arrays, ref_arrays = _typed(ours_arrays), _typed(ref_arrays)
    records = _records(calls)
    if not records:
        return problem(NO_CALLS, record_hint(sealed is not None))
    # A recorded reference call is checked wherever there is one; only its absence relies on the dump.
    from_dump = sealed is not None and not any(c.get("side") == "reference" for c in records)
    crashed = _raised_problem(records, ("ours", "reference"), use)
    if crashed:
        return crashed
    res = check_g25_manifest(
        {"compared_calls": records, "input_sha256": input_sha256},
        ours_arrays=ours_arrays,
        ref_arrays=ref_arrays,
        dump_arrays=None,
        ref_dump_keys={},
        use=use,
        is_sealed_ref=from_dump,
        loaded_files=loaded_files,
    )
    flags = list(res.get("flags") or [])
    if not flags:
        if sealed is not None:
            stored = ref_arrays if stored_ref_arrays is None else stored_ref_arrays
            return sealed_reference_problem(stored, sealed, cell_id=cell_id)
        return None
    sides = ("ours",) if from_dump else ("ours", "reference")
    missing = [s for s in sides if not _matching_side_calls(records, s, input_sha=None)]
    if missing:
        detail = ", ".join(f"no call recorded with side={s!r}" for s in missing)
    else:
        detail = (
            f"{', '.join(flags)}: each compared call must return exactly the array the control stores"
        )
    return problem(CALLS_MISMATCH, f"{detail}; {record_hint(sealed is not None)}")


def per_input_calls_problem(
    calls: Any, *, sealed: bool, use: Mapping[str, Any]
) -> dict[str, str] | None:
    """A control that stores per-input statuses has no arrays; it still needs a call on each side run."""
    records = _records(calls)
    if not records:
        return problem(NO_CALLS, record_hint(sealed))
    sides = ("ours",) if sealed else ("ours", "reference")
    crashed = _raised_problem(records, ("ours", "reference"), use)
    if crashed:
        return crashed
    wanted = {"returned", "raised"} if use.get("rejects_with") else {"returned"}
    ran = {str(c.get("side", "")) for c in records if str(c.get("outcome", "")) in wanted}
    missing = [s for s in sides if s not in ran]
    if missing:
        return problem(
            CALLS_MISMATCH,
            ", ".join(f"no call recorded with side={s!r}" for s in missing)
            + f"; {record_hint(sealed)}",
        )
    return None


_INPUT_SLOT = "{input_sha256}"


def _per_input_members(
    members: dict[str, str], dump_arrays: Mapping[str, Any]
) -> list[dict[str, str]]:
    """*members* itself, or one map per corpus input when a member name holds ``{input_sha256}``."""
    template = next((m for m in members.values() if _INPUT_SLOT in m), None)
    if template is None:
        return [members]
    head, tail = template.split(_INPUT_SLOT, 1)
    digests = sorted(
        {
            name[len(head) : len(name) - len(tail)]
            for name in dump_arrays
            if name.startswith(head) and name.endswith(tail)
        }
    )
    return [{k: m.replace(_INPUT_SLOT, d) for k, m in members.items()} for d in digests]


def sealed_reference_problem(
    ref_arrays: Mapping[str, Any], sealed: SealedReference, *, cell_id: str | None = None
) -> dict[str, str] | None:
    """The control's reference arrays must be the dump members one cell compares, paired by name.

    With no *cell_id* any one cell of the use may be matched, but never a mix of cells.
    """
    from bathos.parity.grader_kinds import _array_digest
    from bathos.parity.sealed_dump import _raw_to_ndarray

    if sealed.arrays is None:
        return problem(REFERENCE_NOT_SEALED, "the sealed dump cannot be read")
    # The dump loader reads bfloat16 members as float32; a control may store either form.
    dump_arrays, ref_arrays = _typed(sealed.arrays), _typed(ref_arrays)
    ref_arrays = {
        k: _raw_to_ndarray(v) if isinstance(v, RawArray) and v.dtype == BF16_DTYPE else v
        for k, v in ref_arrays.items()
    }
    pairings = (
        [sealed.cells[cell_id]]
        if cell_id is not None and cell_id in sealed.cells
        else list(sealed.cells.values())
    ) or [None]
    wanted: list[str] = []
    for members in pairings:
        named = dict(members) if members else {k: k for k in sorted(dump_arrays)}
        wanted.append(", ".join(f"{k} = dump member {m}" for k, m in named.items()))
    requirements = [
        required
        for members in pairings
        for required in _per_input_members(
            dict(members) if members else {k: k for k in sorted(dump_arrays)}, dump_arrays
        )
    ]
    for required in requirements:
        stored = dict(ref_arrays)
        # An array stored as ref__<cell> has no name; it pairs only with a cell of one member.
        if len(required) == 1 and list(stored) == ["value"]:
            stored = {next(iter(required)): stored["value"]}
        if set(stored) == set(required) and all(
            member in dump_arrays and _array_digest(stored[k]) == _array_digest(dump_arrays[member])
            for k, member in required.items()
        ):
            return None
    return problem(
        REFERENCE_NOT_SEALED,
        f"store exactly {' or '.join(dict.fromkeys(wanted))}, each whole member as read from the "
        "dump (bathos.parity.sealed_dump.load_sealed_dump_arrays); a sliced, cast or otherwise "
        "derived reference needs the whole member plus a cell_slice_spec, or its own sealed dump"
        + (" ({input_sha256} stands for one corpus input's digest)" if any(_INPUT_SLOT in w for w in wanted) else ""),
    )
