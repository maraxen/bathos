"""``bth judgement`` commands (spec 261123 §10.2, WP14).

``bth judgement add`` with no file prints the template. With a file it validates the record,
optionally names a transcript by hash (``--transcript``), and appends it to the store's judgement
chain. ``bth judgement show <id>`` prints a recorded judgement as JSON.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Annotated

import cyclopts

from bathos.parity.judgement import (
    JudgementError,
    append_judgement,
    judgement_template_text,
    load_judgement,
    with_transcript,
)
from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
    resolve_start_dir,
)

judgement_app = cyclopts.App(
    name="judgement",
    help="Judgement records: the reason behind a parity choice (spec §10.2).",
)


def _fail(exc: Exception, *, json_out: bool) -> None:
    if json_out:
        print(json.dumps({"ok": False, "error": str(exc)}))
    else:
        print(f"Error: {exc}", file=sys.stderr)
    raise SystemExit(1) from None


@judgement_app.command(name="add")
def judgement_add_cmd(
    judgement_path: str = "",
    *,
    transcript: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Record a judgement from a TOML file, or print the template when no file is given."""
    if not judgement_path:
        print(judgement_template_text(), end="")
        return
    try:
        text = Path(judgement_path).read_text(encoding="utf-8")
        data = tomllib.loads(text)
        if transcript:
            data = with_transcript(data, transcript)
        store, _res = require_parity_store(
            explicit=parity_store or None,
            start_dir=resolve_start_dir(judgement_path),
        )
        rec = append_judgement(store.root, data)
    except (JudgementError, ParityStoreConfigError, ParityStoreUnavailableError, tomllib.TOMLDecodeError, OSError) as exc:
        _fail(exc, json_out=json_out)
        return
    if json_out:
        print(json.dumps({"ok": True, "id": rec.id, "step": rec.step}, sort_keys=True))
    else:
        print(f"recorded {rec.id} ({rec.step})")


@judgement_app.command(name="show")
def judgement_show_cmd(
    judgement_id: str,
    *,
    parity_store: str = "",
) -> None:
    """Print one recorded judgement as JSON."""
    try:
        store, _res = require_parity_store(explicit=parity_store or None)
        rec = load_judgement(store.root, judgement_id)
    except (JudgementError, ParityStoreConfigError, ParityStoreUnavailableError) as exc:
        _fail(exc, json_out=False)
        return
    print(json.dumps(rec.to_dict(), indent=2, sort_keys=True))
