"""Whether a sealed dump's reference values are what the recorded calls of the reference returned.

The records of a dump show which code of the reference ran. They cover a stored array only when one of
those calls returned it. Records of ``score`` beside the output of ``score2`` cover nothing of
``score2``. Judged from the digests in the dump alone, one stored array at a time: nothing here takes a
cast, a slice or a stack of a returned array for that array.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any

import numpy as np

from bathos.parity.compared_call import MAX_OUTPUT_ARRAYS
from bathos.parity.evidence import _expected_output_digests_from_descriptors

_MAX_NAMED = 3
_INPUT = "{input_sha256}"

#: For every line that advises a new sealed dump. A declaration that names another dump at the same
#: upstream commit is an amendment, and no claim takes an amended record.
KEEPS = "A record that passes, and its claims, stay valid with this line."
NEW_DUMP = (
    "Declare the new dump in a new record, with its own record_id, cells, control, grade, "
    "registration and claim. Do not put it into this record: claims refuse a record whose dump was "
    "replaced."
)


def is_blank(value: Any) -> bool:
    """Whether an array is empty, or all zeros, ones or NaN: what unrelated functions return too.

    Judged by value, so -0.0 is zero and every NaN is NaN. An array that cannot be read is blank.
    """
    if value is None:
        return True
    array = np.asarray(value) if isinstance(value, np.ndarray) else None
    if array is None:  # text
        return 0 in getattr(value, "shape", ())
    if array.size == 0:
        return True
    if array.dtype.kind not in "biufc":
        return False
    first = array.flat[0]  # nearly always enough
    if first != first:
        return bool(np.isnan(array).all())
    return bool(first in (0, 1) and (array == first).all())


def _declared(declaration: Mapping[str, Any], members: Collection[str]) -> set[str]:
    """The members of the dump that some cell of the record compares."""
    out: set[str] = set()
    for cell in declaration.get("cell_plan") or ():
        named = cell.get("reference_members")
        if not isinstance(named, Mapping) or not named:
            continue  # such a cell compares all of them, and says so itself
        for value in named.values():
            for key in value.values() if isinstance(value, Mapping) else (value,):
                if _INPUT in str(key):
                    pattern = re.escape(str(key)).replace(re.escape(_INPUT), "[0-9a-f]{64}")
                    out |= {m for m in members if re.fullmatch(pattern, m)}
                else:
                    out.add(str(key))
    return out & set(members)


def _names(keys: Iterable[str]) -> str:
    names = sorted(keys)
    more = [f"{len(names) - _MAX_NAMED} more"] if len(names) > _MAX_NAMED else []
    return ", ".join(names[:_MAX_NAMED] + more)


def _counted(keys: Collection[str]) -> str:
    return f"{len(keys)} stored array{'' if len(keys) == 1 else 's'} ({_names(keys)})"


def _matches(
    calls: Sequence[Mapping[str, Any]], members: Mapping[str, Mapping[str, Any]], compared: set[str]
) -> dict[str, list[int]]:
    """For each member, the calls that returned it: by its own digest, or by that of a whole output."""
    each: dict[str, list[int]] = {}
    whole: dict[str, list[int]] = {}
    for i, call in enumerate(calls):
        if call.get("outcome") != "returned":
            continue
        arrays = call.get("output_arrays")
        held = arrays.get("sha256s") if isinstance(arrays, Mapping) else None
        for sha in held if isinstance(held, list) else ():
            each.setdefault(str(sha), []).append(i)
        whole.setdefault(str(call.get("output_sha256")), []).append(i)
    out = {key: list(each.get(str(m.get("canonical_digest")), ())) for key, m in members.items()}

    cases: dict[str, dict[str, Mapping[str, Any]]] = {}
    for key, meta in members.items():
        case, _, name = key.rpartition("/")
        cases.setdefault(case, {})[name] = meta
    for case, held_there in cases.items():
        prefix = f"{case}/" if case else ""
        groups = [[name] for name in held_there]
        groups += [list(held_there), [n for n in held_there if prefix + n in compared]]
        for group in groups:
            digests = _expected_output_digests_from_descriptors({n: held_there[n] for n in group})
            for i in {i for d in digests for i in whole.get(d, ())}:
                for name in group:
                    out[prefix + name].append(i)
    return out


def _function(call: Mapping[str, Any], index: int) -> tuple[Any, ...]:
    """What tells the function of a call from others: name, file, and for a lambda its place there."""
    entry = call.get("entry") or {}
    name = str(entry.get("qualname") or "")
    if "<lambda>" in name and not entry.get("at"):
        return (index,)
    return name, entry.get("file_sha256"), entry.get("at")


def untied_outputs(
    calls: Sequence[Mapping[str, Any]],
    dump: Mapping[str, Any],
    declaration: Mapping[str, Any],
    compared: Collection[str] | None,
    stored: Callable[[str], Any],
) -> str:
    """Why the recorded *calls* do not cover what a cell compares with, or "" when they do.

    *compared* are the members of the dump that the cell compares, and None is every member. The text
    names those of the whole record, so that cells with the same fault share one line. *stored* gives
    the values of a member, or None.
    """
    members = {str(k): m for k, m in (dump.get("members") or {}).items() if isinstance(m, Mapping)}
    here = set(members) if compared is None else set(compared) & set(members)
    if not here:
        return ""
    start = "whether an unmodified copy of the reference ran could not be checked: "
    write = "write a new dump with the records of all these calls."
    if any("outcome" not in call for call in calls):
        return (
            f"{start}the sealed dump does not record what the recorded calls of the reference returned, "
            "because it was written by an older bathos, so whether they made the stored values is not "
            f"known. {KEEPS} To have it checked, write a new dump with this version. {NEW_DUMP} Records that "
            "were kept as a file can be used again if each call returned one NumPy array of numbers, "
            "or a mapping of such arrays, if the dump holds all of them under the same names and the "
            "record compares all of them. Otherwise record the calls again too."
        )
    everywhere = here | _declared(declaration, members)
    made = _matches(calls, members, everywhere)
    functions = [_function(call, i) for i, call in enumerate(calls)]
    blanks: dict[str, bool] = {}

    def blank_member(key: str) -> bool:
        if key not in blanks:
            blanks[key] = is_blank(stored(key))
        return blanks[key]

    def given(key: str, call: Mapping[str, Any]) -> bool:
        """Whether the call was given this array and returned it unchanged."""
        inputs = (call.get("output_arrays") or {}).get("inputs") or ()
        return members[key].get("canonical_digest") in inputs

    # An equal blank array shows nothing by itself: a function counts once another value that it made
    # is stored.
    known = {
        functions[i]
        for key, found in made.items()
        for i in found
        if not given(key, calls[i]) and not blank_member(key)
    }
    missing = {key for key in everywhere if not made[key]}
    blank = {key for key in everywhere - missing if not known & {functions[i] for i in made[key]}}
    blank = {key for key in blank if blank_member(key)}
    parts: list[str] = []
    if here & missing:
        ran = _names(
            {str((c.get("entry") or {}).get("qualname") or "without a name") for c in calls}
        )
        parts.append(
            f"no recorded call of the reference ({ran}) returned {_counted(missing)} that this record "
            f"compares, so a copy of the function that made them would not be noticed. {KEEPS} To have it "
            'checked, call the reference through compared_call(side="reference") for every function and '
            f"case, store what it returned, and {write} {NEW_DUMP} If the script changes an output before it is "
            "stored, such as a cast, a stack, a slice or a copy to the host, record one named function "
            "that calls the reference and returns the arrays as they are stored. If a named array is an "
            "input, leave it out of reference_members."
        )
        returned = [call for call in calls if call.get("outcome") == "returned"]
        if any("output_arrays" not in call for call in returned):
            parts.append(
                "Some records are from an older bathos and hold one digest for a whole output. That "
                "is enough only for one NumPy array of numbers, or a mapping of such arrays that "
                "the dump holds and the record compares, all under the same names: record the "
                "other calls again."
            )
        held = [call.get("output_arrays") or {} for call in returned]
        if any(h.get("truncated") for h in held):
            parts.append(
                f"Of some outputs not all arrays were recorded, because one call keeps "
                f"{MAX_OUTPUT_ARRAYS} at most: return fewer arrays in one call."
            )
        if any(h.get("status") == "partial" and not h.get("truncated") for h in held):
            parts.append(
                "Of some outputs not every value could be recorded: an object of an unknown type, an "
                "array on a device, or a list that is not one array of numbers. Return those as host "
                "arrays."
            )
    if here & blank:
        parts.append(
            f"{'also, ' if parts else ''}{_counted(blank)} equal what a recorded call returned, but each "
            "is empty, all zeros, all ones or all NaN, which other functions return too, and no other "
            f"stored array is from the same function. {KEEPS} To have it checked, add a case for which the "
            f"function returns something else, and {write} {NEW_DUMP} If it never does, this stays unknown."
        )
    return (
        start + " ".join(p[0].upper() + p[1:] if i else p for i, p in enumerate(parts))
        if parts
        else ""
    )
