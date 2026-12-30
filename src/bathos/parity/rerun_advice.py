"""The working order for running a cell again when evidence for it already exists.

A new run does not replace the old one by itself: both pool until the old one is superseded.
Every text that asks for a new run is completed by this one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

#: How the messages that ask for a new run of a cell say it.
_ASKS_RE = re.compile(
    r"(?i)run the cell again|run parity-run and ingest again|run it (again|once more)"
)

_LISTED_RUNS = 8


def rerun_steps(record_id: str, declaration: str = "<declaration>") -> list[str]:
    """The commands, in order, from a new run of a cell to a registered result."""
    target = f"--record {record_id} --decl-path {declaration}"
    return [
        "Run the cell again: its script with `bth run`, or `parity-run run` and then `bth parity "
        "ingest <out>/bundle`. Run every cell that the old run has evidence for.",
        f"`bth parity supersede {target} --from-run <old run> --to-run <new run> --reason <why>`, "
        f"once for each old run (`bth parity supersede {target}` lists the runs). Without this "
        "the old evidence still counts beside the new.",
        f"`bth parity regrade {target}`; if it lists changes, read them and add "
        "`--accept-changes --reason <why>`.",
        f"`bth parity register {declaration} --result-path <the result that regrade names>`.",
    ]


def rerun_note(shown: Mapping[str, Any], declaration: str = "<declaration>") -> list[str]:
    """Lines to print under a result or report that asks for a cell to be run again.

    Empty when it asks for none, or when no cell has evidence yet: then a run is all it takes.
    """
    text = json.dumps(shown, default=str) + " ".join(_flag_texts(shown))
    if not _ASKS_RE.search(text):
        return []
    runs: set[str] = set()
    for cell in shown.get("cells") or ():
        superseded = set(cell.get("superseded_run_ids") or ())
        runs.update(str(r) for r in cell.get("evidence_run_ids") or () if r not in superseded)
    if not runs:
        return []
    counted = ", ".join(sorted(runs)[:_LISTED_RUNS])
    more = f" and {len(runs) - _LISTED_RUNS} more" if len(runs) > _LISTED_RUNS else ""
    steps = [
        f"{number}. {step}"
        for number, step in enumerate(
            rerun_steps(str(shown.get("record_id") or "<record>"), declaration), 1
        )
    ]
    if "bth supersede add run run_standalone_" in text:  # that command does not know such a run
        steps.append(
            "For a run_standalone_ run use `bth parity supersede` (step 2), not `bth supersede add`."
        )
    return [
        f"A cell that already has evidence is replaced in this order (counted runs now: "
        f"{counted}{more}):",
        *steps,
    ]


def _flag_texts(shown: Mapping[str, Any]) -> list[str]:
    """What is printed beside the flags of the cells that did not pass."""
    from bathos.parity.headline import cell_problem_text

    return [
        cell_problem_text(c) for c in shown.get("cells") or () if str(c.get("verdict")) != "pass"
    ]
