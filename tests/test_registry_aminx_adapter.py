"""Tests for read-only aminx adapter using real aminx fixtures and family slicing (WP10a)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bathos.parity.store import ParityStore
from bathos.registry.aminx_adapter import (
    load_aminx_fixtures,
    parse_aminx_reference_surfaces,
)
from bathos.registry.models import compute_registry_id
from bathos.registry.store import load_registry, save_registry

AMINO_SURFACES = Path("/home/marielle/projects/aminx/tests/knob_gate/reference_surfaces.py")
AMINO_ALIAS_MAP = Path("/home/marielle/projects/aminx/tests/knob_gate/alias_map.toml")


@pytest.mark.skipif(
    not (AMINO_SURFACES.is_file() and AMINO_ALIAS_MAP.is_file()),
    reason="aminx fixtures absent on host",
)
def test_load_real_aminx_fixtures_full_and_preserves_d5_and_manual() -> None:
    snap = load_aminx_fixtures(AMINO_SURFACES, AMINO_ALIAS_MAP)

    # All 555 upstream knobs + 571 alias rows load (including empty notes per D5)
    assert len(snap.surface.knobs) == 555
    assert len(snap.alias_map) == 571

    # aminx_extension normalized -> extension; none left as aminx_extension
    assert all(row.equivalence != "aminx_extension" for row in snap.alias_map)
    ext_rows = [row for row in snap.alias_map if row.equivalence == "extension"]
    assert len(ext_rows) == 16
    assert all(row.upstream is False for row in ext_rows)

    # Empty notes preserved (D5 separation of load vs lint)
    assert any(row.note == "" for row in snap.alias_map)

    # FAMPNN_COMMIT parsed from inside # MANUAL block; manual entries flagged is_manual=True
    assert snap.surface.commits["fampnn"] == "aaf788b1502ad95d5c5a84455cfc53f2544f3b45"
    assert snap.surface.commits["frustra"] == "3a03cdc300bfe24c4bb70e60207118532bc73b3b"
    assert snap.surface.extractor_sha256 == (
        "dcfd2039e7de0e65dac53d189ba8e085669b38353f115836c0a062a442c2359d"
    )
    by_ref = {k.ref: k for k in snap.surface.knobs}
    assert by_ref["fampnn__seed"].is_manual is True
    assert by_ref["frustra_cli__checkpoint"].is_manual is True
    assert by_ref["laser_checkpoint__build_hydrogens"].is_manual is False


@pytest.mark.skipif(
    not (AMINO_SURFACES.is_file() and AMINO_ALIAS_MAP.is_file()),
    reason="aminx fixtures absent on host",
)
def test_aminx_family_slicing_frustra_and_cas_roundtrip(tmp_path: Path) -> None:
    snap = load_aminx_fixtures(AMINO_SURFACES, AMINO_ALIAS_MAP, family="frustra")
    assert snap.family == "frustra"
    assert snap.surface.commits == {"frustra": "3a03cdc300bfe24c4bb70e60207118532bc73b3b"}

    # 16 FrustraModelKnobs upstream fields + 1 extension row = 17 alias rows
    assert len(snap.surface.knobs) == 16
    assert all(k.repo == "frustra" for k in snap.surface.knobs)
    assert len(snap.alias_map) == 17

    non_excluded_upstream = [
        r for r in snap.alias_map if r.upstream and r.equivalence != "exclusion"
    ]
    exclusions = [r for r in snap.alias_map if r.equivalence == "exclusion"]
    extensions = [r for r in snap.alias_map if not r.upstream]
    assert len(non_excluded_upstream) == 4
    assert len(exclusions) == 12
    assert len(extensions) == 1
    assert extensions[0].ref == "__aminx_only__frustra_dtype"
    assert extensions[0].equivalence == "extension"

    # Alias family name "frustrampnn" resolves identically
    snap_alias = load_aminx_fixtures(AMINO_SURFACES, AMINO_ALIAS_MAP, family="frustrampnn")
    assert snap_alias.registry_id == snap.registry_id

    # Store round-trip preserves registry_id
    store = ParityStore(tmp_path / "store")
    save_registry(store, snap)
    reloaded = load_registry(store, snap.registry_id)
    assert reloaded.registry_id == snap.registry_id
    assert compute_registry_id(reloaded.surface, reloaded.alias_map, reloaded.axes) == snap.registry_id


def test_aminx_adapter_never_imports_or_executes_surfaces_file(tmp_path: Path) -> None:
    poisoned = tmp_path / "reference_surfaces.py"
    pin = "1" * 40
    poisoned.write_text(
        f"""raise RuntimeError("MUST NEVER BE EXECUTED OR IMPORTED")
from dataclasses import dataclass
FRUSTRAMPNN_COMMIT = "{pin}"
@dataclass(frozen=True)
class FrustraModelKnobs:
    frustra_cli__checkpoint: str = ""  # type=str; src/main.py:51
""",
        encoding="utf-8",
    )
    surface = parse_aminx_reference_surfaces(poisoned, family="frustra")
    assert surface.commits == {"frustra": pin}
    assert len(surface.knobs) == 1
    assert surface.knobs[0].ref == "frustra_cli__checkpoint"
    assert surface.knobs[0].source == "src/main.py"
    assert surface.knobs[0].line == 51
