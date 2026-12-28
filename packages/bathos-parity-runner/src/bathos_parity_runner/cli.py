"""Standalone CLI entrypoint `parity-run`."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from bathos_parity_runner.bundle import (
    PlatformUnsupportedError,
    RunnerPolicyError,
    require_unix_platform,
    run_standalone_bundle,
)
from bathos_parity_runner.extractors import (
    WasmBinaryError,
    extract_cli_help_from_command,
    extract_wasm_exports_from_file,
)


def _load_optional_json(path_str: str | None) -> dict[str, Any] | None:
    if not path_str:
        return None
    p = Path(path_str)
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {p}")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="parity-run",
        description="Run parity targets through an adapter and emit a packed cisternal-core bundle.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    run_p = sub.add_parser("run", help="Execute planned cells and pack evidence bundle.")
    run_p.add_argument("adapter", help="Path to target adapter manifest TOML/JSON.")
    run_p.add_argument("--declaration", required=True, help="Path to parity declaration JSON/TOML.")
    run_p.add_argument("--out", required=True, help="Output working/bundle directory.")
    run_p.add_argument(
        "--reference-adapter", default=None, help="Optional reference adapter manifest."
    )
    run_p.add_argument(
        "--inputs", default=None, help="Optional JSON mapping cell_id/input_id -> inputs."
    )
    run_p.add_argument("--judgements", default=None, help="Optional path to judgements.jsonl.")
    run_p.add_argument(
        "--resume", action="store_true", help="Resume verifying unit stamps & digests."
    )
    run_p.add_argument(
        "--preview",
        action="store_true",
        help="Compute local preview via [compare] extra (never ingested as results).",
    )
    run_p.add_argument(
        "--determinism-reruns",
        type=int,
        default=None,
        help="Number of repeated target runs per unit for determinism checking.",
    )

    ext_p = sub.add_parser(
        "extract-cli-help",
        help="Extract knob candidates with extracted='help_text' from `<cmd> --help`.",
    )
    ext_p.add_argument("command", nargs=argparse.REMAINDER, help="Command tokens before --help.")

    wasm_ext_p = sub.add_parser(
        "extract-wasm-exports",
        help="Extract knob candidates from a binary WASM module's Export section (id=7).",
    )
    wasm_ext_p.add_argument("wasm_path", help="Path to the .wasm binary module.")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        require_unix_platform()
    except PlatformUnsupportedError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if (
        raw_argv
        and raw_argv[0] not in {"run", "extract-cli-help", "extract-wasm-exports", "-h", "--help"}
        and not raw_argv[0].startswith("-")
    ):
        raw_argv = ["run", *raw_argv]
    ns = parser.parse_args(raw_argv)

    if ns.subcommand == "extract-cli-help":
        cmd = [c for c in ns.command if c != "--"]
        if not cmd:
            sys.stderr.write("error: extract-cli-help requires a command\n")
            return 2
        try:
            candidates = extract_cli_help_from_command(cmd)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 1
        sys.stdout.write(json.dumps({"candidates": candidates}, indent=2) + "\n")
        return 0

    if ns.subcommand == "extract-wasm-exports":
        try:
            candidates = extract_wasm_exports_from_file(ns.wasm_path)
        except (WasmBinaryError, FileNotFoundError, ValueError, OSError) as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 1
        sys.stdout.write(json.dumps({"candidates": candidates}, indent=2) + "\n")
        return 0

    try:
        inputs_map = _load_optional_json(ns.inputs)
        res = run_standalone_bundle(
            declaration=Path(ns.declaration),
            adapter=Path(ns.adapter),
            out_dir=Path(ns.out),
            reference_adapter=Path(ns.reference_adapter) if ns.reference_adapter else None,
            inputs_map=inputs_map,
            judgements_path=Path(ns.judgements) if ns.judgements else None,
            resume=bool(ns.resume),
            preview=bool(ns.preview),
            determinism_reruns=ns.determinism_reruns,
        )
    except (
        RunnerPolicyError,
        PlatformUnsupportedError,
        ValueError,
        FileNotFoundError,
        RuntimeError,
    ) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    out_summary: dict[str, Any] = {
        "bundle_dir": str(res.bundle_dir),
        "record_id": res.record_id,
        # A hash of the parsed declaration, not of the file: never comparable with the
        # declaration_sha256 that `bth parity declare` prints.
        "canonical_declaration_sha256": res.declaration_sha256,
        "ours_run_id": res.ours_run_id,
        "ref_run_id": res.ref_run_id,
        "reused_units": list(res.reused_units),
        "not_exposed_cells": list(res.not_exposed_cells),
        "what_this_run_can_and_cannot_establish": res.what_this_run_can_and_cannot_establish,
    }
    if res.previews:
        out_summary["previews"] = list(res.previews)
    sys.stdout.write(json.dumps(out_summary, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
