"""One short line beside a headline when a record has "cannot establish" lines of its own.

``grade``, the report, ``history`` and the claim commands print those lines in full. The commands
and pages that print only a headline add this note, so that a bare PASSES is not read as more than
it says.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.parity.own_path import NOTHING_TO_DO, own_path_briefs

_BLOCK = "what_this_run_can_and_cannot_establish"

#: How the lines start that parity-run writes for every black-box run, whatever was compared
#: (``bathos_parity_runner.degradation``). They describe the method, not this record.
_STANDARD_STARTS = (
    "Internal layer/component causality or first-divergence localization ",
    "Behavior of unexposed controls or flags marked ",
    "Exhaustive coverage outside the executed input suite ",
    "Internal library imports or in-process RNG/CUDA determinism ",
    "Third-party pre-registration ordering proof ",
)
#: The line that every distributional use with the built-in metric gets.
_AVERAGES_ONLY = re.compile(r"`[^`]*`: (this result|the built-in metric) compares averages only\. ")


def _is_news(line: str) -> bool:
    return not (
        line.startswith(_STANDARD_STARTS)
        or _AVERAGES_ONLY.match(line)
        or line.endswith(NOTHING_TO_DO)
    )


def _lines(record: Mapping[str, Any]) -> list[str]:
    block = record.get(_BLOCK)
    lines = block.get("cannot_establish") if isinstance(block, Mapping) else None
    return [str(line) for line in lines] if isinstance(lines, (list, tuple)) else []


def not_established(record: Mapping[str, Any]) -> list[str]:
    """The "cannot establish" lines of a result or report that are about this record.

    Not among them: lines that every such record carries, and lines that end in "Nothing to do".
    """
    return [line for line in _lines(record) if _is_news(line)]


def not_established_brief(record: Mapping[str, Any]) -> str:
    """``"1 thing not established (not shown that ...)"``, or ``""`` when there is none."""
    lines = not_established(record)
    count = len(lines)
    if not count:
        return ""
    briefs = own_path_briefs(lines)
    named = f" ({'; '.join(briefs)})" if briefs else ""
    return f"{count} thing{'' if count == 1 else 's'} not established{named}"


def not_established_note(
    record: Mapping[str, Any],
    *,
    report_path: Path | str | None = None,
    result_path: Path | str | None = None,
) -> str:
    """The brief and where the full text is; ``""`` when there is nothing to say.

    A report beside *result_path* is named only when it holds the same lines. Without one the
    result file itself is named.
    """
    brief = not_established_brief(record)
    if not brief:
        return ""
    if report_path is None and result_path is not None:
        report_path = _report_beside(Path(result_path), record)
    if report_path is not None:
        # `report show` reads only below the current folder; `render` reads the file from anywhere.
        where = f"see `bth parity report render {shlex.quote(str(report_path))}`"
    elif result_path is not None:
        where = f"see cannot_establish in {result_path}"
    else:
        where = "see its report"
    return f"{brief}, {where}"


def _report_beside(result_path: Path, record: Mapping[str, Any]) -> Path | None:
    if not result_path.name.endswith(".result.json"):
        return None
    path = result_path.with_name(result_path.name.removesuffix(".result.json") + ".report.json")
    try:
        report = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    same = (
        isinstance(report, dict)
        and report.get("record_sha256") == record.get("record_sha256")
        and _lines(report) == _lines(record)
    )
    return path if same else None
