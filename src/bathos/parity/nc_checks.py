"""When a G23 negative control counts as having run (debt 4440).

A control counts only when it cites a finished run and carries recorded calls (``compared_call``) that
produced the arrays it stores. Under a sealed reference the reference side is the sealed dump, so only
the port's call is required, and the control's reference arrays must then be members of the dump. A
control that also records a reference call (such as its reading of the dump) has both sides checked
against their records, as before.

None of this proves that the code ran: a call record is written by the caller. It refuses a control
that records nothing, or whose records do not fit what it stores.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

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

_PHRASES = {
    NO_CONTROL: "no control is recorded",
    UNREADABLE: "the control's stored record cannot be read",
    RUN_NOT_FINISHED: "the control does not cite a finished run",
    CRASHED: "the control crashed",
    DEFECT_OUTSIDE: "the planted defect is not in the implementation",
    ACTOR_NOT_INDEPENDENT: "the control's actor is not shown to differ from the metric chooser",
    NO_CALLS: "the control has no recorded call",
    CALLS_MISMATCH: "the control's recorded calls do not match what it stores",
    REFERENCE_NOT_SEALED: "the control's reference arrays are not the sealed reference",
    DID_NOT_FAIL: "the control did not fail the use's metric",
}


@dataclass(frozen=True)
class SealedReference:
    """The sealed dump one use's control is held to. *arrays* is ``None`` if the dump cannot be read."""

    arrays: Mapping[str, Any] | None
    member_keys: Collection[str] = ()


def load_sealed_reference(
    store: Any, declaration: Mapping[str, Any]
) -> dict[str, SealedReference] | None:
    """Per use id, the sealed reference of *declaration*; ``None`` if its reference is not sealed."""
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
    members: dict[str, set[str]] = {}
    for cell in declaration.get("cell_plan") or ():
        rm = cell.get("reference_members") if isinstance(cell, Mapping) else None
        if isinstance(rm, Mapping):
            members.setdefault(str(cell.get("use_id", "")), set()).update(map(str, rm.values()))
    uses = [str(u.get("id", "")) for u in declaration.get("use") or () if isinstance(u, Mapping)]
    return {u: SealedReference(arrays, members.get(u, set())) for u in uses}


def problem(reason: str, detail: str = "") -> dict[str, str]:
    """One reason a control does not count, as stored in the result."""
    phrase = _PHRASES.get(reason, reason)
    return {"reason": reason, "detail": f"{phrase}: {detail}" if detail else phrase}


def _record_hint(sealed: bool) -> str:
    ours = (
        "run the control's code inside compared_call(side='ours') and pass its records "
        "(--compared-calls, or compared_calls=)"
    )
    if sealed:
        return ours + "; store the sealed dump members as the reference arrays (no reference call needed)"
    return ours + "; record the reference the same way with side='reference'"


def _records(calls: Any) -> list[Mapping[str, Any]]:
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        return []
    return [c for c in calls if isinstance(c, Mapping)]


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
) -> dict[str, str] | None:
    """Check a control's recorded calls against its arrays; ``None`` when they fit.

    *stored_ref_arrays* are the whole stored reference arrays, when *ref_arrays* is one cell's slice.
    """
    from bathos.parity.grader_kinds import _matching_side_calls, check_g25_manifest

    records = _records(calls)
    if not records:
        return problem(NO_CALLS, _record_hint(sealed is not None))
    # A recorded reference call is checked wherever there is one; only its absence relies on the dump.
    from_dump = sealed is not None and not any(c.get("side") == "reference" for c in records)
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
        if from_dump and sealed is not None:
            stored = ref_arrays if stored_ref_arrays is None else stored_ref_arrays
            return sealed_reference_problem(stored, sealed)
        return None
    sides = ("ours",) if from_dump else ("ours", "reference")
    missing = [s for s in sides if not _matching_side_calls(records, s, input_sha=None)]
    if missing:
        detail = ", ".join(f"no call recorded with side={s!r}" for s in missing)
    else:
        detail = (
            f"{', '.join(flags)}: each compared call must return exactly the array the control stores"
        )
    return problem(CALLS_MISMATCH, f"{detail}; {_record_hint(sealed is not None)}")


def per_input_calls_problem(calls: Any, *, sealed: bool) -> dict[str, str] | None:
    """A control that stores per-input statuses has no arrays; it still needs a call on each side run."""
    records = _records(calls)
    if not records:
        return problem(NO_CALLS, _record_hint(sealed))
    sides = ("ours",) if sealed else ("ours", "reference")
    ran = {
        str(c.get("side", "")) for c in records if str(c.get("outcome", "")) in {"returned", "raised"}
    }
    missing = [s for s in sides if s not in ran]
    if missing:
        return problem(
            CALLS_MISMATCH,
            ", ".join(f"no call recorded with side={s!r}" for s in missing)
            + f"; {_record_hint(sealed)}",
        )
    return None


def sealed_reference_problem(
    ref_arrays: Mapping[str, Any], sealed: SealedReference
) -> dict[str, str] | None:
    """With no reference call, each control reference array must be one of the use's dump members."""
    from bathos.parity.grader_kinds import _array_digest

    dump_arrays = sealed.arrays
    if dump_arrays is None:
        return problem(REFERENCE_NOT_SEALED, "the sealed dump cannot be read")
    keys = [k for k in sealed.member_keys if k in dump_arrays] or list(dump_arrays)
    allowed = {_array_digest(dump_arrays[k]) for k in keys}
    other = sorted(k for k, v in ref_arrays.items() if _array_digest(v) not in allowed)
    if other:
        return problem(
            REFERENCE_NOT_SEALED,
            f"{', '.join(other)} differ from the sealed dump members of this use; "
            "store them as read from the dump (load_sealed_dump_arrays)",
        )
    return None
