"""Pin-record copy in the parity store (WP12c; spec 261123 §3.11.2, "the pin snapshot counts as a stored patch").

The run's pin record lives in `.bth/refs/manifest.jsonl`, which is gitignored and not a grade input.
The runner copies the pin fields into the parity store, keyed by run id, so the grader reads the copy
and never the manifest. The fields come from the in-memory pin result and the git state's dirty
flag, the same values pin_run writes to the manifest. The manifest is not read again.

Layout, under the configured parity store:
- the canonical JSON of the copy, content-addressed under ``<root>/<sha[:2]>/<sha>`` (``put_small_bytes``,
  which skips the whole-store quota walk; the copy is a few hundred bytes);
- ``pins/<run_id>.json``: an index ``{schema, run_id, status, pin_sha256}``, written atomically. Its
  ``status`` is ``stored`` or ``failed:<reason>``, so a later reader finds the outcome per run id even
  when the copy itself failed.

Recording never fails or delays a run. Every failure becomes a status. Standard library only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    resolve_parity_store,
    validate_safe_store_segment,
)

PIN_COPY_SCHEMA = "bathos.pin_copy/1"
#: The eight fields of the pin record the grader needs (spec §3.11.2 and the WP12c body).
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
    """Raised when a stored pin copy is missing, was not stored, or does not verify."""


def fields_from_pin(pin: Any, *, dirty: bool) -> dict[str, Any]:
    """The eight copied fields, from the run's in-memory pin result and its dirty flag.

    ``dirty`` is the git state's flag, the value ``pin_run`` writes as ``dirty``. Tuples become lists.
    """
    out: dict[str, Any] = {"dirty": bool(dirty)}
    for name in PIN_COPY_FIELDS[1:]:
        value = getattr(pin, name, None)
        if isinstance(value, tuple):
            value = list(value)
        out[name] = value
    return out


def _checked_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    if set(fields) != set(PIN_COPY_FIELDS):
        raise ValueError(f"pin copy needs exactly the fields {list(PIN_COPY_FIELDS)}")
    return {name: fields[name] for name in PIN_COPY_FIELDS}


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def store_pin_copy(*, run_id: str, fields: Mapping[str, Any], cwd: Path, environ: Mapping[str, str]) -> str:
    """Copy the run's pin fields into the configured parity store. Returns a status; never raises.

    With no parity store configured the status is ``failed:no_parity_store`` and nothing is written.
    With a store, the index is written even when the copy fails, carrying the failure as its status.
    """
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        resolution = resolve_parity_store(start_dir=cwd, env=dict(environ))
        if resolution.path is None:
            return STATUS_NO_STORE
        store = ParityStore(resolution.path)
    except Exception as exc:  # noqa: BLE001 - a copy failure must never fail or delay the run
        return f"failed:{type(exc).__name__}"
    try:
        body = {"schema": PIN_COPY_SCHEMA, "run_id": seg, "fields": _checked_fields(fields)}
        status = STATUS_STORED
        pin_sha: str | None = store.put_small_bytes(_canonical(body))
    except Exception as exc:  # noqa: BLE001
        status = f"failed:{type(exc).__name__}"
        pin_sha = None
    try:
        atomic_write_json(
            store.root / "pins" / f"{seg}.json",
            {"schema": PIN_COPY_SCHEMA, "run_id": seg, "status": status, "pin_sha256": pin_sha},
        )
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    return status


def load_pin_copy(store_root: Path | str, run_id: str) -> dict[str, Any]:
    """The stored pin fields for *run_id*, verified. Malformed content raises :class:`PinCopyError`."""
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
    except ValueError as exc:
        raise PinCopyError(f"invalid run id {run_id!r}: {exc}") from exc
    store = ParityStore(store_root)
    index_path = store.root / "pins" / f"{seg}.json"
    if not index_path.is_file():
        raise PinCopyError(f"no pin copy for run {seg!r}")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PinCopyError(f"pin index for run {seg!r} is unreadable: {exc}") from exc
    if not isinstance(index, Mapping) or index.get("run_id") != seg:
        raise PinCopyError(f"pin index for run {seg!r} does not name this run")
    if index.get("status") != STATUS_STORED:
        raise PinCopyError(f"pin copy for run {seg!r} was not stored: {index.get('status')!r}")
    sha = index.get("pin_sha256")
    if not isinstance(sha, str):
        raise PinCopyError(f"pin index for run {seg!r} has no pin_sha256")
    try:
        data = store.get_bytes(sha)
    except (OSError, ValueError) as exc:
        raise PinCopyError(f"pin copy blob for run {seg!r} does not verify: {exc}") from exc
    try:
        body = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise PinCopyError(f"pin copy for run {seg!r} is not JSON: {exc}") from exc
    if not isinstance(body, Mapping) or body.get("run_id") != seg or body.get("schema") != PIN_COPY_SCHEMA:
        raise PinCopyError(f"pin copy for run {seg!r} does not name this run")
    fields = body.get("fields")
    if not isinstance(fields, Mapping) or set(fields) != set(PIN_COPY_FIELDS):
        raise PinCopyError(f"pin copy for run {seg!r} does not carry the eight pin fields")
    return {name: fields[name] for name in PIN_COPY_FIELDS}
