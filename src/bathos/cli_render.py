"""CLI-presentation rendering for registry-driven cyclopts commands.

bathos's `@cisternal.tool`-registered inner functions (`campaign_create_tool`,
`campaign_list_tool`, etc.) signal validation/business-logic failures by
returning ``{"error": "..."}`` rather than raising — a convention their
`@traced_tool`-wrapped MCP async wrappers rely on (see `traced_tool`'s
docstring in `bathos.mcp`: an "ok" key is synthesized from the presence of
"error" in the return value). `cisternal.wire()`'s CLI error contract (F1)
only catches *raised* exceptions into a clean stderr+exit(1); a dict-shaped
error instead falls through to cyclopts' own default result handling, which
prints the raw ``{'error': '...'}`` dict repr via rich and exits 0 — no
"Error:" framing, no stderr, no nonzero exit code.

`render_or_exit` closes that gap. Rather than wrapping each of the 7
campaign commands individually, it's installed once as a cyclopts App's
`result_action` callable (see `cli_cyclopts.py`), so every wired command's
return value is routed through it automatically: an ``{"error": ...}``
result gets a clean stderr message + `sys.exit(1)`, matching wire()'s own
CLI error contract; anything else renders as pretty-printed JSON (or, when
present, a plain `message` field) — the pilot's goal is a working, provable
pattern, not byte-for-byte reproduction of each command's legacy
`typer.echo` phrasing.

Kept separate from `bathos.mcp` (which stays FastMCP-anchored) — mirrors
cisternal's own separation of `cisternal/cli.py` from its MCP-facing code.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _render_success_payload(result: dict, success_template: str | None) -> None:
    if success_template is not None:
        print(success_template)
    elif "message" in result:
        print(result["message"])
    else:
        print(json.dumps(result, indent=2, default=str))


def render_or_exit(result: dict, success_template: str | None = None) -> None:
    """Render *result* to stdout, or a stderr message + exit(1) on error.

    Args:
        result: The dict returned by a `@cisternal.tool`-registered inner
            function. An ``"error"`` key (regardless of whether an "ok" key
            is also present) is treated as failure.
        success_template: Optional literal string to print on success
            instead of the default rendering (result's own `message` field
            if present, else pretty-printed JSON).
    """
    if result.get("branch_warnings"):
        _print_branch_warning_block(result["branch_warnings"])

    error = result.get("error")
    if error:
        report = result.get("outputs_report")
        if isinstance(report, dict):
            # `bth verify --tier outputs`: a failing run still owes the per-copy JSON on stdout.
            print(json.dumps(report, indent=2, default=str))
        elif result.get("print_json_on_error"):
            clean = {
                k: v
                for k, v in result.items()
                if k not in ("print_json_on_error", "exit_code", "error", "error_code", "resolution_hint")
            }
            print(json.dumps(clean, indent=2, default=str))
        print(f"Error: {error}", file=sys.stderr)
        raw_code = result.get("exit_code")
        sys.exit(int(raw_code) if isinstance(raw_code, int) and raw_code > 0 else 1)

    if _is_blast_radius_report(result) and result.get("warnings"):
        _print_warning_block(result["warnings"])

    if result.get("supersession_banners"):
        _print_supersession_banner_block(result["supersession_banners"])

    _render_success_payload(result, success_template)
    if _is_blast_radius_report(result) and result.get("unknown_notice"):
        _print_unknown_block(result)
    if result.get("also_cleared"):
        _print_also_cleared_block(result)
    if result.get("supersession_warning"):
        sys.stdout.flush()
        print(f"\nWARNING: {result['supersession_warning']}", file=sys.stderr)
    if result.get("validation_ok") is False:
        raise SystemExit(1)


def _print_branch_warning_block(warnings: list[str]) -> None:
    """Emit branch-aware record diagnostics to stderr before any exit(1) or stdout JSON."""
    print(
        "WARNING: branch-aware record diagnostics detected:",
        file=sys.stderr,
    )
    for w in warnings:
        print(f"  WARNING: {w}", file=sys.stderr)
    print(file=sys.stderr)


def _is_blast_radius_report(result: dict) -> bool:
    """True for a `BlastRadiusReport` dict (bathos.blast_radius.assess_blast_radius).

    Matched on shape, not command name, so no other command's output changes.
    """
    return "anchor_kind" in result and "unaffected_run_ids" in result


def _print_warning_block(warnings: list[str]) -> None:
    """Coverage warnings go to stderr before the JSON on stdout, so stdout stays
    parseable and the caveats are read before any bucket counts."""
    print(
        "WARNING: this blast-radius assessment has unverified coverage. "
        "An empty bucket below is not evidence of a clean result.",
        file=sys.stderr,
    )
    for w in warnings:
        print(f"  WARNING: {w}", file=sys.stderr)
    print(file=sys.stderr)


def _print_unknown_block(result: dict) -> None:
    """Printed after the payload, so it is the last thing on the screen. stderr, so stdout
    stays parseable JSON."""
    sys.stdout.flush()
    ids = result.get("unknown_run_ids") or []
    bar = "!" * 78
    print(f"\n{bar}\nWARNING: {result['unknown_notice']}", file=sys.stderr)
    for run_id in ids[:20]:
        print(f"  unknown: {run_id}", file=sys.stderr)
    if len(ids) > 20:
        print(f"  ... {len(ids) - 20} more in unknown_run_ids above", file=sys.stderr)
    print(bar, file=sys.stderr)


def _print_also_cleared_block(result: dict) -> None:
    """After a `clear`: the marks it removed without being named. stderr, like the above."""
    sys.stdout.flush()
    print(
        "\nWARNING: this clear removed marks you did not name. If your reason does not cover "
        "one, assess it again (that also re-flags runs cleared earlier for that anchor):",
        file=sys.stderr,
    )
    for mark in result["also_cleared"]:
        print(
            f"  {mark['state']}: {mark['anchor_kind']} {mark['anchor_value']}\n"
            f"    {mark['assess_again']}",
            file=sys.stderr,
        )


def _print_supersession_banner_block(banners: list[Any]) -> None:
    """Emit active addendum supersession banners to stderr so stdout JSON stays parseable."""
    for b in banners:
        text = b.get("banner_text", "") if isinstance(b, dict) else str(b)
        if text:
            print(text, file=sys.stderr)


def cyclopts_result_action(result: Any) -> None:
    """A cyclopts `result_action` callable: routes dict results through
    `render_or_exit`, leaves anything else untouched (defensive — every
    command in an app configured with this handler is expected to return a
    dict, but a stray non-dict return shouldn't crash rendering)."""
    if isinstance(result, dict):
        render_or_exit(result)
