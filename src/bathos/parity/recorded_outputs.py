"""Whether a sealed dump's reference values are what the recorded calls of the reference returned.

The records of a dump show which code of the reference ran. They cover a stored array only when one of
those calls returned it. Records of ``score`` beside the output of ``score2`` cover nothing of
``score2``. Judged from the digests in the dump alone, one stored array at a time: nothing here takes a
cast, a slice or a stack of a returned array for that array.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from bathos.parity.evidence import _expected_output_digests_from_descriptors
from bathos.parity.npy_stdlib import BF16_DTYPE, DTYPE_SPECS

_MAX_NAMED = 3
_CHUNK = 1 << 20
_INPUT = "{input_sha256}"
#: One element as little-endian bytes: a quiet NaN.
_NAN = {"<f2": b"\x00\x7e", "<f4": b"\x00\x00\xc0\x7f", "<f8": b"\0\0\0\0\0\0\xf8\x7f"}
_NAN[BF16_DTYPE] = b"\xc0\x7f"
_ONE = {
    **{d: (1).to_bytes(size, "little") for d, (size, _f) in DTYPE_SPECS.items() if d[1] in "biu"},
    "<f2": b"\x00\x3c",
    "<f4": b"\x00\x00\x80\x3f",
    "<f8": b"\0\0\0\0\0\0\xf0\x3f",
    BF16_DTYPE: b"\x80\x3f",
}


@functools.lru_cache(maxsize=4096)
def _filled_digest(dtype: str, shape: tuple[int, ...], item: bytes) -> str:
    """The canonical digest of an array whose every element is *item*; hashed in pieces."""
    head = f"{dtype}\0{json.dumps(list(shape), separators=(',', ':'))}\0".encode()
    digest = hashlib.sha256(head)
    full, rest = divmod(math.prod(shape), _CHUNK)
    piece = item * _CHUNK if full else b""
    for _ in range(full):
        digest.update(piece)
    digest.update(item * rest)
    return digest.hexdigest()


def is_blank(meta: Mapping[str, Any]) -> bool:
    """Whether a stored array is empty, or all zeros, ones or NaN: what unrelated functions return too."""
    dtype, shape = str(meta.get("dtype")), tuple(int(d) for d in meta.get("shape") or ())
    if math.prod(shape) == 0:
        return True
    size = 2 if dtype == BF16_DTYPE else DTYPE_SPECS.get(dtype, (0, ""))[0]
    items = [bytes(size) if size else None, _ONE.get(dtype), _NAN.get(dtype)]
    return any(
        item is not None and _filled_digest(dtype, shape, item) == meta.get("canonical_digest")
        for item in items
    )


def _declared(declaration: Mapping[str, Any], members: Collection[str]) -> set[str]:
    """The members of the dump that some cell of the record compares."""
    out: set[str] = set()
    for cell in declaration.get("cell_plan") or ():
        named = cell.get("reference_members")
        if not isinstance(named, Mapping) or not named:
            return set(members)  # such a cell compares all of them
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


def untied_outputs(
    calls: Sequence[Mapping[str, Any]],
    dump: Mapping[str, Any],
    declaration: Mapping[str, Any],
    compared: Collection[str] | None,
) -> str:
    """Why the recorded *calls* do not cover what a cell compares with, or "" when they do.

    *compared* are the members of the dump that the cell compares, and None is every member. The text
    names those of the whole record, so that cells with the same fault share one line.
    """
    members = {str(k): m for k, m in (dump.get("members") or {}).items() if isinstance(m, Mapping)}
    here = set(members) if compared is None else set(compared) & set(members)
    if not here:
        return ""
    start = "whether an unmodified copy of the reference ran could not be checked: "
    declare = "write the dump with the records of all these calls and declare the new dump."
    if any("outcome" not in call for call in calls):
        return (
            f"{start}the sealed dump does not record what the recorded calls of the reference returned, "
            "because it was written by an older bathos, so whether they made the stored values is not "
            "known. Write the dump again with this version and declare the new dump. Records that were "
            "kept as a file can be used again if each call returned one array; otherwise record the "
            "calls again too."
        )
    everywhere = here | _declared(declaration, members)
    made = _matches(calls, members, everywhere)
    entries = [str((call.get("entry") or {}).get("qualname") or "") for call in calls]
    # An equal blank array shows nothing by itself: a function counts once another value of it is stored.
    known = {
        entries[i]
        for key, found in made.items()
        if found and not is_blank(members[key])
        for i in found
    }
    missing = {key for key in everywhere if not made[key]}
    blank = {key for key in everywhere - missing if not known & {entries[i] for i in made[key]}}
    blank = {key for key in blank if is_blank(members[key])}
    parts: list[str] = []
    if here & missing:
        ran = _names({name for name in entries if name})
        parts.append(
            f"no recorded call of the reference ({ran}) returned {_counted(missing)} that this record "
            "compares, so a copy of the function that made them would not be noticed. To have it "
            'checked, call the reference through compared_call(side="reference") for every function and '
            f"case, store what it returned, {declare} If the script changes an output before it is "
            "stored, such as a cast, a stack, a slice or a copy to the host, record one named function "
            "that calls the reference and returns the arrays as they are stored. If a named array is an "
            "input, leave it out of reference_members."
        )
        if any("output_arrays" not in call for call in calls):
            parts.append(
                "Some records are from an older bathos and hold one digest for a whole output: if such "
                "a call returned several arrays, record that call again."
            )
        if any((call.get("output_arrays") or {}).get("status") == "partial" for call in calls):
            parts.append(
                "Of some outputs not every value could be recorded: an object of an unknown type, an "
                "array on a device or a very long list. Return those as host arrays."
            )
    if here & blank:
        parts.append(
            f"{'also, ' if parts else ''}{_counted(blank)} equal what a recorded call returned, but each "
            "is empty, all zeros, all ones or all NaN, which other functions return too, and no other "
            "stored array is from the same function. To have it checked, add a case for which the "
            f"function returns something else, {declare} If it never does, this stays unknown."
        )
    return (
        start + " ".join(p[0].upper() + p[1:] if i else p for i, p in enumerate(parts))
        if parts
        else ""
    )
