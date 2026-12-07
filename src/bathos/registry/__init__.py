"""Knob and axis registry package (spec 261123 §4, WP10a)."""

from __future__ import annotations

from bathos.registry.aminx_adapter import (
    AminxFamilySpec,
    AminxSlice,
    load_aminx_fixtures,
)
from bathos.registry.drift import DriftResult, run_registry_drift
from bathos.registry.extractors import KnobExtractor, list_extractors, load_extractor
from bathos.registry.extractors.python_ast import (
    CheckoutError,
    DirtyCheckoutError,
    PinnedCommitMismatchError,
    PythonAstConfig,
    PythonAstExtractor,
    extract_knobs_run,
    verify_checkout,
)
from bathos.registry.models import (
    EQUIVALENCES,
    VALID_DRIFT_STATUSES,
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
    load_registry,
    save_drift_record,
    save_registry,
)

__all__ = [
    "EQUIVALENCES",
    "VALID_DRIFT_STATUSES",
    "AliasEntry",
    "AminxFamilySpec",
    "AminxSlice",
    "AxisBounds",
    "AxisEntry",
    "CheckoutError",
    "DirtyCheckoutError",
    "DriftRecord",
    "DriftResult",
    "KnobEntry",
    "KnobExtractor",
    "PinnedCommitMismatchError",
    "PythonAstConfig",
    "PythonAstExtractor",
    "ReferenceSurface",
    "RegistryIntegrityError",
    "RegistrySnapshot",
    "compute_registry_id",
    "extract_knobs_run",
    "list_drift_records",
    "list_extractors",
    "list_registries",
    "load_aminx_fixtures",
    "load_drift_record",
    "load_extractor",
    "load_registry",
    "run_registry_drift",
    "save_drift_record",
    "save_registry",
    "verify_checkout",
]
