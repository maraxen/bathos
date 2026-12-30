"""Input-store read and verification API (WP49b).

A result records which of the inputs its evidence names the store held when it was graded
(``grade_inputs.inputs_held`` and ``inputs_not_held``). An input can be named by digest only, so
only one that was held can be called lost.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bathos.parity.schema import is_sha256_hex
from bathos.parity.store import ParityStore

#: Where a result records what the store held.
PRESENCE_FIELDS = ("inputs_held", "inputs_not_held")


class InputStoreError(RuntimeError):
    """Raised when an input blob in the parity store is missing or fails verification."""


@dataclass(frozen=True)
class InputDescriptor:
    """Descriptor for an input artifact cited by ``cell_evidence.v1`` or T3 manifest."""

    sha256: str
    dtype: str | None = None
    shape: tuple[int, ...] | None = None
    declared_span: str | None = None
    present: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "dtype": self.dtype,
            "shape": list(self.shape) if self.shape is not None else None,
            "declared_span": self.declared_span,
            "status": "present" if self.present else "absent",
        }


def put_input_bytes(
    store: ParityStore,
    data: bytes,
    *,
    dtype: str | None = None,
    shape: Sequence[int] | None = None,
    declared_span: str | None = None,
) -> InputDescriptor:
    """Store raw input bytes content-addressed in *store* and return its descriptor."""
    digest = store.put_bytes(data)
    return InputDescriptor(
        sha256=digest,
        dtype=dtype,
        shape=tuple(int(d) for d in shape) if shape is not None else None,
        declared_span=declared_span,
        present=True,
    )


def read_and_verify_input(store: ParityStore, expected_sha256: str) -> bytes:
    """Read input bytes for *expected_sha256* from *store* and verify content digest."""
    try:
        data = store.get_bytes(expected_sha256)
    except Exception as exc:
        raise InputStoreError(f"Input {expected_sha256} unavailable or corrupt: {exc}") from exc
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256.lower():
        raise InputStoreError(
            f"Input digest mismatch for {expected_sha256}: got {actual}"
        )
    return data


def named_inputs(manifests: Iterable[Mapping[str, Any]]) -> set[str]:
    """The input digests that *manifests* name."""
    found: set[str] = set()
    for manifest in manifests:
        sides = manifest.get("input_sha256")
        for side in sides.values() if isinstance(sides, Mapping) else ():
            found.update(str(s).strip().lower() for s in side or ())
        per_input = manifest.get("per_input")
        if isinstance(per_input, Mapping):
            found.update(str(s).strip().lower() for s in per_input)
    return {s for s in found if is_sha256_hex(s)}


def input_state(store: ParityStore, sha256: str) -> str:
    """``"held"``, ``"missing"`` or ``"altered"``."""
    try:
        store.get_bytes(sha256)
    except FileNotFoundError:
        return "missing"
    except (OSError, RuntimeError, ValueError):
        return "altered"
    return "held"


def held_in(result: Any) -> set[str]:
    """The inputs *result* says the store held."""
    inputs = result.get("grade_inputs") if isinstance(result, Mapping) else None
    held = inputs.get("inputs_held") if isinstance(inputs, Mapping) else None
    return {str(s) for s in held} if isinstance(held, list) else set()


def input_record(store: ParityStore, named: set[str], earlier: set[str]) -> dict[str, list[str]]:
    """The keys a fresh grade records. One an *earlier* result held stays held when it is gone."""
    held = {s for s in named if s in earlier or input_state(store, s) == "held"}
    out = {"inputs_held": sorted(held), "inputs_not_held": sorted(named - held)}
    return {key: value for key, value in out.items() if value}


def presence_problem(recorded: Mapping[str, Any], named: set[str]) -> str:
    """Why the two lists of *recorded* are not what a grade writes about *named*, or ``""``.

    Both are absent only when the evidence names no input.
    """
    held, absent = (recorded.get(key, []) for key in PRESENCE_FIELDS)
    well_formed = all(
        isinstance(v, list) and all(isinstance(s, str) for s in v) and v == sorted(set(v))
        for v in (held, absent)
    ) and all(recorded[key] for key in PRESENCE_FIELDS if key in recorded)
    if well_formed and {*held, *absent} == named and not set(held) & set(absent):
        return ""
    return (
        "does not list the inputs its evidence names, each once, in grade_inputs.inputs_held or "
        "inputs_not_held"
    )


def lost_inputs(
    store: ParityStore, named: set[str], held: set[str], withheld: Collection[str]
) -> list[str]:
    """One sentence per input that was held and is gone, or is stored with other bytes.

    A *withheld* input may be missing; no input may be altered.
    """
    out = []
    for sha in sorted(named):
        state = input_state(store, sha)
        path = store.blob_path(sha)
        if state == "altered":
            out.append(
                f"input {sha} is altered in the parity store: the bytes at {path} do not have this "
                f"sha256. Restore it: remove that file, then copy the original input file to {path}"
            )
        elif state == "missing" and sha in held and sha not in withheld:
            out.append(
                f"input {sha} was in the parity store when this record was graded and is missing. "
                f"Restore it: copy the original input file (same bytes) to {path}"
            )
    if out:
        out[-1] += "; or import the record's bundle into a fresh parity store."
    return out


def not_held_note(result: Mapping[str, Any]) -> str | None:
    """A neutral line for a result whose evidence names inputs the store did not hold."""
    inputs = result.get("grade_inputs")
    absent = inputs.get("inputs_not_held") if isinstance(inputs, Mapping) else None
    if not absent:
        return None
    total = len(absent) + len(held_in(result))
    named = ", ".join(str(s)[:12] for s in absent[:3]) + (", ..." if len(absent) > 3 else "")
    return (
        f"{len(absent)} of {total} inputs are named by digest only: the store did not hold "
        f"their bytes when this result was graded, so they cannot be checked ({named})"
    )
