"""Shape and number type of the port's outputs beside the reference's (G10).

A metric that broadcasts or flattens can call a wrong shape equal, so the grader compares the shapes
itself: another shape fails the cell unless the use names that output in ``shape_exceptions``. Another
number type passes where the metric accepts it, and the result says so.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.npy_stdlib import BF16_DTYPE, STRING_DTYPE, StringArray

SHAPE_MISMATCH_FLAG = "shape_mismatch"
#: Kinds whose comparison is not element by element; the others fail on shape and dtype themselves.
FORM_KINDS = frozenset({"association", "distributional", "approximate", "behavioural"})


def shape_exceptions(use: Mapping[str, Any]) -> dict[str, str]:
    """The outputs that may have another shape than the reference's, with the declared reason."""
    raw = use.get("shape_exceptions")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return {}
    return {
        str(e["output"]): str(e.get("reason") or "")
        for e in raw
        if isinstance(e, Mapping) and e.get("output")
    }


def _dtype_name(raw: str) -> str:
    if raw == STRING_DTYPE:
        return "text"
    if raw == BF16_DTYPE:
        return "bfloat16"
    import numpy as np

    try:
        dtype = np.dtype(raw)
    except TypeError:
        return raw
    return "text" if dtype.kind in "USTO" else dtype.name


def _form(value: Any, dtype: str | None) -> tuple[tuple[int, ...], str]:
    if isinstance(value, StringArray):
        return tuple(int(d) for d in value.shape), "text"
    import numpy as np

    arr = np.asarray(value)
    return arr.shape, _dtype_name(dtype or arr.dtype.str)


def _same_shape(kind: str, ours: tuple[int, ...], ref: tuple[int, ...]) -> bool:
    if ours == ref:
        return True
    # Two samples may differ in size, along the first axis only.
    return (
        kind == "distributional"
        and len(ours) == len(ref) >= 1
        and ours[1:] == ref[1:]
    )


def compare_output_form(
    kind: str,
    use: Mapping[str, Any],
    ours_batches: Sequence[Mapping[str, Any]],
    ref_batches: Sequence[Mapping[str, Any]],
    *,
    ours_dtypes: Sequence[Mapping[str, str]] = (),
    ref_dtypes: Sequence[Mapping[str, str]] = (),
) -> dict[str, list[dict[str, Any]]]:
    """The outputs whose shape or number type differs, under ``shape`` and ``dtype``.

    The stored number types of each batch are given beside it, as loading widens bfloat16.
    """
    if kind not in FORM_KINDS:
        return {}
    allowed = shape_exceptions(use)
    shapes: list[dict[str, Any]] = []
    dtypes: list[dict[str, Any]] = []
    for idx, (ours, ref) in enumerate(zip(ours_batches, ref_batches, strict=False)):
        ours_dt = ours_dtypes[idx] if idx < len(ours_dtypes) else {}
        ref_dt = ref_dtypes[idx] if idx < len(ref_dtypes) else {}
        for name in sorted(set(ours) & set(ref)):
            o_shape, o_dtype = _form(ours[name], ours_dt.get(name))
            r_shape, r_dtype = _form(ref[name], ref_dt.get(name))
            if not _same_shape(kind, o_shape, r_shape):
                item: dict[str, Any] = {
                    "output": name,
                    "ours": list(o_shape),
                    "reference": list(r_shape),
                }
                if name in allowed:
                    item["declared_reason"] = allowed[name]
                if item not in shapes:
                    shapes.append(item)
            if o_dtype != r_dtype:
                item = {"output": name, "ours": o_dtype, "reference": r_dtype}
                if item not in dtypes:
                    dtypes.append(item)
    return {k: v for k, v in (("shape", shapes), ("dtype", dtypes)) if v}


def merge_output_forms(forms: Sequence[Any]) -> dict[str, list[dict[str, Any]]]:
    """The differences of several runs of one cell, each once."""
    out: dict[str, list[dict[str, Any]]] = {}
    for form in forms:
        for key, items in (form or {}).items():
            seen = out.setdefault(key, [])
            seen.extend(i for i in items if i not in seen)
    return out


def has_undeclared_shape(form: Mapping[str, Any] | None) -> bool:
    """Whether an output has another shape and the use does not allow it."""
    return any("declared_reason" not in item for item in (form or {}).get("shape") or ())


def _shape(dims: Sequence[int]) -> str:
    return str(tuple(dims))


def form_problem_texts(cell: Mapping[str, Any]) -> list[str]:
    """What a cell that did not pass says about shapes and number types that differ."""
    form = cell.get("output_form") or {}
    texts = [
        f"output `{i['output']}` has shape {_shape(i['ours'])} in the port and "
        f"{_shape(i['reference'])} in the reference"
        for i in form.get("shape") or ()
        if "declared_reason" not in i
    ]
    texts += [
        f"output `{i['output']}` is {i['ours']} in the port and {i['reference']} in the reference"
        for i in form.get("dtype") or ()
    ]
    return texts


def output_form_lines(cells: Sequence[Mapping[str, Any]]) -> list[str]:
    """One "cannot establish" line per use and difference, for cells that did not fail."""
    found: dict[tuple[str, str], list[str]] = {}
    for cell in cells:
        if cell.get("verdict") not in ("pass", "inconclusive"):
            continue
        uid = str(cell.get("use_id"))
        form = cell.get("output_form") or {}
        texts = [
            f"that output `{i['output']}` has the reference's shape: it is {_shape(i['ours'])} in "
            f"the port and {_shape(i['reference'])} in the reference. The declaration allows "
            f'another shape for it, with the reason "{i["declared_reason"]}"'
            for i in form.get("shape") or ()
            if "declared_reason" in i
        ]
        texts += [
            f"that output `{i['output']}` has the reference's number type: it is {i['ours']} in "
            f"the port and {i['reference']} in the reference"
            for i in form.get("dtype") or ()
        ]
        for text in texts:
            found.setdefault((uid, text), []).append(str(cell.get("cell_id"))[:12])
    lines = []
    for (uid, text), ids in found.items():
        named = ", ".join(f"`{i}`" for i in ids[:3])
        more = f" and {len(ids) - 3} more" if len(ids) > 3 else ""
        noun = "cell" if len(ids) == 1 else "cells"
        lines.append(f"`{uid}`: {text} ({noun} {named}{more}).")
    return lines
