"""Tests for registry data models, canonical registry_id, AxisBounds, and CAS store (WP10a)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bathos.parity.store import ParityStore
from bathos.registry.models import (
    AliasEntry,
    AxisBounds,
    AxisEntry,
    DriftRecord,
    KnobEntry,
    ReferenceSurface,
    RegistrySnapshot,
    compute_registry_id,
)
from bathos.registry.store import (
    RegistryIntegrityError,
    list_drift_records,
    list_registries,
    load_drift_record,
    load_extraction_config,
    load_registry,
    save_drift_record,
    save_registry,
)


def _sample_surface() -> ReferenceSurface:
    return ReferenceSurface(
        commits={"demo": "a" * 40},
        extractor="python_ast",
        extractor_sha256="b" * 64,
        knobs=(
            KnobEntry(
                repo="demo",
                ref="demo_cli__temperature",
                type="float",
                default_repr="0.1",
                source="cli.py",
                line=12,
                resolved=True,
            ),
            KnobEntry(
                repo="demo",
                ref="demo_cli__seed",
                type="int",
                default_repr="0",
                source="cli.py",
                line=10,
                resolved=True,
            ),
        ),
    )


def _sample_aliases() -> tuple[AliasEntry, ...]:
    return (
        AliasEntry(
            ref="__demo_only__extra",
            targets=("extra",),
            equivalence="aminx_extension",
            upstream=False,
            note="local extension",
        ),
        AliasEntry(
            ref="demo_cli__temperature",
            targets=("temperature",),
            equivalence="identical",
            parity_test_ids=("tests/test_temp.py::test_temp",),
            note="exact match",
        ),
    )


def _sample_axes() -> tuple[AxisEntry, ...]:
    return (
        AxisEntry(
            name="seq_len",
            kind="length_bin",
            values=("128-512",),
            tier="production_shape",
            bounds=AxisBounds(
                shapes={"n_residues": (128, 512)},
                padding_bins=(128, 256, 512),
                batch_sizes=(1, 4),
                dataset_sha256="c" * 64,
            ),
            judgement_id="jdg_0123456789abcdef",
        ),
    )


def test_registry_id_is_deterministic_across_ordering_and_roundtrip() -> None:
    s1 = _sample_surface()
    s2 = ReferenceSurface(
        commits={"demo": "a" * 40},
        extractor="python_ast",
        extractor_sha256="b" * 64,
        knobs=tuple(reversed(s1.knobs)),
    )
    a1 = _sample_aliases()
    a2 = tuple(reversed(a1))
    ax = _sample_axes()

    id1 = compute_registry_id(s1, a1, ax)
    id2 = compute_registry_id(s2, a2, ax)
    assert id1 == id2
    assert len(id1) == 64

    # Round-trip via dict preserves identical registry_id
    s_rt = ReferenceSurface.from_dict(json.loads(json.dumps(s1.to_dict())))
    a_rt = [AliasEntry.from_dict(x.to_dict()) for x in a1]
    ax_rt = [AxisEntry.from_dict(x.to_dict()) for x in ax]
    assert compute_registry_id(s_rt, a_rt, ax_rt) == id1

    # aminx_extension normalized to extension
    assert a1[0].equivalence == "extension"


def test_axis_bounds_validation_and_g19_shape_checks() -> None:
    with pytest.raises(ValueError, match="min > max"):
        AxisBounds(shapes={"n_residues": (512, 128)})

    with pytest.raises(ValueError, match="not bool"):
        AxisBounds(shapes={"n_residues": (True, 10)})  # type: ignore[dict-item]

    with pytest.raises(ValueError, match="not bool"):
        AxisBounds(padding_bins=(True,))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="not bool"):
        AxisBounds(batch_sizes=(False,))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="64-hex"):
        AxisBounds(shapes={"n_residues": (1, 10)}, dataset_sha256="not-hex")

    with pytest.raises(ValueError, match="production_shape"):
        AxisEntry(name="len", kind="length_bin", tier="production_shape", bounds=None)

    with pytest.raises(ValueError, match="production_shape"):
        AxisEntry(name="len", kind="length_bin", tier="production_shape", bounds=AxisBounds())

    bounds = AxisBounds(
        shapes={"n_residues": (128, 512)},
        padding_bins=(128, 256, 512),
        batch_sizes=(1, 4),
        dataset_sha256="c" * 64,
    )
    assert (
        bounds.validate_input_shapes(
            {"n_residues": 256, "padding_bin": 256, "batch_size": 4},
            dataset_sha256="c" * 64,
        )
        == []
    )

    toy_violations = bounds.validate_input_shapes(
        {"n_residues": 16, "padding_bin": 32, "batch_size": 2},
        dataset_sha256="d" * 64,
    )
    assert len(toy_violations) == 4


def test_cas_store_save_load_tamper_detection_and_immutability(tmp_path: Path) -> None:
    store = ParityStore(tmp_path / "parity_store")
    snap = RegistrySnapshot.build(
        surface=_sample_surface(),
        alias_map=_sample_aliases(),
        axes=_sample_axes(),
        family="demo",
        created_at="2026-12-07T00:00:00+00:00",
    )
    cfg = {"repo": "demo", "extract_argparse": True}
    manifest_path = save_registry(store, snap, extraction_config=cfg)
    assert manifest_path == store.root / "registries" / snap.registry_id / "manifest.json"
    assert manifest_path.is_file()

    # Prefix lookup & full load
    loaded = load_registry(store, snap.registry_id[:12])
    assert loaded.registry_id == snap.registry_id
    assert compute_registry_id(loaded.surface, loaded.alias_map, loaded.axes) == snap.registry_id
    assert load_extraction_config(store, snap.registry_id) == cfg
    assert len(list_registries(store)) == 1

    # Tampering with manifest surface_sha256 or CAS blob fails closed
    bad_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bad_manifest["registry_id"] = "f" * 64
    manifest_path.write_text(json.dumps(bad_manifest), encoding="utf-8")
    with pytest.raises(RegistryIntegrityError):
        load_registry(store, snap.registry_id)

    # Restore manifest, tamper with drift immutability check
    drift = DriftRecord(
        drift_run_id="drift_001",
        registry_id=snap.registry_id,
        status="pass",
        status_detail="pass",
        pinned_commits={"demo": "a" * 40},
        checked_commits={"demo": "a" * 40},
        bth_run_id="run_001",
        host="localhost",
        timestamp="2026-12-07T00:01:00+00:00",
    )
    drift_path = save_drift_record(store, drift)
    assert drift_path == store.root / "drifts" / "drift_001.json"
    assert load_drift_record(store, "drift_001") == drift
    assert list_drift_records(store, registry_id=snap.registry_id) == [drift]

    with pytest.raises(FileExistsError):
        save_drift_record(store, drift)
