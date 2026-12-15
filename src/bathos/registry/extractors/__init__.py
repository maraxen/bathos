"""Knob extractor plugin protocol and ``bathos.knob_extractors`` entry-point loader (WP10a)."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from bathos.registry.models import ReferenceSurface

ENTRY_POINT_GROUP = "bathos.knob_extractors"


@runtime_checkable
class KnobExtractor(Protocol):
    """Plugin contract for knob extractors (§8.2 contract 4)."""

    name: str

    def extractor_sha256(self) -> str:
        """Return the SHA-256 hex digest of the extractor implementation."""
        ...

    def extract(
        self,
        checkout: Path,
        commit: str,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ReferenceSurface:
        """Extract a :class:`ReferenceSurface` from *checkout* at pinned *commit*."""
        ...


def _instantiate_extractor(loaded: Any) -> KnobExtractor:
    instance = loaded() if isinstance(loaded, type) else loaded
    if not isinstance(instance, KnobExtractor):
        raise TypeError(
            f"Loaded knob extractor {loaded!r} does not satisfy KnobExtractor protocol"
        )
    return instance


def list_extractors() -> dict[str, str]:
    """Return discovered ``bathos.knob_extractors`` entry points mapping ``name -> value``."""
    discovered: dict[str, str] = {}
    eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for ep in sorted(
        eps,
        key=lambda item: (item.name, 1 if item.value.startswith("bathos.") else 0, item.value),
    ):
        discovered[ep.name] = ep.value
    # Guarantee built-in extractors are discoverable even under raw PYTHONPATH without .dist-info.
    discovered.setdefault("manual", "bathos.registry.extractors.manual:ManualExtractor")
    discovered.setdefault("python_ast", "bathos.registry.extractors.python_ast:PythonAstExtractor")
    discovered.setdefault("wasm_exports", "bathos.registry.extractors.wasm_exports:WasmExportsExtractor")
    return discovered


def load_extractor(name: str = "python_ast") -> KnobExtractor:
    """Load and instantiate a registered :class:`KnobExtractor` by *name*."""
    eps = [
        ep
        for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        if ep.name == name
    ]
    eps.sort(key=lambda ep: (0 if ep.value.startswith("bathos.") else 1, ep.value))
    for ep in eps:
        return _instantiate_extractor(ep.load())

    if name == "python_ast":
        from bathos.registry.extractors.python_ast import PythonAstExtractor

        return PythonAstExtractor()
    if name == "manual":
        from bathos.registry.extractors.manual import ManualExtractor

        return ManualExtractor()
    if name == "wasm_exports":
        from bathos.registry.extractors.wasm_exports import WasmExportsExtractor

        return WasmExportsExtractor()

    available = ", ".join(sorted(list_extractors())) or "<none>"
    raise LookupError(
        f"Unknown knob extractor {name!r} in group {ENTRY_POINT_GROUP!r}; available: {available}"
    )
