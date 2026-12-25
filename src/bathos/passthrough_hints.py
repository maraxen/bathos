"""Warn about near-certain mistakes in `bth run` passthrough arguments (debt #4299).

Arguments after the script path are forwarded to the script unchanged, so a mistyped bth
option is silently a script option: `bth run x.py --campaign camp1` exits 0 and records an
empty campaign. This module finds those tokens. It never rejects or rewrites anything.

Matching rule. A passthrough token `--NAME[=value]` is flagged only when:

1. NAME is exactly `campaign` (any case). The real option is `--campaign-id`. This is the
   mistake the bug report names, so it is spelled out rather than derived.
2. NAME is not itself a real `bth run` option, but equals one after lower-casing and
   deleting every `-` and `_`: `--campaign_id`, `--Campaign-ID`, `--campaignid`.

Everything else is silent. Prefixes and near-spellings (`--tag` for `--tags`, `--output` or
`--output-path` for `--output-paths`, `--seed` for `--bth-seed`) are ordinary script options
far too often to flag. Exact real names are silent because they are correct bth options.
Short options are never judged. A token after an explicit `--` is deliberate, so any `--`
on the command line silences the check for that run.

The real option names come from the signature of `mcp.run_cli_tool`, the function the
`bth run` command is generated from, so they cannot drift from the CLI.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache

logger = logging.getLogger(__name__)

#: Set by the `bth run` CLI wrapper when the process command line holds an explicit `--`.
#: cyclopts strips the first `--` before the wrapper sees its arguments, so the wrapper
#: must record its presence here.
explicit_separator_var: ContextVar[bool] = ContextVar("bth_run_explicit_separator", default=False)

_NON_OPTION_PARAMS = frozenset({"script_path", "args"})
_CAMPAIGN_ALIAS = "campaign"
_CAMPAIGN_OPTION = "--campaign-id"


@cache
def run_option_flags() -> tuple[str, ...]:
    """Real `bth run` option flags, derived from `run_cli_tool`'s signature."""
    from bathos.mcp import run_cli_tool

    flags = []
    for name, param in inspect.signature(run_cli_tool).parameters.items():
        if name in _NON_OPTION_PARAMS or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        flags.append("--" + name.replace("_", "-"))
    return tuple(sorted(flags))


def _squash(name: str) -> str:
    return name.lower().replace("-", "").replace("_", "")


@dataclass(frozen=True)
class PassthroughMistake:
    """A passthrough token that is almost certainly a mistyped bth option."""

    token: str  # as typed, e.g. "--campaign" or "--campaign=camp1"
    option: str  # the real bth option it was meant to be, e.g. "--campaign-id"

    def message(self) -> str:
        return (
            f"bth run passes {self.token} through to the script unchanged, and bth run has no "
            f"such option. Did you mean {self.option}? If the script really takes "
            f"{self.token.split('=', 1)[0]}, ignore this warning; on the command line, "
            "`bth run SCRIPT -- ARGS` silences it. Over MCP do not add `--`: it would reach the "
            "script. The arguments are passed on unchanged."
        )


def find_passthrough_mistakes(
    tokens: Sequence[str], real_options: Sequence[str]
) -> list[PassthroughMistake]:
    """Flag passthrough tokens that match the rule in the module docstring."""
    real = set(real_options)
    by_squashed: dict[str, str] = {}
    for option in real_options:
        by_squashed.setdefault(_squash(option[2:]), option)

    found: list[PassthroughMistake] = []
    for tok in tokens:
        if len(tok) < 3 or not tok.startswith("--") or not tok[2].isalpha():
            continue
        bare = tok[2:].split("=", 1)[0]
        if f"--{bare}" in real:
            continue
        if bare.lower() == _CAMPAIGN_ALIAS:
            if _CAMPAIGN_OPTION in real:
                found.append(PassthroughMistake(tok, _CAMPAIGN_OPTION))
            continue
        target = by_squashed.get(_squash(bare))
        if target is not None:
            found.append(PassthroughMistake(tok, target))
    return found


def _hints(tokens: Sequence[str]) -> list[PassthroughMistake]:
    """Flag ``tokens``. A hint must never stop a run, so this never raises.

    The option list comes from importing the MCP module, so it is built only when some token
    looks like a long option.
    """
    if not any(tok.startswith("--") for tok in tokens):
        return []
    try:
        return find_passthrough_mistakes(tokens, run_option_flags())
    except Exception:  # noqa: BLE001 - advisory only
        logger.debug("passthrough hint skipped", exc_info=True)
        return []


def passthrough_warnings(argv: Sequence[str]) -> list[PassthroughMistake]:
    """Mistakes in a `bth run` argv (script first). Silent when a separator is present."""
    if explicit_separator_var.get() or "--" in argv:
        return []
    return _hints(argv)


def submit_passthrough_warnings(command: Sequence[str]) -> list[PassthroughMistake]:
    """Mistakes in a submitted command's passthrough, taken after the first `.py` token."""
    from bathos.cluster import _find_bth_run_idx

    run_idx = _find_bth_run_idx(list(command))
    if run_idx is None:  # no `bth run` on the node, so nothing is being passed through it
        return []
    script_idx = next(
        (i for i in range(run_idx + 1, len(command)) if command[i].endswith(".py")), None
    )
    if script_idx is None:
        return []
    tail = list(command[script_idx + 1 :])
    if "--" in tail:
        return []
    return _hints(tail)
