"""Pin-record copy in the parity store (WP12c; spec 261123 §3.11.2, "the pin snapshot counts as a stored patch").

The run's pin record lives in `.bth/refs/manifest.jsonl`, which is gitignored and not a grade input.
At run time the runner copies the pin record's fields into the parity store, keyed by run id. The
grader reads that copy, never the manifest.

Layout, under the configured parity store:
- the canonical JSON of the copy, content-addressed under ``<root>/<sha[:2]>/<sha>`` (``put_bytes``);
- ``pins/<run_id>.json``: an index ``{schema, run_id, pin_sha256}``, written atomically.

Recording never fails or delays a run. Every failure becomes a ``failed:<reason>`` status returned
to the caller. Standard library only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.git_pin import manifest_entry
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    resolve_parity_store,
    validate_safe_store_segment,
)

PIN_COPY_SCHEMA = "bathos.pin_copy/1"
#: The pin-record fields the grader needs (spec §3.11.2 and the WP12c body).
PIN_COPY_FIELDS = (
    "dirty",
    "snapshot_mode",
    "wip_commit",
    "wip_ref_ok",
    "run_ref_ok",
    "skipped_paths",
    "ignored_declared_paths",
    "unpinned_reason",
)
STATUS_STORED = "stored"
STATUS_NO_STORE = "failed:no_parity_store"


class PinCopyError(ValueError):
    """Raised when a stored pin copy is missing or does not verify."""


def copy_fields(pin: Mapping[str, Any]) -> dict[str, Any]:
    """The copied fields of a pin result. Tuples become lists so the JSON is canonical."""
    out: dict[str, Any] = {}
    for name in PIN_COPY_FIELDS:
        value = pin.get(name)
        if isinstance(value, tuple):
            value = list(value)
        out[name] = value
    return out


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def store_pin_copy(
    *, run_id: str, cwd: Path, environ: Mapping[str, str], pin: Mapping[str, Any] | None = None
) -> str:
    """Copy the run's pin record fields into the configured parity store. Returns a status; never raises.

    The pin record is the run's manifest entry, which ``pin_run`` appends before the child starts
    (``pin`` is taken from there when not given). With no parity store configured the status is
    ``failed:no_parity_store`` and nothing is written.
    """
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        resolution = resolve_parity_store(start_dir=cwd, env=dict(environ))
        if resolution.path is None:
            return STATUS_NO_STORE
        if pin is None:
            pin = manifest_entry(seg, cwd)
        if pin is None:
            return "failed:no_pin_record"
        store = ParityStore(resolution.path, max_files=resolution.max_files, max_bytes=resolution.max_bytes)
        blob = _canonical({"schema": PIN_COPY_SCHEMA, "run_id": seg, "fields": copy_fields(pin)})
        pin_sha = store.put_bytes(blob)
        atomic_write_json(
            store.root / "pins" / f"{seg}.json",
            {"schema": PIN_COPY_SCHEMA, "run_id": seg, "pin_sha256": pin_sha},
        )
        return STATUS_STORED
    except Exception as exc:  # noqa: BLE001 - a copy failure must never fail or delay the run
        return f"failed:{type(exc).__name__}"


def load_pin_copy(store_root: Path | str, run_id: str) -> dict[str, Any]:
    """The stored pin fields for *run_id*, verified against their digest.

    Raises :class:`PinCopyError` when the index or blob is missing, malformed or does not match.
    """
    seg = validate_safe_store_segment(run_id, "run_id")
    store = ParityStore(store_root)
    index_path = store.root / "pins" / f"{seg}.json"
    if not index_path.is_file():
        raise PinCopyError(f"no pin copy for run {seg!r}")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        data = store.get_bytes(index["pin_sha256"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PinCopyError(f"pin copy for run {seg!r} is unreadable: {exc}") from exc
    body = json.loads(data.decode("utf-8"))
    if body.get("run_id") != seg or body.get("schema") != PIN_COPY_SCHEMA:
        raise PinCopyError(f"pin copy for run {seg!r} does not name this run")
    return dict(body["fields"])
