#!/usr/bin/env python3
"""Deterministically partition bathos test files across CI shards.

Stdlib-only Python (>=3.11). Discovers ``tests/test_*.py`` recursively and
splits them into ``--total N`` shards using Longest Processing Time first (LPT)
when ``scripts/ci/test_durations.json`` (or ``--durations``) is present and
non-empty, falling back to sorted round-robin otherwise.

Modes:
  --shard K --total N       Print the 1-indexed shard K's test paths (one per line).
  --verify-partition --total N
                            Assert the union of all N shards equals 100% of
                            discovered test files with 0 duplicates and 0 omissions.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import sys
from pathlib import Path

DEFAULT_TESTS_DIR = Path("tests")
DEFAULT_DURATIONS_PATH = Path(__file__).resolve().parent / "test_durations.json"


def discover_tests(tests_dir: Path = DEFAULT_TESTS_DIR) -> list[str]:
    """Return sorted POSIX paths for all ``test_*.py`` files under ``tests_dir``."""
    if not tests_dir.is_dir():
        raise ValueError(f"tests directory does not exist: {tests_dir}")
    paths = sorted(
        p.as_posix()
        for p in tests_dir.rglob("test_*.py")
        if p.is_file()
    )
    if not paths:
        raise ValueError(f"no test_*.py files found under {tests_dir}")
    return paths


def load_durations(durations_path: Path | None) -> dict[str, float] | None:
    """Load per-file duration weights if the JSON file exists and is non-empty.

    Returns None when the file does not exist or has no usable entries so the
    caller falls back to sorted round-robin.
    """
    if durations_path is None or not durations_path.is_file():
        return None
    raw = json.loads(durations_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"durations file must contain a JSON object: {durations_path}")
    weights: dict[str, float] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(val, bool) or not isinstance(val, int | float):
            continue
        w = float(val)
        if math.isfinite(w) and w > 0.0:
            weights[key] = w
    return weights or None


def partition_tests(
    files: list[str],
    total: int,
    durations: dict[str, float] | None = None,
) -> list[list[str]]:
    """Partition ``files`` into ``total`` deterministic non-empty shards.

    Uses LPT (greedy min-load assignment after sorting by descending duration,
    tie-broken by lexicographical path) when ``durations`` is provided and
    non-empty; otherwise uses sorted round-robin.
    """
    if total < 1:
        raise ValueError(f"--total must be >= 1, got {total}")
    if not files:
        raise ValueError("cannot partition empty test list")
    if total > len(files):
        raise ValueError(
            f"--total ({total}) exceeds discovered test count ({len(files)}); "
            "at least one shard would be empty"
        )

    ordered = sorted(files)
    if len(set(ordered)) != len(ordered):
        raise ValueError("duplicate test paths in input")

    shards: list[list[str]] = [[] for _ in range(total)]

    if durations:
        known = [w for w in durations.values() if math.isfinite(w) and w > 0.0]
        fallback_weight = sorted(known)[len(known) // 2] if known else 1.0
        weighted = sorted(
            ordered,
            key=lambda p: (-durations.get(p, fallback_weight), p),
        )
        heap: list[tuple[float, int]] = [(0.0, idx) for idx in range(total)]
        heapq.heapify(heap)
        for path in weighted:
            load, idx = heapq.heappop(heap)
            shards[idx].append(path)
            w = durations.get(path, fallback_weight)
            heapq.heappush(heap, (load + w, idx))
        for shard in shards:
            shard.sort()
    else:
        for idx, path in enumerate(ordered):
            shards[idx % total].append(path)

    for idx, shard in enumerate(shards, start=1):
        if not shard:
            raise ValueError(f"shard {idx}/{total} is empty")
    return shards


def verify_partition(
    files: list[str],
    shards: list[list[str]],
) -> None:
    """Assert shards partition ``files`` with 0 duplicates, 0 omissions, 0 empty shards."""
    expected = set(files)
    seen: list[str] = []
    for idx, shard in enumerate(shards, start=1):
        if not shard:
            raise ValueError(f"shard {idx}/{len(shards)} is empty")
        seen.extend(shard)

    if len(seen) != len(set(seen)):
        dups = sorted({p for p in seen if seen.count(p) > 1})
        raise ValueError(f"duplicate test files across shards: {dups}")

    actual = set(seen)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        raise ValueError(f"partition mismatch: missing={missing}, extra={extra}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--total", type=int, required=True, help="total number of shards (>= 1)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--shard", type=int, help="1-indexed shard number to print (1..total)")
    mode.add_argument(
        "--verify-partition",
        action="store_true",
        help="verify union of all shards covers 100%% of discovered tests with 0 duplicates/omissions",
    )
    parser.add_argument(
        "--tests-dir",
        type=Path,
        default=DEFAULT_TESTS_DIR,
        help="root tests directory (default: tests)",
    )
    parser.add_argument(
        "--durations",
        type=Path,
        default=DEFAULT_DURATIONS_PATH,
        help="optional JSON file mapping test paths to duration weights",
    )
    return parser


def main(argv: list[str] | None = None, *, stdout=None, stderr=None) -> int:
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.total < 1:
        parser.error(f"--total must be >= 1, got {args.total}")
    if args.shard is not None and not (1 <= args.shard <= args.total):
        parser.error(f"--shard must be between 1 and {args.total}, got {args.shard}")

    try:
        files = discover_tests(args.tests_dir)
        durations = load_durations(args.durations)
        shards = partition_tests(files, args.total, durations=durations)
        if args.verify_partition:
            verify_partition(files, shards)
            mode_label = "LPT" if durations else "round-robin"
            stdout.write(
                f"Verified {args.total} shards ({mode_label}) covering {len(files)} test files "
                "(0 duplicates, 0 omissions)\n"
            )
            return 0
        shard_files = shards[args.shard - 1]
        if not shard_files:
            raise ValueError(f"shard {args.shard}/{args.total} is empty")
        for path in shard_files:
            stdout.write(f"{path}\n")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
