"""The sha256 of the evidence files a grade read that no other record holds.

A negative control is kept as an active file and as a snapshot named after its run; a run made by
``parity-run`` is known only by its ingest receipt. A verdict does not depend on every field of
them, so an edit that leaves the verdict alone is found only by the file's hash.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.parity.control_choice import control_stem
from bathos.parity.receipts import receipt_files_by_run
from bathos.parity.store import validate_safe_store_segment

PINS_FIELD = "evidence_files_sha256"
CONTROLS = "negative_controls"
RECEIPTS = "standalone_runs"
_ARRAYS = ".arrays.npz"

CONTROLS_NOT_PINNED = (
    "negative control files: this result was graded before a grade recorded their sha256, so an "
    "edit made to both stored copies of a control would not be noticed"
)
RECEIPTS_NOT_PINNED = (
    "ingest receipts: this result was graded before a grade recorded their sha256, so an edit to "
    "one that leaves the verdicts alone would not be noticed"
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path) -> Mapping[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, Mapping) else {}


def _run_ids(inputs: Mapping[str, Any]) -> dict[str, list[str]]:
    """``use id -> the control runs`` a grade used, those of the first declaration included."""
    out: dict[str, list[str]] = {}
    for key in ("nc_run_ids_by_use", "first_nc_run_ids_by_use"):
        by_use = inputs.get(key)
        for use_id, run_ids in (by_use if isinstance(by_use, Mapping) else {}).items():
            if isinstance(run_ids, (list, tuple)):
                out.setdefault(str(use_id), []).extend(str(r) for r in run_ids)
    return out


def _with_arrays(path: Path) -> list[Path]:
    arrays = path.with_name(path.name.removesuffix(".json") + _ARRAYS)
    return [path, arrays] if arrays.is_file() else [path]


def _control_files(folder: Path, inputs: Mapping[str, Any]) -> list[Path]:
    """The snapshots of the controls used; the active file of one that never had a snapshot."""
    found: list[Path] = []
    for use_id, run_ids in _run_ids(inputs).items():
        use = use_id.replace("/", "_")
        active = [
            p
            for p in folder.glob("*.json")
            if p.name == f"{use}.json" or p.name.startswith(f"{use}__")
        ]
        for run_id in dict.fromkeys(run_ids):
            end = f".{run_id}.json"
            snapshots = [
                p
                for p in folder.glob("*.json")
                if p.name.endswith(end)
                and (p.name == use + end or p.name.startswith(f"{use}__"))
            ]
            held = {p.name.removesuffix(end) for p in snapshots}
            for path in active:
                obj = _json(path)
                named = str(obj.get("nc_run_id") or obj.get("run_id") or "").strip()
                if path.name.removesuffix(".json") not in held and named == run_id:
                    snapshots.append(path)
            for path in snapshots:
                found.extend(_with_arrays(path))
    return found


def evidence_file_pins(
    store_root: Path, record_id: str, inputs: Mapping[str, Any], run_ids: Iterable[str]
) -> dict[str, dict[str, str]]:
    """What a grade with *inputs* (its ``grade_inputs``) that cites *run_ids* pins."""
    folder = store_root / CONTROLS / validate_safe_store_segment(record_id, "record_id")
    controls = {p.name: _sha(p) for p in _control_files(folder, inputs)}
    by_run = receipt_files_by_run(store_root, record_id)
    cited = {*run_ids, *(r for ids in _run_ids(inputs).values() for r in ids)}
    receipts = {rid: _sha(by_run[rid]) for rid in cited if rid in by_run}
    pins = {CONTROLS: dict(sorted(controls.items())), RECEIPTS: dict(sorted(receipts.items()))}
    # Controls that were used are named even when no file is left, so that the key is never absent.
    return {k: files for k, files in pins.items() if files or (k == CONTROLS and any(_run_ids(inputs).values()))}


def _bad_active_copy(folder: Path, name: str, run_ids: Collection[str]) -> str | None:
    """What is wrong with the active copy of the pinned snapshot *name*, if anything.

    A control recorded again replaces the active copy, together with a snapshot of its own. That
    is no damage, so it is not reported here: `newer_controls` says that the result is out of date.
    """
    stem = next(
        (name.removesuffix(f".{r}.json") for r in run_ids if name.endswith(f".{r}.json")), None
    )
    if stem is None:  # the arrays (checked with their JSON), or an active file itself
        return None
    active = folder / f"{stem}.json"
    if not active.is_file():
        return f"the active copy {active} is missing"
    snapshot = folder / f"{stem}.{_json(active).get('nc_run_id') or 'unknown'}.json"
    pairs = [(active, snapshot)]
    arrays = snapshot.with_name(snapshot.stem + _ARRAYS)
    # A control recorded again without arrays leaves the arrays of the one before it in place.
    if arrays.is_file() or _json(active).get("has_npz") is not False:
        pairs.append((folder / (stem + _ARRAYS), arrays))
    for copy, original in pairs:
        if copy.is_file() != original.is_file() or (
            copy.is_file() and _sha(copy) != _sha(original)
        ):
            return f"the active copy {copy} is not the snapshot {original} of the run it names"
    return None


def _replaced_by(folder: Path, name: str, run_ids: Collection[str]) -> tuple[str, bool]:
    """``(run id, certain)`` of the control recorded over the pinned active file *name*.

    A control stored before snapshots were kept has no other copy. ``("", False)`` when *name* is
    a snapshot, or still names a run of the grade. Certain with a snapshot of the same bytes: only
    recording a control writes both.
    """
    stem = name.removesuffix(_ARRAYS).removesuffix(".json")
    if any(stem.endswith(f".{r}") for r in run_ids):
        return "", False
    active = folder / f"{stem}.json"
    run_id = str(_json(active).get("nc_run_id") or _json(active).get("run_id") or "").strip()
    if not run_id or run_id in run_ids:
        return "", False
    snapshot = folder / f"{stem}.{run_id}.json"
    return run_id, snapshot.is_file() and _sha(snapshot) == _sha(active)


def control_problems(
    store_root: Path,
    record_id: str,
    inputs: Mapping[str, Any],
    replaced: list[NewerControl] | None = None,
) -> list[str]:
    """Each stored control file that is not the one a grade with *inputs* read.

    A control that a newer one replaced in the normal way goes to *replaced*: that is no damage.
    """
    pins = (inputs.get(PINS_FIELD) or {}).get(CONTROLS) or {}
    folder = store_root / CONTROLS / validate_safe_store_segment(record_id, "record_id")
    run_ids = {r for ids in _run_ids(inputs).values() for r in ids}
    out: list[str] = []
    for name, sha in sorted(pins.items()):
        path = folder / validate_safe_store_segment(name, "negative control file name")
        changed = not path.is_file() or _sha(path) != sha
        newer, certain = _replaced_by(folder, name, run_ids) if changed else ("", False)
        if newer and certain and replaced is not None:
            if newer not in {c.run_id for c in replaced}:
                stem = name.removesuffix(_ARRAYS).removesuffix(".json")
                use_id, _sep, nc_id = stem.partition("__")
                obj = _json(folder / f"{stem}.json")
                use_id = str(obj.get("use_id") or use_id)
                graded = tuple(_run_ids(inputs).get(use_id) or ())
                replaced.append(NewerControl(use_id, str(obj.get("nc_id") or nc_id), newer, graded))
            continue
        if newer:
            out.append(
                f"negative control file {path} is not the one the result was graded with. It names "
                f"run {newer}: an older bathos may have recorded a new control there. If it did, "
                "grade again, and nothing else is needed. If it did not, the file was changed"
            )
        elif not path.is_file():
            out.append(f"negative control file {path} is missing")
        elif (now := _sha(path)) != sha:
            out.append(
                f"negative control file {path} is not the one the result was graded with "
                f"(sha256 {now[:12]}, recorded {str(sha)[:12]})"
            )
        elif bad := _bad_active_copy(folder, name, run_ids):
            out.append(f"negative control: {bad}")
    return out


@dataclass(frozen=True)
class NewerControl:
    """An active control that is not the one a result was graded with."""

    use_id: str
    nc_id: str
    run_id: str
    graded_run_ids: tuple[str, ...]

    def __str__(self) -> str:
        name = f" ({self.nc_id})" if self.nc_id else ""
        graded = (
            f"graded with run {', '.join(self.graded_run_ids)}"
            if self.graded_run_ids
            else "graded without a control"
        )
        return f"of use '{self.use_id}'{name} was recorded from run {self.run_id} ({graded})"


def _declared_controls(use: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """``(name, control)`` of each control of one declared use; a single one has no name."""
    many = use.get("negative_controls")
    if isinstance(many, (list, tuple)):
        return [(str(c.get("id") or "").strip(), c) for c in many if isinstance(c, Mapping)]
    one = use.get("negative_control")
    return [("", one if isinstance(one, Mapping) else {})]


#: Runs whose control the grade could not order against the one that counts, by file stem.
UNORDERED_FIELD = "nc_runs_unordered"


def declared_control_stems(declaration: Mapping[str, Any], use_ids: Collection[str]) -> set[str]:
    """The file stems of the controls that *declaration* names for the uses *use_ids*."""
    return {
        control_stem(str(use.get("id") or ""), nc_id)
        for use in declaration.get("use") or ()
        if str(use.get("id") or "") in use_ids
        for nc_id, _control in _declared_controls(use)
    }


def newer_controls(
    store_root: Path,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
    instead: Mapping[str, str] | None = None,
    unordered: Mapping[str, Collection[str]] | None = None,
) -> list[NewerControl]:
    """The current controls that *result* was not graded with, of the uses whose cells need one.

    A grade reads the active control and recording one replaces it, so a different active control
    was recorded after the grade: no clock is asked. The same control recorded again has the same
    snapshot and is not listed, nor is one that no counted cell of the declaration uses.
    *instead* (`control_choice.controls_instead_of_active`) names the control that counts where
    the active one belongs to another declaration; ``""`` when no control of this one is known.
    *unordered* gives, by file stem, runs that may have to count in its place: a grade that knew of
    such a run lists it in ``grade_inputs.nc_runs_unordered``.
    """
    inputs = result.get("grade_inputs") or {}
    seen = inputs.get(UNORDERED_FIELD) or {}
    record_id = str(declaration["parity"]["record_id"])
    folder = store_root / CONTROLS / validate_safe_store_segment(record_id, "record_id")
    pinned = (inputs.get(PINS_FIELD) or {}).get(CONTROLS) or {}
    graded_by_use = inputs.get("nc_run_ids_by_use") or {}
    # Named controls of one use can come from different runs: then the result says which is whose.
    graded_by_control = inputs.get("nc_run_ids_by_control")
    verdicts: dict[str, set[str]] = {}
    for cell in result.get("cells") or ():
        if isinstance(cell, Mapping):
            verdicts.setdefault(str(cell.get("use_id")), set()).add(str(cell.get("verdict")))
    out: list[NewerControl] = []
    for use in declaration.get("use") or ():
        use_id = str(use.get("id") or "")
        controls = _declared_controls(use)
        # As the control gate reads them: a failing cell rests on its control only when the
        # control says which cells it must catch.
        rests = {"pass", "inconclusive"}
        if any(c.get("expect_cells") is not None for _, c in controls):
            rests.add("fail")
        if not verdicts.get(use_id, set()) & rests:
            continue
        graded = [str(r) for r in graded_by_use.get(use_id) or ()]
        for nc_id, _control in controls:
            stem = control_stem(use_id, nc_id)
            active = _json(folder / f"{stem}.json")
            run_id = str(active.get("nc_run_id") or active.get("run_id") or "").strip()
            if instead and stem in instead:
                run_id = instead[stem] or (run_id if graded else "")
            if not run_id:
                continue
            # A control stored before snapshots were kept is pinned by its active file.
            known = f"{stem}.{run_id}.json" in pinned or f"{stem}.json" in pinned
            if isinstance(graded_by_control, Mapping):
                known = known and graded_by_control.get(stem) == run_id
            if not (known and run_id in graded):
                before = [r for r in graded if f"{stem}.{r}.json" in pinned]
                if isinstance(graded_by_control, Mapping):
                    before = [r for r in before if r == graded_by_control.get(stem)]
                if f"{stem}.json" in pinned and len(controls) == 1:
                    before = graded
                out.append(NewerControl(use_id, nc_id, run_id, tuple(before)))
                continue
            maybe = [r for r in (unordered or {}).get(stem, ()) if r not in (seen.get(stem) or ())]
            out += [NewerControl(use_id, nc_id, r, (run_id,)) for r in maybe if r != run_id]
    return out


def receipt_problems(store_root: Path, record_id: str, inputs: Mapping[str, Any]) -> list[str]:
    """Each changed ingest receipt. A missing one is reported as a run that is missing."""
    pins = (inputs.get(PINS_FIELD) or {}).get(RECEIPTS) or {}
    by_run = receipt_files_by_run(store_root, record_id)
    changed = {by_run[r] for r, sha in pins.items() if r in by_run and _sha(by_run[r]) != sha}
    return [f"ingest receipt {p} is not the one the result was graded with" for p in sorted(changed)]


CONTROL_ADVICE = (
    "Restore the control's files from a copy of the store. Without one, record the control again "
    "from a new finished run, then grade and register the new result. Do not only grade again: "
    "that would accept the changed file"
)
RECEIPT_ADVICE = (
    "Restore the receipt from a copy of the store. Without one, move it away, ingest the run's "
    "bundle again (`bth parity ingest`), then grade and register the new result"
)
IMPORT_ADVICE = "Move the changed file away and import the bundle again"
BUNDLE_ADVICE = (
    "The bundle itself was changed after its result was graded: ask its exporter to check the "
    "record and export it again. Nothing was imported"
)


def pins_problem(pins: Any) -> str | None:
    """Why *pins* is not what a grade writes, or ``None``."""
    ok = isinstance(pins, Mapping) and all(
        isinstance(files, Mapping)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
        for files in pins.values()
    )
    return None if ok else f"grade_inputs.{PINS_FIELD} is not a table of sha256 values"


def not_pinned_lines(result: Mapping[str, Any]) -> list[str]:
    """What cannot be checked for a result that was graded before its evidence files were pinned."""
    inputs = result.get("grade_inputs")
    if not isinstance(inputs, Mapping) or PINS_FIELD in inputs:
        return []
    lines = [CONTROLS_NOT_PINNED] if any(_run_ids(inputs).values()) else []
    return lines + ([RECEIPTS_NOT_PINNED] if result.get("provenance") == "standalone" else [])
