"""Content-addressed storage for registry snapshots and immutable drift records (WP10a).

Layout inside ``ParityStore``:
- CAS blobs: ``<store>/<sha[:2]>/<sha>`` (canonical UTF-8 JSON for surface, alias_map, axes, config)
- Registry manifests: ``<store>/registries/<registry_id>/manifest.json``
- Immutable drift records: ``<store>/drifts/<drift_run_id>.json``
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from bathos.parity.schema import canonical_json, is_sha256_hex
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    validate_safe_store_segment,
)
from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    DriftRecord,
    ReferenceSurface,
    RegistrySnapshot,
    canonicalize_alias_map,
    canonicalize_axes,
    compute_registry_id,
)


class RegistryIntegrityError(ValueError):
    """Raised when a registry manifest or CAS blob fails digest verification."""


def _store_canonical_json_blob(store: ParityStore, payload: Any) -> str:
    data = canonical_json(payload).encode("utf-8")
    return store.put_bytes(data)


def _load_json_blob(store: ParityStore, sha256: str, *, label: str) -> Any:
    raw = store.get_bytes(sha256)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryIntegrityError(f"Corrupt JSON in {label} blob {sha256}: {exc}") from exc


def save_registry(
    store: ParityStore,
    snapshot: RegistrySnapshot,
    *,
    extraction_config: dict[str, Any] | None = None,
) -> Path:
    """Persist CAS blobs and ``<store>/registries/<registry_id>/manifest.json``."""
    surface_dict = snapshot.surface.to_dict()
    alias_list = canonicalize_alias_map(snapshot.alias_map)
    axes_list = canonicalize_axes(snapshot.axes)

    expected_id = compute_registry_id(snapshot.surface, snapshot.alias_map, snapshot.axes)
    if snapshot.registry_id != expected_id:
        raise RegistryIntegrityError(
            f"Cannot save registry with mismatched registry_id {snapshot.registry_id!r} != {expected_id!r}"
        )

    surface_sha = _store_canonical_json_blob(store, surface_dict)
    alias_sha = _store_canonical_json_blob(store, alias_list)
    axes_sha = _store_canonical_json_blob(store, axes_list)

    config_sha = ""
    if extraction_config is not None:
        config_sha = _store_canonical_json_blob(store, extraction_config)

    manifest = {
        "schema_version": snapshot.schema_version,
        "registry_id": snapshot.registry_id,
        "family": snapshot.family,
        "created_at": snapshot.created_at,
        "surface_sha256": surface_sha,
        "alias_map_sha256": alias_sha,
        "axes_sha256": axes_sha,
        "extraction_config_sha256": config_sha,
        "commits": dict(sorted(snapshot.surface.commits.items())),
        "counts": {
            "knobs": len(snapshot.surface.knobs),
            "unresolved": len(snapshot.surface.unresolved),
            "alias_rows": len(alias_list),
            "axes": len(axes_list),
        },
    }

    def _populate(tmp_dir: Path) -> None:
        atomic_write_json(tmp_dir / "manifest.json", manifest)

    unit_dir = store.write_unit_dir(f"registries/{snapshot.registry_id}", _populate)
    return unit_dir / "manifest.json"


def resolve_registry_id(store: ParityStore, registry_id_or_prefix: str) -> str:
    """Resolve a full 64-hex ``registry_id`` or unique hex prefix (>=4 chars) in *store*."""
    norm = registry_id_or_prefix.strip().lower()
    if not norm or len(norm) < 4 or not all(c in "0123456789abcdef" for c in norm):
        raise ValueError(f"Invalid registry_id or prefix: {registry_id_or_prefix!r}")
    reg_root = store.root / "registries"
    if len(norm) == 64:
        manifest = reg_root / norm / "manifest.json"
        if manifest.is_file():
            return norm
        raise FileNotFoundError(f"Registry {norm} not found in {store.root}")
    if not reg_root.is_dir():
        raise FileNotFoundError(f"No registries found in {store.root}")
    matches = sorted(
        p.name
        for p in reg_root.iterdir()
        if p.is_dir() and is_sha256_hex(p.name) and p.name.startswith(norm) and (p / "manifest.json").is_file()
    )
    if not matches:
        raise FileNotFoundError(f"No registry matching prefix {registry_id_or_prefix!r} in {store.root}")
    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous registry prefix {registry_id_or_prefix!r}: matches {len(matches)} registries"
        )
    return matches[0]


def load_registry_manifest(store: ParityStore, registry_id_or_prefix: str) -> dict[str, Any]:
    """Load and structurally validate ``registries/<registry_id>/manifest.json``."""
    reg_id = resolve_registry_id(store, registry_id_or_prefix)
    manifest_path = store.root / "registries" / reg_id / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryIntegrityError(f"Unreadable registry manifest {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise RegistryIntegrityError(f"Registry manifest {manifest_path} must be a JSON object")
    if manifest.get("registry_id") != reg_id:
        raise RegistryIntegrityError(
            f"Manifest registry_id {manifest.get('registry_id')!r} != directory {reg_id!r}"
        )
    return manifest


def load_registry(store: ParityStore, registry_id_or_prefix: str) -> RegistrySnapshot:
    """Load a :class:`RegistrySnapshot` from *store*, verifying all CAS digests and ``registry_id``."""
    manifest = load_registry_manifest(store, registry_id_or_prefix)
    reg_id = str(manifest["registry_id"])
    surface_sha = str(manifest.get("surface_sha256", ""))
    alias_sha = str(manifest.get("alias_map_sha256", ""))
    axes_sha = str(manifest.get("axes_sha256", ""))
    for field_name, sha in (
        ("surface_sha256", surface_sha),
        ("alias_map_sha256", alias_sha),
        ("axes_sha256", axes_sha),
    ):
        if not is_sha256_hex(sha):
            raise RegistryIntegrityError(f"Manifest {reg_id} invalid {field_name}: {sha!r}")

    surface_raw = _load_json_blob(store, surface_sha, label="surface")
    alias_raw = _load_json_blob(store, alias_sha, label="alias_map")
    axes_raw = _load_json_blob(store, axes_sha, label="axes")

    surface = ReferenceSurface.from_dict(surface_raw)
    alias_entries = tuple(AliasEntry.from_dict(item) for item in alias_raw)
    axes_entries = tuple(AxisEntry.from_dict(item) for item in axes_raw)

    # Verify canonical blob digests match the stored sha256s and recomputed registry_id.
    if hashlib.sha256(surface.to_canonical_json().encode("utf-8")).hexdigest() != surface_sha:
        raise RegistryIntegrityError(f"Surface blob canonical digest mismatch for {reg_id}")
    if hashlib.sha256(canonical_json(canonicalize_alias_map(alias_entries)).encode("utf-8")).hexdigest() != alias_sha:
        raise RegistryIntegrityError(f"Alias map blob canonical digest mismatch for {reg_id}")
    if hashlib.sha256(canonical_json(canonicalize_axes(axes_entries)).encode("utf-8")).hexdigest() != axes_sha:
        raise RegistryIntegrityError(f"Axes blob canonical digest mismatch for {reg_id}")

    recomputed = compute_registry_id(surface, alias_entries, axes_entries)
    if recomputed != reg_id:
        raise RegistryIntegrityError(
            f"Registry identity mismatch for {reg_id}: recomputed {recomputed}"
        )

    return RegistrySnapshot(
        registry_id=reg_id,
        surface=surface,
        alias_map=alias_entries,
        axes=axes_entries,
        family=str(manifest.get("family", "")),
        schema_version=str(manifest.get("schema_version", "1.0.0")),
        created_at=str(manifest.get("created_at", "")),
    )


def load_extraction_config(store: ParityStore, registry_id_or_prefix: str) -> dict[str, Any] | None:
    """Return optional stored extraction config dict for *registry_id*, or None."""
    manifest = load_registry_manifest(store, registry_id_or_prefix)
    config_sha = str(manifest.get("extraction_config_sha256", ""))
    if not config_sha:
        return None
    if not is_sha256_hex(config_sha):
        raise RegistryIntegrityError(
            f"Manifest {manifest.get('registry_id')} invalid extraction_config_sha256: {config_sha!r}"
        )
    loaded = _load_json_blob(store, config_sha, label="extraction_config")
    if not isinstance(loaded, dict):
        raise RegistryIntegrityError(f"Extraction config blob {config_sha} must be a JSON object")
    return loaded


def list_registries(store: ParityStore) -> list[dict[str, Any]]:
    """List all registry manifests stored under ``<store>/registries/``."""
    reg_root = store.root / "registries"
    if not reg_root.is_dir():
        return []
    manifests: list[dict[str, Any]] = []
    for entry in sorted(reg_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not is_sha256_hex(entry.name):
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        manifests.append(load_registry_manifest(store, entry.name))
    return manifests


def save_drift_record(store: ParityStore, record: DriftRecord) -> Path:
    """Persist an immutable drift record at ``<store>/drifts/<drift_run_id>.json``."""
    seg = validate_safe_store_segment(record.drift_run_id, "drift_run_id")
    drifts_dir = store.root / "drifts"
    target = drifts_dir / f"{seg}.json"
    if target.exists():
        raise FileExistsError(f"Immutable drift record already exists: {target}")
    atomic_write_json(target, record.to_dict())
    return target


def load_drift_record(store: ParityStore, drift_run_id: str) -> DriftRecord:
    """Load one drift record from ``<store>/drifts/<drift_run_id>.json``."""
    seg = validate_safe_store_segment(drift_run_id, "drift_run_id")
    target = store.root / "drifts" / f"{seg}.json"
    if not target.is_file():
        raise FileNotFoundError(f"Drift record not found: {target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    return DriftRecord.from_dict(payload)


def list_drift_records(
    store: ParityStore,
    *,
    registry_id: str | None = None,
) -> list[DriftRecord]:
    """List stored drift records, optionally filtered by *registry_id*."""
    drifts_dir = store.root / "drifts"
    if not drifts_dir.is_dir():
        return []
    records: list[DriftRecord] = []
    for path in sorted(drifts_dir.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        rec = DriftRecord.from_dict(payload)
        if registry_id is not None and rec.registry_id != registry_id:
            continue
        records.append(rec)
    records.sort(key=lambda r: (r.timestamp, r.drift_run_id))
    return records


def save_proving_record(store: ParityStore, record: Any) -> Path:
    """Persist an immutable proving-test record at ``<store>/proving/<proving_run_id>.json``."""
    payload = record.to_dict() if hasattr(record, "to_dict") else dict(record)
    proving_run_id = str(payload.get("proving_run_id", ""))
    seg = validate_safe_store_segment(proving_run_id, "proving_run_id")
    proving_dir = store.root / "proving"
    target = proving_dir / f"{seg}.json"
    if target.exists():
        raise FileExistsError(f"Immutable proving record already exists: {target}")
    atomic_write_json(target, payload)
    return target


def load_proving_record(store: ParityStore, proving_run_id: str) -> dict[str, Any]:
    """Load one proving-test record dict from ``<store>/proving/<proving_run_id>.json``."""
    seg = validate_safe_store_segment(proving_run_id, "proving_run_id")
    target = store.root / "proving" / f"{seg}.json"
    if not target.is_file():
        raise FileNotFoundError(f"Proving record not found: {target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RegistryIntegrityError(f"Proving record {target} must be a JSON object")
    return payload


def list_proving_records(
    store: ParityStore,
    *,
    registry_id: str | None = None,
    alias_map_sha256: str | None = None,
) -> list[dict[str, Any]]:
    """List stored proving-test record dicts, optionally filtered by *registry_id* or *alias_map_sha256*."""
    proving_dir = store.root / "proving"
    if not proving_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(proving_dir.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            continue
        if registry_id is not None and payload.get("registry_id") != registry_id:
            continue
        if alias_map_sha256 is not None and payload.get("alias_map_sha256") != alias_map_sha256:
            continue
        records.append(payload)
    records.sort(key=lambda r: (str(r.get("timestamp", "")), str(r.get("proving_run_id", ""))))
    return records
