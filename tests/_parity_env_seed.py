"""Seeds for the G06 and G07 checks in fixtures that are not about them (WP05a part B).

G06 needs our code key on every evidence run, and a dirty run needs a pin-record copy (G07). A fixture
that builds runs by hand has neither. :func:`install_code_key_seed` makes the G06 lookup return one
stable, complete file-hash key for every run. :func:`write_clean_pin_copy` stores a pin copy that meets
all eight conditions. Tests of G06 and G07 themselves do not install the seed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import bathos.parity.grader_env as grader_env
from bathos.parity.pin_copy import fields_from_pin, store_pin_copy

SEED_KEY = "c" * 64

#: The real lookups, captured before any test seeds them.
_REAL_OUR_CODE_KEYS = grader_env.our_code_keys
_REAL_REF_REV_CHECKOUT = grader_env.reference_revision_and_checkout


def install_code_key_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run with a real, complete stored key keeps it; every other run reads as carrying one seeded key.

    The pass-through keeps a fixture that stores a real key (``keyed_both_sides``) identical in this
    process and in a subprocess that verifies its result, where the seed is absent.
    """

    def _seeded(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        real = _REAL_OUR_CODE_KEYS(*args, **kwargs)
        if real and all(row.get("status") == "ok" for row in real):
            return real
        return [
            {
                "package": "seeded",
                "status": "ok",
                "code_digest": SEED_KEY,
                "scope": "package",
                "coverage": "exit_hook_only",
            }
        ]

    def _seeded_ref_check(
        manifests: Any,
        ref_entry: Any,
        store_root: Any,
        cache: Any,
        *,
        reference_runs_code: bool,
        **extra: Any,
    ) -> tuple[list[str], list[str], dict[str, Any]]:
        has_witnesses = any(isinstance(m, dict) and m.get("witnesses") is not None for m in manifests)
        rkind = ref_entry.get("kind") if isinstance(ref_entry, dict) else None
        is_release = rkind == "upstream_live" and any(
            k in (ref_entry.get("identity") or {}) for k in ("package", "version", "artifact_sha256")
        )
        if has_witnesses or rkind == "chained_record" or is_release:
            return _REAL_REF_REV_CHECKOUT(
                manifests,
                ref_entry,
                store_root,
                cache,
                reference_runs_code=reference_runs_code,
                **extra,
            )
        return [], [], {}

    monkeypatch.setattr(grader_env, "our_code_keys", _seeded)
    monkeypatch.setattr(grader_env, "reference_revision_and_checkout", _seeded_ref_check)
    # The scaffold declares jax and torch, which these fixtures never load, and their references carry no
    # reference env blob. Fixtures that are not about G07 declare no framework and a complete reference env.
    monkeypatch.setattr(grader_env, "declared_frameworks", lambda _decl: {"ours": [], "reference": []})
    monkeypatch.setattr(grader_env, "reference_env_complete", lambda *_a, **_k: [])


_FRAMEWORKS_SCAFFOLD = 'frameworks = { ours = ["jax"], reference = ["torch"] }'


def without_declared_frameworks(raw_toml: str) -> str:
    """The declaration text with no runtime framework named for either side (compared calls pass ["none"])."""
    assert _FRAMEWORKS_SCAFFOLD in raw_toml
    return raw_toml.replace(_FRAMEWORKS_SCAFFOLD, 'frameworks = { ours = ["none"], reference = ["none"] }')


def complete_reference_env_blob(store: Path) -> str:
    """Store a minimal reference env blob that reads complete. Returns its sha256."""
    from bathos.parity.store import ParityStore

    return ParityStore(store).put_bytes(b'{"env_completeness":"complete"}')


def keyed_both_sides(
    store: Path,
    run_id: str,
    package: str = "aminx",
    *,
    ours_arrays: dict[str, Any] | None = None,
    ref_arrays: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Compared-call records whose ``ours`` side points at a real stored WP56 key for *run_id*.

    For tests that verify through a subprocess (the in-process seed does not reach it).
    """
    import copy

    from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
    from tests._parity_compared_calls import both_sides, matching_both_sides

    rows = [{"module": package, "sha256": "a" * 64}]
    status = store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, [package])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    assert status == "stored"
    if ours_arrays is not None:
        records = copy.deepcopy(matching_both_sides(ours_arrays, ref_arrays))
    else:
        records = copy.deepcopy(both_sides())
    for rec in records:
        if rec["side"] == "ours":
            rec["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": package}
    return records


class _Pin:
    snapshot_mode = "full"
    wip_commit = "d" * 40
    wip_ref_ok = True
    run_ref_ok = True
    skipped_paths: tuple[str, ...] = ()
    ignored_declared_paths: tuple[str, ...] = ()
    unpinned_reason = ""


def pin_fields(**overrides: Any) -> dict[str, Any]:
    """The eight pin-copy fields of a run whose tree was fully snapshotted, with *overrides* applied."""
    fields = fields_from_pin(_Pin(), dirty=True)
    fields.update(overrides)
    return fields


def write_pin_copy(store: Path, run_id: str, **overrides: Any) -> str:
    """Store a pin copy for *run_id* in the parity store at *store*. Returns the stored status."""
    return store_pin_copy(
        run_id=run_id,
        fields=pin_fields(**overrides),
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
