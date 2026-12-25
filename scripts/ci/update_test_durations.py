#!/usr/bin/env python3
"""Build ``scripts/ci/test_durations.json``, the per-file weights ``shard_tests.py`` balances by.

Stdlib-only Python (>=3.11). Each input is one of:
  - a junit XML report (``*.xml``), written with ``-o junit_family=xunit1``;
  - pytest output containing ``--durations=0`` lines (``1.23s call tests/x.py::t``);
  - a ``*.json`` file this script wrote earlier, such as one CI shard's artifact.

Seconds are summed per test file over all inputs, so give it one run's worth:
all shards of a single CI run, not two runs together.

To refresh from a CI run (every shard uploads ``test-durations-<n>``):

    gh run download <run-id> --pattern 'test-durations-*' --dir /tmp/durations
    python3 scripts/ci/update_test_durations.py /tmp/durations/*/*.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

DEFAULT_OUTPUT = Path(__file__).resolve().parent / "test_durations.json"

# Not anchored at the start of the line: `gh run view --log` prefixes job, step and time.
_DURATION_LINE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)s (?:call|setup|teardown)\s+(\S+?\.py)::")


def _file_of_classname(classname: str) -> str:
    """``tests.sub.test_x.TestThing`` -> ``tests/sub/test_x.py``."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        if parts[end - 1].startswith("test_"):
            return "/".join(parts[:end]) + ".py"
    raise ValueError(f"cannot tell which file junit classname {classname!r} belongs to")


def read_timings(path: Path) -> Iterator[tuple[str, float]]:
    """Yield ``(test file, seconds)`` pairs from one input file."""
    if path.suffix == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"durations file must contain a JSON object: {path}")
        yield from ((str(k), float(v)) for k, v in raw.items())
    elif path.suffix == ".xml":
        for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314 -- our own reports
            name = case.get("file") or _file_of_classname(case.get("classname", ""))
            yield name, float(case.get("time") or 0.0)
    else:
        for match in _DURATION_LINE.finditer(path.read_text(encoding="utf-8", errors="replace")):
            yield match.group(2), float(match.group(1))


def collect(paths: list[Path]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for path in paths:
        found = False
        for name, seconds in read_timings(path):
            found = True
            totals[name] = totals.get(name, 0.0) + seconds
        if not found:
            raise ValueError(
                f"no per-test durations in {path} (pytest needs --durations=0 or --junitxml)"
            )
    return {name: round(totals[name], 3) for name in sorted(totals)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    try:
        totals = collect(args.inputs)
    except (OSError, ValueError, ET.ParseError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    args.output.write_text(json.dumps(totals, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(f"wrote {len(totals)} test files to {args.output}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
