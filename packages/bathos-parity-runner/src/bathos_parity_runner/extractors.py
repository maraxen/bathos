"""CLI --help flag extractor (`cli_help`) for argparse, click, and clap patterns."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

# Matches option definitions at start of a help line (indented 1-8 spaces), covering:
#   -s, --long ARG       help...
#   --long ARG, -s ARG   help...
#   --flag / --no-flag   help...
#   -s, --long <ARG>     help...
#       --long [a|b]     help...
_FLAG_LINE_RE = re.compile(
    r"^\s{1,8}(?P<spec>(?:-[A-Za-z0-9]|--[A-Za-z0-9][A-Za-z0-9_-]*)"
    r"(?:[^\n]*?))(?:\s{2,}(?P<help>.*)|\s*)$"
)
_FLAG_TOKEN_RE = re.compile(
    r"(?P<flag>--[A-Za-z0-9][A-Za-z0-9_-]*|-[A-Za-z0-9])"
    r"(?:\s+(?P<arg>(?:\{[^}]+\}|\[[^\]]+\]|<[^>]+>|[A-Z][A-Z0-9_-]*)))?"
)
_CLICK_SLASH_PAIR_RE = re.compile(
    r"(--[A-Za-z0-9][A-Za-z0-9_-]*)\s*/\s*(--no-[A-Za-z0-9][A-Za-z0-9_-]*)"
)
_DEFAULT_BRACKET_RE = re.compile(r"\[default:\s*([^\]]+)\]", re.IGNORECASE)
_DEFAULT_PAREN_RE = re.compile(r"\(default:\s*([^)]+)\)", re.IGNORECASE)
_POSSIBLE_VALUES_RE = re.compile(r"\[possible values:\s*([^\]]+)\]", re.IGNORECASE)
_BUILTIN_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def _parse_scalar_default(raw: str | None) -> Any:
    if raw is None:
        return None
    val = raw.strip().strip("'\"")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"none", "null"}:
        return None
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _infer_choices_and_type(
    arg_tokens: list[str],
    help_text: str,
    is_slash_bool: bool,
    default_val: Any,
) -> tuple[str, list[str] | None]:
    choices: list[str] | None = None
    m_pv = _POSSIBLE_VALUES_RE.search(help_text)
    if m_pv:
        choices = [c.strip().strip("'\"") for c in m_pv.group(1).split(",") if c.strip()]
    for arg in arg_tokens:
        if arg.startswith("{") and arg.endswith("}"):
            choices = [c.strip().strip("'\"") for c in arg[1:-1].split(",") if c.strip()]
            break
        if arg.startswith("[") and arg.endswith("]") and "|" in arg:
            choices = [c.strip().strip("'\"") for c in arg[1:-1].split("|") if c.strip()]
            break
    if choices:
        return "enum", choices
    if is_slash_bool or not arg_tokens:
        return "bool", None
    hint = " ".join(arg_tokens).upper()
    if any(tok in hint for tok in ("FLOAT", "REAL", "DOUBLE", "TOL", "LR", "RATE")):
        return "float", None
    if any(tok in hint for tok in ("INT", "INTEGER", "COUNT", "NUM", "SEED", "STEPS", "THREADS", "PORT")):
        return "int", None
    if isinstance(default_val, bool):
        return "bool", None
    if isinstance(default_val, int):
        return "int", None
    if isinstance(default_val, float):
        return "float", None
    return "str", None


def extract_cli_help(
    help_text: str,
    *,
    source: str = "cli_help",
    include_builtin: bool = False,
) -> list[dict[str, Any]]:
    """Parse ``--help`` text from argparse, click, or clap CLIs into knob candidates.

    Every candidate records ``extracted == "help_text"``.
    """
    candidates: list[dict[str, Any]] = []
    seen_flags: set[str] = set()
    lines = help_text.splitlines()

    for idx, raw_line in enumerate(lines, start=1):
        # Skip section headers / blank lines / deep continuation lines.
        if not raw_line.strip() or not raw_line.lstrip().startswith("-"):
            continue
        m_line = _FLAG_LINE_RE.match(raw_line)
        if not m_line:
            continue
        spec = m_line.group("spec").strip()
        help_part = (m_line.group("help") or "").strip()

        # Check continuation line immediately following when help wrapped to next line.
        if idx < len(lines):
            nxt = lines[idx]
            if nxt.strip() and not nxt.lstrip().startswith("-") and nxt.startswith(" " * 12):
                help_part = f"{help_part} {nxt.strip()}".strip()

        slash_match = _CLICK_SLASH_PAIR_RE.search(spec)
        is_slash_bool = slash_match is not None

        tokens = list(_FLAG_TOKEN_RE.finditer(spec))
        if not tokens:
            continue

        short_flag: str | None = None
        long_flag: str | None = None
        arg_tokens: list[str] = []
        all_flags: list[str] = []
        for tok in tokens:
            flg = tok.group("flag")
            arg = tok.group("arg")
            if arg and arg.upper() == "TEXT":
                # Keep type hint.
                pass
            all_flags.append(flg)
            if flg.startswith("--"):
                if long_flag is None:
                    long_flag = flg
            elif short_flag is None:
                short_flag = flg
            if arg:
                arg_tokens.append(arg)

        primary = long_flag or short_flag
        if primary is None:
            continue
        if not include_builtin and set(all_flags) <= _BUILTIN_FLAGS:
            continue
        dedupe_key = long_flag or primary
        if dedupe_key in seen_flags:
            continue
        seen_flags.add(dedupe_key)

        default_raw: str | None = None
        m_def = _DEFAULT_BRACKET_RE.search(help_part) or _DEFAULT_PAREN_RE.search(help_part)
        if m_def:
            default_raw = m_def.group(1)
        default_val = _parse_scalar_default(default_raw)
        inferred_type, choices = _infer_choices_and_type(
            arg_tokens, help_part, is_slash_bool, default_val
        )

        canonical = primary.lstrip("-").replace("-", "_")
        if canonical.startswith("no_") and inferred_type == "bool" and is_slash_bool and slash_match:
            # Keep exact canonical form for explicit negative flags unless slash bool.
            canonical = slash_match.group(1).lstrip("-").replace("-", "_")

        candidates.append(
            {
                "canonical_name": canonical,
                "name": canonical,
                "surface_form": primary,
                "long_flag": long_flag,
                "short_flag": short_flag,
                "type": inferred_type,
                "default": default_val,
                "choices": choices,
                "help": help_part,
                "extracted": "help_text",
                "extractor_id": "cli_help",
                "evidence": {
                    "source": source,
                    "line": idx,
                    "raw_line": raw_line,
                },
            }
        )
    return candidates


def extract_cli_help_from_command(
    command: Sequence[str],
    *,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
    include_builtin: bool = False,
) -> list[dict[str, Any]]:
    """Invoke ``[*command, '--help']`` and parse its help text."""
    argv = [*command, "--help"]
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=dict(env) if env is not None else None,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    return extract_cli_help(
        combined,
        source=" ".join(argv),
        include_builtin=include_builtin,
    )
