"""G06 (our code key) and G07 (environment, runtime, git state) for one cell (WP05a part B).

Both checks read only what a run recorded; nothing is resolved or fetched at grade time. The grader
turns the findings into cell flags. Only a ``pass`` cell becomes ``inconclusive`` (reason
``revision_mismatch`` for G06, ``env_partial`` for G07); a ``not_run`` or ``fail`` cell keeps its verdict
and gains the flags. The facts that decided (code keys, loaded-record and pin-copy digests) are recorded in
the cell's ``env_evidence``, and ``grade --verify`` re-reads and compares them.

G06, implemented
- every evidence run carries our code key: the WP56 file-hash key row, found through the deferred pointer
  in the run's ``ours`` compared-call records (``exit_shim.code_key_for``). No pointer, no stored row, a
  ``failed:*`` row, a row with a missing or non-64-hex ``code_digest`` (or ``key`` in ``/3`` records), or a ``coverage`` other than
  ``exit_hook_only`` (the only value WP56 writes): ``code_key_absent``.
- a row with ``scope: main_script_only`` (or the package ``__main__``) does NOT satisfy G06 on its own
  (``code_key_script_scope``). It counts only beside a valid package-scope row of the same run, and then its
  (package, key) pair joins the run's pooled key set (owner ruling D-S). A run with both rows pooled with a run
  that has only the package row gives ``code_key_mismatch``. With no valid package row beside it,
  it is flagged as before.
- pooled runs share one key (``code_key_mismatch``). Our git revision is never compared with a declared commit.
- The key's package is NOT tied to the declaration. The declaration names the implementation
  (``implementation.name``, schema.py:730) but no Python package or entry callable, and none is invented here.
  The package comes from the ``ours`` records' pointers; each must be keyed and pooled runs must agree.
- reference revisions in the runs equal the declared ones: ``upstream_live`` commit form checks in-run checkout
  HEAD (``reference_commit_mismatch`` / ``reference_commit_unverified``); release form checks wheel file sha256,
  installed name and version, and wheel ``RECORD`` entry hash, or executable sha256 (``reference_wheel_sha256_mismatch``,
  ``reference_version_mismatch``, ``reference_record_hash_mismatch``, ``reference_executable_sha256_mismatch``,
  ``reference_release_unverified``); ``chained_record`` verifies checkout HEAD plus base result hash/id/declaration
  and flags unresolved bases (``base_record_mismatch`` / ``base_record_unresolved``).

G07, implemented
- ``env_completeness == complete`` on the run row (``env_capture.pool_complete``), for our side;
- for a cell whose pairing is ``live`` (the reference ran in the evidence run; spec §3.3, §6.4 "per side"),
  the manifest's ``ref_env_blob_sha256`` blob must exist and read ``env_completeness == complete``. If every
  reference-side compared-call ``pid`` also appears among the ours-side pids (one process), it may equal our
  own blob; otherwise (or with a missing pid) it must differ from it (``reference_env_is_ours``). A fixture-paired cell has no reference side here (the producer key covers it,
  §3.15.3). A cell with no pairing falls back to the reference kind (the kinds that can be live);
- runtime fields come only from compared-call records, and the frameworks that must be loaded come from the
  DECLARATION (``[environment].frameworks.<side>``, schema.py:1153-1160), not from what the script passed to
  ``compared_call``. A declared framework that the side's process never loaded (``absent``, or not declared by
  the script, so ``not_applicable``) is partial. A script list that disagrees with the declaration is also
  flagged ``framework_declaration_mismatch`` (no extra verdict change);
- a record on a side that runs code with no ``runtime`` block, an empty one, or a ``runtime_complete`` that is
  not true (or that recomputation from the block contradicts) is partial: a missing block is never trusted;
- pooled runs agree on the runtime block, static pool-critical environment fields, and ``git_sha``, per side;
- a clean reference checkout is required (``reference_checkout_dirty``);
- a usable git state (a 40-hex ``git_hash``, a provenance source other than ``none``);
- a dirty implementation tree needs a pin snapshot: the run's pin-record copy meets all eight conditions
  (spec §3.11.2). Its snapshot commit is named in the cell's evidence.

G07, pending (Ring 3 / WP12b)
- the stored-patch alternative to a pin snapshot (WP12b, not built).
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import re
import shlex
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.env_capture import pool_complete
from bathos.parity.compared_call import (
    CODE_KEY_ENTRY_POINT_GROUP,
    DECLARABLE_FRAMEWORKS,
    RUNTIME_FRAMEWORKS,
)
from bathos.parity.exit_shim import ExitShimError, code_key_for
from bathos.parity.pin_copy import PinCopyError, load_pin_copy
from bathos.parity.schema import (
    LIVE_PAIRING_ALLOWED_REFS,
    parse_base_record_ref,
    resolve_authoritative_reference,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run

REASON_REVISION_MISMATCH = "revision_mismatch"
REASON_BASE_RECORD_UNRESOLVED = "base_record_unresolved"
REASON_ENV_PARTIAL = "env_partial"

FLAG_CODE_KEY_ABSENT = "code_key_absent"
FLAG_CODE_KEY_SCRIPT_SCOPE = "code_key_script_scope"
FLAG_CODE_KEY_MISMATCH = "code_key_mismatch"
FLAG_REF_COMMIT_MISMATCH = "reference_commit_mismatch"
FLAG_REF_COMMIT_UNVERIFIED = "reference_commit_unverified"
FLAG_REF_WHEEL_SHA_MISMATCH = "reference_wheel_sha256_mismatch"
FLAG_REF_VERSION_MISMATCH = "reference_version_mismatch"
FLAG_REF_RECORD_HASH_MISMATCH = "reference_record_hash_mismatch"
FLAG_REF_EXE_SHA_MISMATCH = "reference_executable_sha256_mismatch"
FLAG_REF_RELEASE_UNVERIFIED = "reference_release_unverified"
FLAG_BASE_RESULT_UNRESOLVED = "base_record_unresolved"
FLAG_BASE_RESULT_MISMATCH = "base_result_mismatch"

FLAG_ENV_INCOMPLETE = "env_incomplete"
FLAG_REF_ENV_INCOMPLETE = "reference_env_incomplete"
FLAG_RUNTIME_PARTIAL = "runtime_partial"
FLAG_RUNTIME_NOT_UNANIMOUS = "runtime_not_unanimous"
FLAG_STATIC_ENV_NOT_UNANIMOUS = "static_env_not_unanimous"
FLAG_GIT_SHA_NOT_UNANIMOUS = "git_sha_not_unanimous"
FLAG_REF_CHECKOUT_DIRTY = "reference_checkout_dirty"
FLAG_FRAMEWORK_MISMATCH = "framework_declaration_mismatch"
FLAG_UNKNOWN_FRAMEWORK = "unknown_declared_framework"
FLAG_REF_ENV_IS_OURS = "reference_env_is_ours"
FLAG_GIT_STATE_UNUSABLE = "git_state_unusable"
FLAG_DIRTY_NO_PIN_COPY = "dirty_no_pin_copy"
FLAG_TORCH_DEFAULT_DTYPE_MISMATCH = "torch_default_dtype_mismatch"
FLAG_TORCH_DEFAULT_DTYPE_ABSENT = "torch_default_dtype_absent"
FLAG_GPU_NONDETERMINISTIC_OPS = "gpu_nondeterministic_ops"
FLAG_GPU_TF32_ENABLED = "gpu_tf32_enabled"
FLAG_GPU_RUNTIME_UNVERIFIED = "gpu_runtime_unverified"
FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH = "xla_flags_mutated_post_launch"
#: One flag per failing pin condition: ``pin_snapshot_<field>``.
PIN_FLAG_PREFIX = "pin_snapshot_"

#: Tight-ULP threshold constants (spec §3.3 & Owner Decision A2).
TIGHT_ULP_EPS_MULTIPLE = 100.0
TF32_RTOL_ATOL_FLOOR = 1e-2
ATOL_ZERO_RTOL_TIGHT_CEILING = 1e-3

_FLOAT_EPS: dict[str, float] = {
    "float16": 2.0**-10,
    "bfloat16": 2.0**-7,
    "float32": 2.0**-23,
    "complex64": 2.0**-23,
    "float64": 2.0**-52,
    "complex128": 2.0**-52,
}
_INT_OR_BOOL_DTYPES = frozenset(
    {"bool", "uint8", "int8", "uint16", "int16", "uint32", "int32", "uint64", "int64"}
)
_TF32_SENSITIVE_DTYPES = frozenset({"float32", "complex64"})
_GPU_DEVICE_PLATFORMS = frozenset({"gpu", "cuda", "rocm"})
_ARM_ALIASES: dict[str, str] = {
    "f64": "float64",
    "float64": "float64",
    "fp64": "float64",
    "f32": "float32",
    "float32": "float32",
    "fp32": "float32",
    "f16": "float16",
    "float16": "float16",
    "fp16": "float16",
}

DTYPE_ALIASES: dict[str, str] = {
    "b1": "bool",
    "bool": "bool",
    "bool_": "bool",
    "u1": "uint8",
    "uint8": "uint8",
    "i1": "int8",
    "int8": "int8",
    "u2": "uint16",
    "uint16": "uint16",
    "i2": "int16",
    "int16": "int16",
    "u4": "uint32",
    "uint32": "uint32",
    "i4": "int32",
    "int32": "int32",
    "u8": "uint64",
    "uint64": "uint64",
    "i8": "int64",
    "int64": "int64",
    "f2": "float16",
    "float16": "float16",
    "fp16": "float16",
    "bf16": "bfloat16",
    "bfloat16": "bfloat16",
    "f4": "float32",
    "float32": "float32",
    "fp32": "float32",
    "f8": "float64",
    "float64": "float64",
    "fp64": "float64",
    "c8": "complex64",
    "complex64": "complex64",
    "c16": "complex128",
    "complex128": "complex128",
}
_DTYPE_ALIASES = DTYPE_ALIASES

#: Informational only: set no verdict by themselves.
INFORMATIONAL_FLAGS = frozenset({FLAG_FRAMEWORK_MISMATCH})

#: Reference kinds that run code in the evidence run: the kinds for which ``pairing = live`` is valid
#: (schema.LIVE_PAIRING_ALLOWED_REFS, spec §3.3). Used only when a cell carries no pairing; see
#: :func:`check_cell`.
REFERENCE_KINDS_THAT_RUN = LIVE_PAIRING_ALLOWED_REFS
#: The only coverage WP56 writes for a code key row.
ACCEPTED_KEY_COVERAGE = "exit_hook_only"

#: Sub-rules of still-pending codes applied early (empty once G06 and G07 are active in Ring 1).
PARTIALLY_APPLIED: dict[str, list[str]] = {}

G06_FLAGS = frozenset(
    {
        FLAG_CODE_KEY_ABSENT,
        FLAG_CODE_KEY_SCRIPT_SCOPE,
        FLAG_CODE_KEY_MISMATCH,
        FLAG_REF_COMMIT_MISMATCH,
        FLAG_REF_COMMIT_UNVERIFIED,
        FLAG_REF_WHEEL_SHA_MISMATCH,
        FLAG_REF_VERSION_MISMATCH,
        FLAG_REF_RECORD_HASH_MISMATCH,
        FLAG_REF_EXE_SHA_MISMATCH,
        FLAG_REF_RELEASE_UNVERIFIED,
        FLAG_BASE_RESULT_UNRESOLVED,
        FLAG_BASE_RESULT_MISMATCH,
    }
)

_FULL_SHA = re.compile(r"[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass
class CellEnvFindings:
    """The G06 and G07 findings for one cell. ``flags`` is empty when both pass."""

    g06_flags: list[str] = field(default_factory=list)
    g07_flags: list[str] = field(default_factory=list)
    snapshot_commits: list[dict[str, str]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        if FLAG_BASE_RESULT_UNRESOLVED in self.g06_flags:
            out.append(REASON_BASE_RECORD_UNRESOLVED)
        if any(f != FLAG_BASE_RESULT_UNRESOLVED for f in self.g06_flags):
            out.append(REASON_REVISION_MISMATCH)
        if any(f not in INFORMATIONAL_FLAGS for f in self.g07_flags):
            out.append(REASON_ENV_PARTIAL)
        return out

    @property
    def flags(self) -> list[str]:
        out = [*self.reasons, *self.g06_flags, *self.g07_flags]
        return out


def _normalize_friendly_dtype(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    for prefix in ("torch.", "jax.numpy.", "numpy.", "np."):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    s = s.lstrip("<>=|")
    return DTYPE_ALIASES.get(s)


def _tol_matches(
    tol: Mapping[str, Any],
    *,
    friendly_dtype: str,
    raw_dtype_str: str,
    comp_id: str,
) -> bool:
    tol_dtype = str(tol.get("dtype", "")).strip()
    tol_friendly = DTYPE_ALIASES.get(tol_dtype.lstrip("<>=|"), tol_dtype)
    if tol_dtype not in (friendly_dtype, raw_dtype_str) and tol_friendly != friendly_dtype:
        return False
    applies_to = tol.get("applies_to")
    if (
        not isinstance(applies_to, Sequence)
        or isinstance(applies_to, (str, bytes))
        or not applies_to
    ):
        return False
    return comp_id in applies_to or "*" in applies_to


def select_tolerance(
    declaration: Mapping[str, Any],
    cell_plan_entry: Mapping[str, Any],
    arr_dtype_str: str,
) -> dict[str, Any] | None:
    """Match a ``[[tolerance]]`` entry for *cell_plan_entry* and array dtype string (shared with ``grader.py``)."""
    tolerances = declaration.get("tolerance", [])
    if not tolerances:
        return None
    norm_dtype = arr_dtype_str.lstrip("<>=|")
    friendly = DTYPE_ALIASES.get(norm_dtype, arr_dtype_str)
    comp_id = str(cell_plan_entry.get("component_id", "model"))
    tol_id = cell_plan_entry.get("tolerance_id")
    if tol_id:
        for tol in tolerances:
            if tol.get("id") == tol_id:
                if _tol_matches(
                    tol, friendly_dtype=friendly, raw_dtype_str=arr_dtype_str, comp_id=comp_id
                ):
                    return dict(tol)
                return None
        return None
    for tol in tolerances:
        if _tol_matches(tol, friendly_dtype=friendly, raw_dtype_str=arr_dtype_str, comp_id=comp_id):
            return dict(tol)
    return None


_select_tolerance = select_tolerance


def _manifest_raw_dtypes(
    usable_manifests: Sequence[Mapping[str, Any]], *, prefer_reference: bool = False
) -> list[str]:
    """Collect raw array dtype strings from cell-evidence manifests."""
    out: list[str] = []
    seen: set[str] = set()
    for m in usable_manifests:
        if prefer_reference:
            ref_map = m.get("reference_arrays")
            ours_map = m.get("ours_arrays")
            maps = [ref_map] if isinstance(ref_map, Mapping) and ref_map else [ours_map]
        else:
            maps = [m.get("ours_arrays"), m.get("reference_arrays")]
        for arr_map in maps:
            if not isinstance(arr_map, Mapping):
                continue
            for desc in arr_map.values():
                if not isinstance(desc, Mapping):
                    continue
                dt = desc.get("dtype")
                if isinstance(dt, str) and dt.strip() and dt not in seen:
                    seen.add(dt)
                    out.append(dt)
    return out


def _fallback_tolerance_without_arrays(
    declaration: Mapping[str, Any] | None,
    plan_cell: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    """Resolve candidate tolerance entries when synthetic manifests carry no array descriptors."""
    if not isinstance(declaration, Mapping):
        return []
    tolerances = declaration.get("tolerance", [])
    if not isinstance(tolerances, list) or not tolerances:
        return []
    comp_id = (
        str(plan_cell.get("component_id", "model")) if isinstance(plan_cell, Mapping) else "model"
    )
    tol_id = plan_cell.get("tolerance_id") if isinstance(plan_cell, Mapping) else None
    matched: list[Mapping[str, Any]] = []
    for tol in tolerances:
        if not isinstance(tol, Mapping):
            continue
        if tol_id and tol.get("id") != tol_id:
            continue
        applies_to = tol.get("applies_to")
        if (
            isinstance(applies_to, Sequence)
            and not isinstance(applies_to, (str, bytes))
            and (comp_id in applies_to or "*" in applies_to)
        ):
            matched.append(tol)
            break
    return matched


def cell_requires_float64(
    plan_cell: Mapping[str, Any] | None,
    declaration: Mapping[str, Any] | None,
    usable_manifests: Sequence[Mapping[str, Any]],
) -> bool:
    """True when this cell compares float64 values (#6925).

    True if any matched tolerance ``dtype`` normalizes to ``float64``, OR
    ``plan_cell["knob_setting"].get("dtype")`` normalizes to ``float64``, OR (when neither sets a
    dtype, e.g. ``bitwise``) any array descriptor in ``usable_manifests`` (``ours_arrays`` or
    ``reference_arrays``) has normalized dtype ``float64`` (``<f8``).
    """
    all_raw_dtypes = _manifest_raw_dtypes(usable_manifests, prefer_reference=False)
    matched_tols: list[Mapping[str, Any]] = []
    if isinstance(declaration, Mapping):
        if all_raw_dtypes:
            for raw_dt in all_raw_dtypes:
                tol = select_tolerance(declaration, plan_cell or {}, raw_dt)
                if tol is not None:
                    matched_tols.append(tol)
        else:
            matched_tols = _fallback_tolerance_without_arrays(declaration, plan_cell)

    tol_dtypes = [
        dt
        for tol in matched_tols
        if (dt := _normalize_friendly_dtype(tol.get("dtype"))) is not None
    ]
    if "float64" in tol_dtypes:
        return True

    knob_dtype: str | None = None
    if isinstance(plan_cell, Mapping):
        knob = plan_cell.get("knob_setting")
        if isinstance(knob, Mapping) and knob.get("dtype") is not None:
            knob_dtype = _normalize_friendly_dtype(knob.get("dtype"))
            if knob_dtype == "float64":
                return True

    if tol_dtypes or knob_dtype is not None:
        return False

    return any(_normalize_friendly_dtype(raw_dt) == "float64" for raw_dt in all_raw_dtypes)


def cell_tolerance_spec_for_gpu(
    plan_cell: Mapping[str, Any] | None,
    declaration: Mapping[str, Any] | None,
    usable_manifests: Sequence[Mapping[str, Any]],
) -> list[tuple[str, float, float]]:
    """Resolve ``(tol_dtype, atol, rtol)`` strictly from matched tolerances against compared array dtypes."""
    if not isinstance(declaration, Mapping):
        return []
    raw_dtypes = _manifest_raw_dtypes(usable_manifests, prefer_reference=True)
    matched: list[Mapping[str, Any]] = []
    if raw_dtypes:
        for raw_dt in raw_dtypes:
            tol = select_tolerance(declaration, plan_cell or {}, raw_dt)
            if tol is not None:
                matched.append(tol)
    else:
        matched = _fallback_tolerance_without_arrays(declaration, plan_cell)

    specs: list[tuple[str, float, float]] = []
    for tol in matched:
        tol_dtype = _normalize_friendly_dtype(tol.get("dtype"))
        atol = tol.get("atol")
        rtol = tol.get("rtol")
        if tol_dtype is None or isinstance(atol, bool) or isinstance(rtol, bool):
            continue
        if isinstance(atol, (int, float)) and isinstance(rtol, (int, float)):
            specs.append((tol_dtype, float(atol), float(rtol)))
    return specs


def requires_gpu_deterministic_ops(
    declared_kind: str | None,
    tol_dtype: str | None,
    atol: float,
    rtol: float,
) -> bool:
    """True when GPU deterministic ops are required for the cell (#6926, Decision A2)."""
    if declared_kind == "bitwise":
        return True
    if declared_kind != "within_tolerance":
        return False
    norm = _normalize_friendly_dtype(tol_dtype)
    if norm in _INT_OR_BOOL_DTYPES:
        return atol == 0.0 and rtol == 0.0
    eps = _FLOAT_EPS.get(norm or "")
    if eps is None:
        return False
    limit = TIGHT_ULP_EPS_MULTIPLE * eps
    return (atol <= limit and rtol <= limit) or (
        atol == 0.0 and rtol <= ATOL_ZERO_RTOL_TIGHT_CEILING
    )


def requires_gpu_tf32_disabled(
    declared_kind: str | None,
    tol_dtype: str | None,
    atol: float,
    rtol: float,
) -> bool:
    """True when GPU TF32 must be disabled for the cell (#6926)."""
    if declared_kind == "bitwise":
        return True
    if declared_kind != "within_tolerance":
        return False
    norm = _normalize_friendly_dtype(tol_dtype)
    return norm in _TF32_SENSITIVE_DTYPES and max(atol, rtol) < TF32_RTOL_ATOL_FLOOR


def is_jax_gpu(runtime_block: Mapping[str, Any] | None) -> bool:
    """True when a JAX compared-call runtime block executed on GPU (respecting ``default_device``)."""
    if not isinstance(runtime_block, Mapping):
        return False
    jax_block = (
        runtime_block["jax"]
        if "jax" in runtime_block and "fields" not in runtime_block
        else runtime_block
    )
    if not isinstance(jax_block, Mapping) or jax_block.get("status") != "captured":
        return False
    fields = jax_block.get("fields")
    if not isinstance(fields, Mapping):
        return False
    default_dev = fields.get("default_device")
    if isinstance(default_dev, Mapping) and default_dev.get("status") == "captured":
        val = default_dev.get("value")
        if val is not None and str(val).strip():
            return str(val).strip().lower() in _GPU_DEVICE_PLATFORMS
    plat = fields.get("platform")
    if isinstance(plat, Mapping) and plat.get("status") == "captured":
        val = plat.get("value")
        if val is not None:
            return str(val).strip().lower() in _GPU_DEVICE_PLATFORMS
    return False


def is_torch_gpu(runtime_block: Mapping[str, Any] | None) -> bool:
    """True when a PyTorch compared-call runtime block indicates GPU execution."""
    if not isinstance(runtime_block, Mapping):
        return False
    torch_block = (
        runtime_block["torch"]
        if "torch" in runtime_block and "fields" not in runtime_block
        else runtime_block
    )
    if not isinstance(torch_block, Mapping) or torch_block.get("status") != "captured":
        return False
    fields = torch_block.get("fields")
    if not isinstance(fields, Mapping):
        return False
    cuda_init = fields.get("cuda_initialized")
    if isinstance(cuda_init, Mapping) and cuda_init.get("status") == "captured":
        return cuda_init.get("value") is True
    dev_kind = fields.get("device_kind")
    if isinstance(dev_kind, Mapping) and dev_kind.get("status") == "captured":
        val = dev_kind.get("value")
        if val is not None and str(val).strip():
            return "cpu" not in str(val).lower()
    return False


def xla_gpu_deterministic_ops_enabled(xla_flags: str | None) -> bool:
    """Parse ``XLA_FLAGS`` left-to-right (last-flag-wins) for ``--xla_gpu_deterministic_ops``."""
    if not xla_flags or not isinstance(xla_flags, str):
        return False
    try:
        tokens = shlex.split(xla_flags)
    except ValueError:
        tokens = xla_flags.split()
    enabled = False
    i = 0
    while i < len(tokens):
        low = tokens[i].strip().lower()
        if low == "--noxla_gpu_deterministic_ops":
            enabled = False
        elif low == "--xla_gpu_deterministic_ops":
            if i + 1 < len(tokens) and tokens[i + 1].strip().lower() in {"true", "false", "1", "0"}:
                enabled = tokens[i + 1].strip().lower() in {"true", "1"}
                i += 1
            else:
                enabled = True
        elif low.startswith("--xla_gpu_deterministic_ops="):
            val = low.split("=", 1)[1].strip()
            if val in {"true", "1"}:
                enabled = True
            elif val in {"false", "0"}:
                enabled = False
        i += 1
    return enabled


def _torch_gpu_fields_missing(torch_block: Mapping[str, Any]) -> bool:
    if torch_block.get("status") != "captured":
        return False
    fields = torch_block.get("fields")
    if not isinstance(fields, Mapping):
        return True
    cuda_init = fields.get("cuda_initialized")
    if isinstance(cuda_init, Mapping) and cuda_init.get("status") == "captured":
        return False
    dev_kind = fields.get("device_kind")
    if isinstance(dev_kind, Mapping) and dev_kind.get("status") == "captured":
        val = dev_kind.get("value")
        if val is not None and str(val).strip():
            return False
    return True


def _env_blob_has_gpu_hardware(env_blob: Mapping[str, Any] | None) -> bool:
    if not isinstance(env_blob, Mapping):
        return False
    acc = env_blob.get("accelerators")
    if isinstance(acc, Mapping):
        drv = acc.get("driver")
        if isinstance(drv, Mapping) and drv.get("status") == "captured":
            return True
    sched = env_blob.get("scheduler")
    if isinstance(sched, Mapping):
        fields = sched.get("fields")
        if isinstance(fields, Mapping):
            for var in ("SLURM_JOB_GPUS", "SLURM_GPUS_ON_NODE"):
                val = fields.get(var)
                if isinstance(val, str) and val.strip():
                    return True
    return False


def _load_blob_by_sha(
    sha: Any, store_root: Path | str, cache: dict[Any, Any]
) -> Mapping[str, Any] | None:
    if not isinstance(sha, str):
        return None
    norm = sha.strip().lower()
    if not _HEX64.fullmatch(norm):
        return None
    ck = ("blob_json", norm)
    if ck not in cache:
        try:
            parsed = json.loads(ParityStore(store_root).get_bytes(norm).decode("utf-8"))
            cache[ck] = parsed if isinstance(parsed, Mapping) else None
        except (OSError, ValueError, UnicodeDecodeError):
            cache[ck] = None
    return cache[ck]


def _load_run_env_blob(
    run: Any, store_root: Path | str, cache: dict[Any, Any]
) -> Mapping[str, Any] | None:
    if run is None:
        return None
    inline = (
        run.get("env_blob_inline")
        if isinstance(run, Mapping)
        else getattr(run, "env_blob_inline", None)
    )
    if isinstance(inline, str) and inline.strip():
        try:
            parsed = json.loads(inline)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            return None
    sha = (
        run.get("env_blob_sha256")
        if isinstance(run, Mapping)
        else getattr(run, "env_blob_sha256", None)
    )
    return _load_blob_by_sha(sha, store_root, cache)


def _check_torch_default_dtype_block(runtime: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(runtime, Mapping):
        return {FLAG_TORCH_DEFAULT_DTYPE_ABSENT}
    torch_block = runtime.get("torch")
    if not isinstance(torch_block, Mapping) or torch_block.get("status") != "captured":
        return {FLAG_TORCH_DEFAULT_DTYPE_ABSENT}
    fields = torch_block.get("fields")
    if not isinstance(fields, Mapping):
        return {FLAG_TORCH_DEFAULT_DTYPE_ABSENT}
    dt_field = fields.get("default_dtype")
    if not isinstance(dt_field, Mapping) or dt_field.get("status") != "captured":
        return {FLAG_TORCH_DEFAULT_DTYPE_ABSENT}
    if dt_field.get("value") != "torch.float64":
        return {FLAG_TORCH_DEFAULT_DTYPE_MISMATCH}
    return set()


def _check_runtime_gpu(
    runtime: Mapping[str, Any],
    declared_side_fws: Sequence[str],
    *,
    need_det_ops: bool,
    need_tf32_off: bool,
    env_blob: Mapping[str, Any] | None,
) -> set[str]:
    flags: set[str] = set()
    if not (need_det_ops or need_tf32_off):
        return flags

    if "jax" in declared_side_fws:
        jax_block = runtime.get("jax")
        if isinstance(jax_block, Mapping) and jax_block.get("status") == "captured":
            jax_fields = jax_block.get("fields")
            if isinstance(jax_fields, Mapping) and is_jax_gpu(jax_block):
                if need_det_ops:
                    xla_field = jax_fields.get("xla_flags")
                    xla_val = (
                        xla_field.get("value")
                        if isinstance(xla_field, Mapping) and xla_field.get("status") == "captured"
                        else None
                    )
                    cc_det = xla_gpu_deterministic_ops_enabled(
                        xla_val if isinstance(xla_val, str) else None
                    )
                    if not cc_det:
                        flags.add(FLAG_GPU_NONDETERMINISTIC_OPS)
                    elif isinstance(env_blob, Mapping):
                        env_grp = env_blob.get("env")
                        env_vals = env_grp.get("values") if isinstance(env_grp, Mapping) else None
                        if isinstance(env_vals, Mapping):
                            launch_xla = env_vals.get("XLA_FLAGS")
                            if not xla_gpu_deterministic_ops_enabled(
                                launch_xla if isinstance(launch_xla, str) else None
                            ):
                                flags.add(FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH)
                                flags.add(FLAG_GPU_NONDETERMINISTIC_OPS)
                if need_tf32_off:
                    dmp = jax_fields.get("default_matmul_precision")
                    dmp_val = (
                        dmp.get("value")
                        if isinstance(dmp, Mapping) and dmp.get("status") == "captured"
                        else None
                    )
                    if not (
                        isinstance(dmp_val, str)
                        and dmp_val.strip().lower() in {"highest", "float32"}
                    ):
                        flags.add(FLAG_GPU_TF32_ENABLED)

    if "torch" in declared_side_fws:
        torch_block = runtime.get("torch")
        if isinstance(torch_block, Mapping) and torch_block.get("status") == "captured":
            torch_fields = torch_block.get("fields")
            if isinstance(torch_fields, Mapping):
                if _torch_gpu_fields_missing(torch_block):
                    if _env_blob_has_gpu_hardware(env_blob):
                        flags.add(FLAG_GPU_RUNTIME_UNVERIFIED)
                elif is_torch_gpu(torch_block):
                    if need_det_ops:
                        det = torch_fields.get("deterministic_algorithms")
                        det_ok = (
                            isinstance(det, Mapping)
                            and det.get("status") == "captured"
                            and det.get("value") is True
                        )
                        warn = torch_fields.get("deterministic_algorithms_warn_only")
                        warn_ok = isinstance(warn, Mapping) and (
                            (warn.get("status") == "captured" and warn.get("value") is False)
                            or (
                                warn.get("status") == "not_applicable"
                                and warn.get("reason") == "attr_unavailable"
                            )
                        )
                        if not (det_ok and warn_ok):
                            flags.add(FLAG_GPU_NONDETERMINISTIC_OPS)
                    if need_tf32_off:
                        tf32_mm = torch_fields.get("tf32_matmul")
                        tf32_cn = torch_fields.get("tf32_cudnn")
                        mm_ok = (
                            isinstance(tf32_mm, Mapping)
                            and tf32_mm.get("status") == "captured"
                            and tf32_mm.get("value") is False
                        )
                        cn_ok = (
                            isinstance(tf32_cn, Mapping)
                            and tf32_cn.get("status") == "captured"
                            and tf32_cn.get("value") is False
                        )
                        if not (mm_ok and cn_ok):
                            flags.add(FLAG_GPU_TF32_ENABLED)

    return flags


def _unwrap_runtime_snapshot(entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if any(fw in entry for fw in RUNTIME_FRAMEWORKS):
        return entry
    rt = entry.get("runtime")
    return rt if isinstance(rt, Mapping) else None


def _arm_from_leaf_key(ref_key: str) -> str | None:
    leaf = ref_key.rsplit("/", 1)[-1].lower()
    for prefix, arm in (
        ("f64_", "float64"),
        ("float64_", "float64"),
        ("fp64_", "float64"),
        ("f32_", "float32"),
        ("float32_", "float32"),
        ("fp32_", "float32"),
        ("f16_", "float16"),
        ("float16_", "float16"),
        ("fp16_", "float16"),
    ):
        if leaf.startswith(prefix):
            return arm
    return None


def _check_sealed_dump_v1(
    *,
    dump_sha256: str | None,
    declaration: Mapping[str, Any] | None,
    plan_cell: Mapping[str, Any] | None,
    usable_manifests: Sequence[Mapping[str, Any]],
    store_root: Path | str,
    declared_ref_fws: Sequence[str],
    requires_f64: bool,
    need_det_ops: bool,
    need_tf32_off: bool,
    cache: dict[Any, Any],
) -> set[str]:
    flags: set[str] = set()
    if not ((requires_f64 and "torch" in declared_ref_fws) or need_det_ops or need_tf32_off):
        return flags

    candidate_sha = dump_sha256
    if not candidate_sha and isinstance(declaration, Mapping) and declaration.get("reference"):
        try:
            auth_ref = resolve_authoritative_reference(declaration)
        except ValueError:
            auth_ref = None
        if isinstance(auth_ref, Mapping):
            ident = auth_ref.get("identity")
            if isinstance(ident, Mapping):
                raw_sha = ident.get("dump_sha256")
                if isinstance(raw_sha, str) and raw_sha.strip():
                    candidate_sha = raw_sha.strip().lower()
    if not candidate_sha and usable_manifests:
        raw_sha = usable_manifests[0].get("reference_dump_sha256")
        if isinstance(raw_sha, str) and raw_sha.strip():
            candidate_sha = raw_sha.strip().lower()
    if not isinstance(candidate_sha, str):
        return flags
    norm_sha = candidate_sha.strip().lower()
    if not _HEX64.fullmatch(norm_sha):
        return flags

    ck = ("dump_bytes", norm_sha)
    if ck not in cache:
        try:
            cache[ck] = ParityStore(store_root).get_bytes(norm_sha)
        except OSError:
            cache[ck] = None
    blob = cache[ck]
    if not isinstance(blob, (bytes, bytearray)):
        return flags
    if blob.startswith(b"PK\x03\x04"):
        return flags
    if not blob.startswith(b"{"):
        return flags
    try:
        dump_manifest = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return flags
    if not isinstance(dump_manifest, Mapping):
        return flags

    producer = dump_manifest.get("producer")
    raw_arms = dump_manifest.get("arm_runtimes")
    if not isinstance(raw_arms, Mapping) and isinstance(producer, Mapping):
        raw_arms = producer.get("arm_runtimes")
    arm_runtimes: dict[str, Mapping[str, Any]] = {}
    if isinstance(raw_arms, Mapping):
        for raw_arm, entry in raw_arms.items():
            if not isinstance(entry, Mapping):
                continue
            unwrapped = _unwrap_runtime_snapshot(entry)
            if unwrapped is None:
                continue
            norm_arm = _ARM_ALIASES.get(str(raw_arm).strip().lower(), str(raw_arm).strip().lower())
            arm_runtimes[norm_arm] = unwrapped

    raw_prod_rt = (
        producer.get("runtime") if isinstance(producer, Mapping) else dump_manifest.get("runtime")
    )
    prod_rt = raw_prod_rt if isinstance(raw_prod_rt, Mapping) else None

    ref_members: Mapping[str, Any] | None = None
    if isinstance(plan_cell, Mapping) and isinstance(plan_cell.get("reference_members"), Mapping):
        ref_members = plan_cell["reference_members"]
    elif usable_manifests and isinstance(usable_manifests[0].get("reference_dump_keys"), Mapping):
        ref_members = usable_manifests[0]["reference_dump_keys"]

    if requires_f64 and "torch" in declared_ref_fws:
        target_arms: set[str] = set()
        if ref_members:
            for ref_key in ref_members.values():
                arm = _arm_from_leaf_key(str(ref_key))
                if arm is not None:
                    target_arms.add(arm)
        if "float64" in target_arms:
            if "float64" in arm_runtimes:
                flags.update(_check_torch_default_dtype_block(arm_runtimes["float64"]))
            elif not arm_runtimes and prod_rt is not None:
                flags.update(_check_torch_default_dtype_block(prod_rt))
            else:
                flags.add(FLAG_TORCH_DEFAULT_DTYPE_ABSENT)
        elif "float64" in arm_runtimes:
            flags.update(_check_torch_default_dtype_block(arm_runtimes["float64"]))
        elif len(arm_runtimes) == 1:
            only_rt = next(iter(arm_runtimes.values()))
            flags.update(_check_torch_default_dtype_block(only_rt))
        elif not arm_runtimes and prod_rt is not None:
            flags.update(_check_torch_default_dtype_block(prod_rt))
        else:
            flags.add(FLAG_TORCH_DEFAULT_DTYPE_ABSENT)

    if need_det_ops or need_tf32_off:
        prod_env_sha = (
            producer.get("env_blob_sha256") if isinstance(producer, Mapping) else None
        ) or dump_manifest.get("env_blob_sha256")
        prod_env_blob = _load_blob_by_sha(prod_env_sha, store_root, cache)
        gpu_rts: list[Mapping[str, Any]] = []
        if ref_members and arm_runtimes:
            matched_arms = {
                arm
                for ref_key in ref_members.values()
                if (arm := _arm_from_leaf_key(str(ref_key))) is not None and arm in arm_runtimes
            }
            if matched_arms:
                gpu_rts = [arm_runtimes[a] for a in sorted(matched_arms)]
        if not gpu_rts and arm_runtimes:
            knob_dt = (
                _normalize_friendly_dtype(plan_cell.get("knob_setting", {}).get("dtype"))
                if isinstance(plan_cell, Mapping)
                and isinstance(plan_cell.get("knob_setting"), Mapping)
                else None
            )
            if knob_dt and knob_dt in arm_runtimes:
                gpu_rts = [arm_runtimes[knob_dt]]
            else:
                gpu_rts = list(arm_runtimes.values())
        elif not gpu_rts and prod_rt is not None:
            gpu_rts = [prod_rt]
        if (
            not gpu_rts
            and ("torch" in declared_ref_fws or "jax" in declared_ref_fws)
            and _env_blob_has_gpu_hardware(prod_env_blob)
        ):
            flags.add(FLAG_GPU_RUNTIME_UNVERIFIED)
        for rt in gpu_rts:
            flags.update(
                _check_runtime_gpu(
                    rt,
                    declared_ref_fws,
                    need_det_ops=need_det_ops,
                    need_tf32_off=need_tf32_off,
                    env_blob=prod_env_blob,
                )
            )

    return flags


def _infer_declared_kind(
    declaration: Mapping[str, Any] | None,
    plan_cell: Mapping[str, Any] | None,
) -> str | None:
    if not isinstance(declaration, Mapping) or not isinstance(plan_cell, Mapping):
        return None
    incompat = plan_cell.get("incompatibility")
    if isinstance(incompat, Mapping) and isinstance(incompat.get("fallback_use"), Mapping):
        pk = incompat["fallback_use"].get("parity_kind")
        return str(pk) if isinstance(pk, str) else None
    uid = plan_cell.get("use_id")
    uses = declaration.get("use")
    if isinstance(uid, str) and isinstance(uses, list):
        for u in uses:
            if isinstance(u, Mapping) and u.get("id") == uid:
                pk = u.get("parity_kind")
                return str(pk) if isinstance(pk, str) else None
    return None


def declared_frameworks(declaration: Mapping[str, Any]) -> dict[str, list[str]]:
    """The frameworks the declaration names per side (``[environment].frameworks``), every name as written.

    A name outside ``compared_call.DECLARABLE_FRAMEWORKS`` is kept so :func:`_g07` can fail on it. This is a
    seam: tests that are not about G07 replace it (see ``tests/_parity_env_seed.py``).
    """
    env = declaration.get("environment")
    fws = env.get("frameworks") if isinstance(env, Mapping) else None
    out: dict[str, list[str]] = {"ours": [], "reference": []}
    if isinstance(fws, Mapping):
        for side in out:
            raw = fws.get(side)
            if isinstance(raw, list):
                out[side] = [str(f) for f in raw]
    return out


def reference_env_complete(
    manifest: Mapping[str, Any], store_root: Path | str, ours_env_sha: str | None = None
) -> list[str]:
    """The reference-env flags for one manifest; empty when the reference side's env is complete.

    ``ref_env_blob_sha256`` must name a stored blob that reads ``env_completeness == complete``
    (``reference_env_incomplete`` otherwise). *ours_env_sha* is our own blob digest when the reference ran in
    a separate process: then the reference blob must differ from it, and equal digests give
    ``reference_env_is_ours``. It is None for a same-process run (see :func:`_process_mode`), where one
    environment legitimately serves both sides and the digests may be equal. The env blob schema
    (``env_capture._build``) has no field naming the side, so the process decision comes from the compared-call
    pids, not from the blob.

    A seam, like :func:`declared_frameworks`. Never raises.
    """
    sha = manifest.get("ref_env_blob_sha256")
    if not isinstance(sha, str):
        return [FLAG_REF_ENV_INCOMPLETE]
    if ours_env_sha is not None and sha == ours_env_sha:
        return [FLAG_REF_ENV_INCOMPLETE, FLAG_REF_ENV_IS_OURS]
    try:
        blob = json.loads(ParityStore(store_root).get_bytes(sha).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return [FLAG_REF_ENV_INCOMPLETE]
    if isinstance(blob, Mapping) and pool_complete(blob.get("env_completeness")):
        return []
    return [FLAG_REF_ENV_INCOMPLETE]


def _process_mode(manifests: Sequence[Mapping[str, Any]]) -> str:
    """``same_process`` when every reference-side compared-call record's pid also appears among the run's
    ours-side pids; otherwise ``separate_process``. A missing or non-integer pid on either side, or no
    reference record at all, reads as a separate process (strict).
    """
    ours = _records(manifests, "ours")
    reference = _records(manifests, "reference")

    def _pid(rec: Mapping[str, Any]) -> int | None:
        pid = rec.get("pid")
        return pid if isinstance(pid, int) and not isinstance(pid, bool) else None

    ours_pids = {_pid(r) for r in ours}
    ref_pids = {_pid(r) for r in reference}
    if not reference or None in ours_pids or None in ref_pids:
        return "separate_process"
    return "same_process" if ref_pids <= ours_pids else "separate_process"


def _records(manifests: Iterable[Mapping[str, Any]], side: str) -> list[Mapping[str, Any]]:
    out: list[Mapping[str, Any]] = []
    for m in manifests:
        records = m.get("compared_calls")
        if isinstance(records, list):
            out.extend(r for r in records if isinstance(r, Mapping) and r.get("side") == side)
    return out


def _index_digest(
    store_root: Path | str, dirname: str, run_id: str, key: str, cache: dict[Any, Any]
) -> str | None:
    """The digest an index file ``<store>/<dirname>/<run_id>.json`` names under *key*, or None."""
    ck = ("index", dirname, run_id)
    if ck not in cache:
        try:
            body = json.loads(
                (Path(store_root) / dirname / f"{run_id}.json").read_text(encoding="utf-8")
            )
            cache[ck] = body if isinstance(body, Mapping) else {}
        except (OSError, ValueError):
            cache[ck] = {}
    value = cache[ck].get(key)
    return value if isinstance(value, str) else None


def discover_code_key_providers() -> dict[str, Any]:
    """Discover installed ``bathos.code_key`` entry points keyed by entry-point name. Never raises."""
    try:
        eps = importlib.metadata.entry_points(group=CODE_KEY_ENTRY_POINT_GROUP)
        return {
            str(ep.name): ep
            for ep in sorted(
                eps,
                key=lambda item: (str(getattr(item, "name", "")), str(getattr(item, "value", ""))),
            )
            if getattr(ep, "name", None)
        }
    except Exception:  # noqa: BLE001
        return {}


def _is_graph_key_row(row: Mapping[str, Any]) -> bool:
    provider = row.get("provider")
    return (
        row.get("coverage") == "graph_key"
        and isinstance(provider, str)
        and bool(provider.strip())
        and provider != "file_hash"
    )


def _is_executable_key_row(row: Mapping[str, Any]) -> bool:
    provider = row.get("provider")
    return (
        row.get("coverage") in ("binary_hash", "executable_sha256")
        and row.get("scope") == "executable"
        and isinstance(provider, str)
        and bool(provider.strip())
        and provider != "file_hash"
    )


def _graph_key_signature(row: Mapping[str, Any]) -> str:
    return json.dumps(
        {
            "code_digest": _row_code_digest(row),
            "constants_digest": row.get("constants_digest"),
            "scope": row.get("scope"),
            "render_path": row.get("render_path"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _accepts_deferred_store_kwargs(provider_fn: Any) -> bool:
    """True when *provider_fn* accepts ``(store_root=..., run_id=..., pointer=...)``."""
    try:
        sig = inspect.signature(provider_fn)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return all(
        name in params
        and params[name].kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        for name in ("store_root", "run_id", "pointer")
    )


def our_code_keys(
    manifests: Sequence[Mapping[str, Any]],
    store_root: Path | str,
    run_id: str,
    cache: dict[Any, Any] | None = None,
) -> list[dict[str, Any]]:
    """The code key rows of one run's ``ours`` compared-call records, one per distinct entry/key.

    Prefers canonical ``bathos.code_key`` provider keys (inline ``status == "ok"`` graph keys or
    registered ``bathos.code_key`` entry points) when available, and pairs them with WP56
    ``file_hash`` loaded-files lookup (Spec §3.15.3) rather than dropping host-closure keys or
    2nd+ graph keys per package. Stored rows are read once per ``(run, package)`` per *cache*.
    Never raises for a missing or malformed record.
    """
    cache = cache if cache is not None else {}
    rows: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}
    absent = False
    providers: dict[str, Any] | None = None

    def _resolve_file_hash(package: str) -> None:
        fh_key = (package, "file_hash", "file_hash", "", "", "")
        if fh_key in rows:
            return
        ck = ("key", run_id, package)
        if ck not in cache:
            try:
                cache[ck] = code_key_for(store_root, run_id, package)
            except (ExitShimError, ValueError, OSError) as exc:
                cache[ck] = {"status": "absent", "reason": f"unreadable:{type(exc).__name__}"}
        rows[fh_key] = {"package": package, **cache[ck]}

    def _maybe_pair_file_hash(ptr: Mapping[str, Any]) -> None:
        fh_ptr = ptr.get("file_hash")
        if not isinstance(fh_ptr, Mapping):
            fb = ptr.get("fallback")
            fh_ptr = fb if isinstance(fb, Mapping) and fb.get("provider") == "file_hash" else None
        if isinstance(fh_ptr, Mapping):
            if (
                fh_ptr.get("status") == "deferred"
                and fh_ptr.get("provider") == "file_hash"
                and isinstance(fh_ptr.get("package"), str)
                and fh_ptr["package"].strip()
            ):
                _resolve_file_hash(str(fh_ptr["package"]))
            return
        raw_pkg = ptr.get("package")
        if isinstance(raw_pkg, str) and raw_pkg.strip():
            loaded_path = Path(store_root) / "loaded" / f"{run_id}.json"
            if ("key", run_id, raw_pkg) in cache or loaded_path.is_file():
                _resolve_file_hash(raw_pkg)

    for rec in _records(manifests, "ours"):
        pointer = rec.get("code_key")
        if not isinstance(pointer, Mapping):
            absent = True
            continue
        entry_q = (
            str((rec.get("entry") or {}).get("qualname", "graph"))
            if isinstance(rec.get("entry"), Mapping)
            else "graph"
        )
        if _is_graph_key_row(pointer) or _is_executable_key_row(pointer):
            prov_name = str(pointer.get("provider") or "")
            pkg_name = str(pointer.get("package") or "")
            is_exe_row = _is_executable_key_row(pointer) and not _is_graph_key_row(pointer)
            kind_tag = "executable" if is_exe_row else "graph"
            entry_file_sha = (
                (rec.get("entry") or {}).get("file_sha256")
                if is_exe_row and isinstance(rec.get("entry"), Mapping)
                else None
            )
            row_key = (
                pkg_name,
                kind_tag,
                prov_name,
                entry_q,
                str(_row_code_digest(pointer) or ""),
                str(entry_file_sha or "")
                if is_exe_row
                else str(pointer.get("constants_digest") or ""),
            )
            if row_key not in rows:
                row_obj = {"package": pkg_name or f"{prov_name}:{entry_q}", **dict(pointer)}
                if is_exe_row:
                    row_obj["entry_file_sha256"] = entry_file_sha
                rows[row_key] = row_obj
            _maybe_pair_file_hash(pointer)
            continue
        if pointer.get("status") == "deferred" and isinstance(pointer.get("provider"), str):
            provider_name = str(pointer["provider"])
            if provider_name != "file_hash":
                if providers is None:
                    providers = discover_code_key_providers()
                ep = providers.get(provider_name)
                if ep is not None:
                    pkg_name = str(pointer.get("package") or "")
                    ck_tag = f"{pkg_name}:{entry_q}"
                    ck = ("provider_key", run_id, provider_name, ck_tag)
                    if ck not in cache:
                        try:
                            provider_fn = ep.load()
                            if not _accepts_deferred_store_kwargs(provider_fn):
                                cache[ck] = {"__unsupported_deferred__": True}
                            else:
                                resolved = provider_fn(
                                    store_root=store_root,
                                    run_id=run_id,
                                    pointer=dict(pointer),
                                )
                                cache[ck] = (
                                    dict(resolved)
                                    if isinstance(resolved, Mapping)
                                    else {"status": "absent", "reason": "invalid_provider_response"}
                                )
                        except Exception as exc:  # noqa: BLE001
                            cache[ck] = {
                                "status": "absent",
                                "reason": f"provider_error:{type(exc).__name__}",
                            }
                    cached_res = cache[ck]
                    if cached_res.get("__unsupported_deferred__") is True:
                        fallback = pointer.get("fallback")
                        if isinstance(fallback, Mapping):
                            pointer = fallback
                        else:
                            row_key = (pkg_name, "deferred", provider_name, entry_q, "", "")
                            if row_key not in rows:
                                rows[row_key] = {
                                    "package": pkg_name or f"{provider_name}:deferred",
                                    "status": "absent",
                                    "reason": "provider_deferred_not_supported",
                                }
                            continue
                    else:
                        is_exe_cached = _is_executable_key_row(
                            cached_res
                        ) and not _is_graph_key_row(cached_res)
                        row_kind = (
                            "graph"
                            if _is_graph_key_row(cached_res)
                            else ("executable" if is_exe_cached else "deferred")
                        )
                        entry_file_sha_cached = (
                            (rec.get("entry") or {}).get("file_sha256")
                            if is_exe_cached and isinstance(rec.get("entry"), Mapping)
                            else None
                        )
                        row_key = (
                            pkg_name,
                            row_kind,
                            provider_name,
                            entry_q,
                            str(_row_code_digest(cached_res) or ""),
                            str(entry_file_sha_cached or "")
                            if is_exe_cached
                            else str(cached_res.get("constants_digest") or ""),
                        )
                        if row_key not in rows:
                            row_obj = {
                                "package": pkg_name or f"{provider_name}:deferred",
                                **dict(cached_res),
                            }
                            if is_exe_cached:
                                row_obj["entry_file_sha256"] = entry_file_sha_cached
                            rows[row_key] = row_obj
                        _maybe_pair_file_hash(pointer)
                        continue
                else:
                    fallback = pointer.get("fallback")
                    if isinstance(fallback, Mapping):
                        pointer = fallback
                    else:
                        absent = True
                        continue
            if pointer.get("provider") == "file_hash" and isinstance(pointer.get("package"), str):
                _resolve_file_hash(str(pointer["package"]))
                continue
        absent = True
    out = [dict(row) for _k, row in sorted(rows.items())]
    if absent or not out:
        out.append({"status": "absent", "reason": "no_code_key_pointer"})
    return out


def _row_code_digest(row: Mapping[str, Any]) -> Any:
    """Read ``code_digest`` (loaded_files/4), ``graph_key``, ``executable_sha256``, ``key``, or ``implementation_sha256``."""
    return (
        row.get("code_digest")
        or row.get("graph_key")
        or row.get("executable_sha256")
        or row.get("key")
        or row.get("implementation_sha256")
    )


def _row_flag(row: Mapping[str, Any]) -> str | None:
    """The G06 flag a key row earns, or None when the row satisfies G06."""
    digest = _row_code_digest(row)
    is_graph = _is_graph_key_row(row)
    is_exe = _is_executable_key_row(row)
    valid_statuses = ("ok", "complete") if is_graph else ("ok",)
    if row.get("status") not in valid_statuses or not (
        isinstance(digest, str) and _HEX64.fullmatch(digest)
    ):
        return FLAG_CODE_KEY_ABSENT
    if is_exe:
        entry_sha = row.get("entry_file_sha256")
        if not isinstance(entry_sha, str):
            return FLAG_CODE_KEY_ABSENT
        norm_entry = entry_sha.strip().lower()
        if not _HEX64.fullmatch(norm_entry) or str(digest).lower() != norm_entry:
            return FLAG_CODE_KEY_ABSENT
        return None
    if is_graph:
        const_dig = row.get("constants_digest")
        if const_dig is not None and not (
            isinstance(const_dig, str) and _HEX64.fullmatch(const_dig)
        ):
            return FLAG_CODE_KEY_ABSENT
        scope = row.get("scope")
        if scope == "main_script_only":
            return FLAG_CODE_KEY_SCRIPT_SCOPE
        if isinstance(scope, str):
            return None if scope.strip() else FLAG_CODE_KEY_ABSENT
        if isinstance(scope, Mapping):
            return None if len(scope) > 0 else FLAG_CODE_KEY_ABSENT
        return FLAG_CODE_KEY_ABSENT
    if row.get("coverage") != ACCEPTED_KEY_COVERAGE:
        return FLAG_CODE_KEY_ABSENT
    if row.get("scope") == "main_script_only" or row.get("package") == "__main__":
        return FLAG_CODE_KEY_SCRIPT_SCOPE
    if row.get("scope") != "package":
        return FLAG_CODE_KEY_ABSENT  # a missing or unknown scope cannot pass silently
    return None


def _unwrap_env_field(val: Any) -> Any:
    """Unwrap an ``env_blob/1`` ``{"status": ..., "value": ...}`` wrapper or return flat value."""
    if isinstance(val, Mapping) and "status" in val and "value" in val:
        return val.get("value") if val.get("status") == "captured" else None
    return val


def _lookup_blob_group(
    blob: Mapping[str, Any],
    groups: Mapping[str, Any],
    name: str,
) -> Any:
    if name in groups:
        return groups.get(name)
    if groups is not blob and name in blob:
        return blob.get(name)
    return None


def _lookup_dotted_in_mapping(root: Mapping[str, Any], parts: Sequence[str]) -> tuple[bool, Any]:
    cur: Any = root
    for idx, part in enumerate(parts):
        if not isinstance(cur, Mapping):
            return False, None
        if part in cur:
            cur = cur[part]
        elif (
            idx == 1
            and parts[0] == "plugins"
            and isinstance(cur.get("plugins"), Mapping)
            and part in cur["plugins"]
        ):
            cur = cur["plugins"][part]
        elif (
            idx == 1
            and parts[0] == "env"
            and isinstance(cur.get("values"), Mapping)
            and part in cur["values"]
        ):
            cur = cur["values"][part]
        elif isinstance(cur.get("fields"), Mapping) and part in cur["fields"]:
            cur = cur["fields"][part]
        else:
            return False, None
    return True, cur


def _lookup_pool_critical_value(
    blob: Mapping[str, Any],
    groups: Mapping[str, Any],
    key: str,
) -> tuple[bool, Any]:
    if "." in key:
        parts = key.split(".")
        found, val = _lookup_dotted_in_mapping(groups, parts)
        if found:
            return True, val
        if groups is not blob:
            found, val = _lookup_dotted_in_mapping(blob, parts)
            if found:
                return True, val

    if key in groups:
        return True, groups[key]
    if groups is not blob and key in blob:
        return True, blob[key]

    rust_grp = _lookup_blob_group(blob, groups, "rust_kernel")
    if isinstance(rust_grp, Mapping):
        if key in rust_grp:
            return True, rust_grp[key]
        rust_fields = rust_grp.get("fields")
        if isinstance(rust_fields, Mapping) and key in rust_fields:
            return True, rust_fields[key]

    plugins_grp = _lookup_blob_group(blob, groups, "plugins")
    if isinstance(plugins_grp, Mapping):
        inner = (
            plugins_grp.get("plugins")
            if isinstance(plugins_grp.get("plugins"), Mapping)
            else plugins_grp
        )
        if isinstance(inner, Mapping):
            for pname in sorted(inner):
                pentry = inner[pname]
                if not isinstance(pentry, Mapping):
                    continue
                pfields = pentry.get("fields")
                if isinstance(pfields, Mapping) and key in pfields:
                    return True, pfields[key]
                if key in pentry:
                    return True, pentry[key]

    env_grp = _lookup_blob_group(blob, groups, "env")
    if isinstance(env_grp, Mapping):
        env_vals = env_grp.get("values")
        if isinstance(env_vals, Mapping) and key in env_vals:
            return True, env_vals[key]
        if key in env_grp:
            return True, env_grp[key]

    for grp_name in ("foreign_runtime", "host"):
        grp = _lookup_blob_group(blob, groups, grp_name)
        if isinstance(grp, Mapping) and key in grp:
            return True, grp[key]

    return False, None


_BUILTIN_POOL_CRITICAL_KEYS: frozenset[str] = frozenset(
    {
        "platform",
        "python_version",
        "python.version",
        "git_sha",
        "git.commit",
        "x64_enabled",
        "xla_flags",
        "device_kind",
        "jax_version",
        "jaxlib_version",
        "torch_version",
        "cuda_version",
        "cudnn_version",
        "driver_version",
        "accelerators.jax",
        "accelerators.jaxlib",
        "accelerators.torch",
        "accelerators.cuda",
        "accelerators.cudnn",
        "accelerators.driver",
        "torch_deterministic_algorithms",
        "torch_tf32",
        "torch_default_dtype",
        "default_matmul_precision",
        "default_device",
        "cuda_initialized",
        "deterministic_algorithms",
        "deterministic_algorithms_warn_only",
        "tf32_matmul",
        "tf32_cudnn",
        "default_dtype",
    }
)


def _custom_pool_critical_missing(
    env_blob: Mapping[str, Any] | None,
    records: Sequence[Mapping[str, Any]],
    custom_keys: Sequence[str],
) -> bool:
    """True when any declared custom static/plugin pool_critical key is absent or its plugin failed."""
    groups: Mapping[str, Any] = {}
    if isinstance(env_blob, Mapping):
        raw_groups = env_blob.get("groups")
        groups = raw_groups if isinstance(raw_groups, Mapping) else env_blob
        plugins_grp = _lookup_blob_group(env_blob, groups, "plugins")
        if isinstance(plugins_grp, Mapping):
            p_status = plugins_grp.get("status")
            if isinstance(p_status, str) and p_status.startswith("failed:"):
                return True
    for key in custom_keys:
        if isinstance(env_blob, Mapping):
            found, val = _lookup_pool_critical_value(env_blob, groups, key)
            if found:
                if isinstance(val, Mapping):
                    st = val.get("status")
                    if isinstance(st, str) and st.startswith("failed:"):
                        return True
                elif isinstance(val, str) and val.startswith("failed:"):
                    return True
                continue
        rt_found = False
        for rec in records:
            rt = rec.get("runtime")
            if not isinstance(rt, Mapping):
                continue
            for block in rt.values():
                if not isinstance(block, Mapping):
                    continue
                fields = block.get("fields")
                if isinstance(fields, Mapping) and key in fields:
                    fentry = fields[key]
                    if isinstance(fentry, Mapping) and fentry.get("status") == "captured":
                        rt_found = True
                        break
            if rt_found:
                break
        if not rt_found:
            return True
    return False


def _static_pool_critical_signature(
    blob: Mapping[str, Any] | None,
    *,
    pool_critical: Sequence[str] = (),
) -> str | None:
    """Canonical JSON of static pool-critical groups from an ``env_blob/1`` mapping, or None."""
    if not isinstance(blob, Mapping):
        return None
    raw_groups = blob.get("groups")
    groups: Mapping[str, Any] = raw_groups if isinstance(raw_groups, Mapping) else blob
    py_grp = _lookup_blob_group(blob, groups, "python")
    acc_grp = _lookup_blob_group(blob, groups, "accelerators")
    env_grp = _lookup_blob_group(blob, groups, "env")
    tp_grp = (
        env_grp
        if isinstance(env_grp, Mapping)
        else _lookup_blob_group(blob, groups, "threads_precision")
    )
    plugins_grp = _lookup_blob_group(blob, groups, "plugins")
    rust_grp = _lookup_blob_group(blob, groups, "rust_kernel")
    extracted: dict[str, Any] = {}
    if isinstance(py_grp, Mapping):
        extracted["python_version"] = py_grp.get("version")
    if isinstance(acc_grp, Mapping):
        extracted["accelerators"] = {
            k: acc_grp.get(k)
            for k in ("jax", "jaxlib", "torch", "cuda", "cudnn", "driver")
            if k in acc_grp
        }
    if isinstance(tp_grp, Mapping):
        if "values" in tp_grp or "redacted" in tp_grp:
            extracted["threads_precision"] = {
                "status": tp_grp.get("status"),
                "values": tp_grp.get("values"),
                "redacted": tp_grp.get("redacted"),
            }
        else:
            extracted["threads_precision"] = tp_grp
    if isinstance(plugins_grp, Mapping):
        inner_plugins = plugins_grp.get("plugins")
        if isinstance(inner_plugins, Mapping):
            if inner_plugins or "status" in plugins_grp or "probe_error" in plugins_grp:
                plugin_sig: dict[str, Any] = {"plugins": inner_plugins}
                if "status" in plugins_grp:
                    plugin_sig["status"] = plugins_grp.get("status")
                if "probe_error" in plugins_grp:
                    plugin_sig["probe_error"] = plugins_grp.get("probe_error")
                extracted["plugins"] = plugin_sig
        elif plugins_grp:
            extracted["plugins"] = plugins_grp
    if isinstance(rust_grp, Mapping):
        extracted["rust_kernel"] = rust_grp
    if pool_critical:
        pc_values: dict[str, Any] = {}
        for raw_key in pool_critical:
            k = str(raw_key).strip()
            if not k:
                continue
            found, val = _lookup_pool_critical_value(blob, groups, k)
            if found:
                pc_values[k] = val
        if pc_values:
            extracted["pool_critical"] = pc_values
    if not extracted:
        return None
    return json.dumps(extracted, sort_keys=True, separators=(",", ":"), default=str)


def _commits_match(declared: str, observed: str) -> bool:
    d = declared.strip().lower()
    o = observed.strip().lower()
    if not d or not o:
        return False
    if len(d) == 40 and len(o) == 40:
        return d == o
    if len(d) >= 7 and len(o) == 40:
        return o.startswith(d)
    if len(o) >= 7 and len(d) == 40:
        return d.startswith(o)
    return d == o


def resolve_chained_base_result(
    ref_entry: Mapping[str, Any],
    store_root: Path | str,
    cache: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    """Resolve and verify a ``chained_record`` reference's base result in *store_root* (G06, §3.3)."""
    cache = cache if cache is not None else {}
    ident = ref_entry.get("identity") if isinstance(ref_entry, Mapping) else None
    if not isinstance(ident, Mapping):
        return {"status": "unresolved", "result": None, "result_sha256": None}
    base_record = str(ident.get("base_record", "")).strip()
    expected_sha = str(ident.get("base_result_sha256", "")).strip().lower()
    if not base_record or not _HEX64.fullmatch(expected_sha):
        return {"status": "unresolved", "result": None, "result_sha256": None}
    try:
        base_id, decl_prefix = parse_base_record_ref(base_record)
    except ValueError:
        return {"status": "unresolved", "result": None, "result_sha256": None}

    ck = ("chained_base", base_id, decl_prefix, expected_sha)
    if ck in cache:
        return cache[ck]

    store = ParityStore(store_root)
    raw_bytes: bytes | None = None
    try:
        raw_bytes = store.get_bytes(expected_sha)
    except (FileNotFoundError, OSError, ValueError):
        candidate = Path(store_root) / "results" / f"{base_id}.json"
        if candidate.is_file():
            try:
                raw_bytes = candidate.read_bytes()
            except OSError:
                raw_bytes = None

    if raw_bytes is None:
        out = {
            "status": "unresolved",
            "result": None,
            "result_sha256": None,
            "base_id": base_id,
            "decl_prefix": decl_prefix,
        }
        cache[ck] = out
        return out

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        out = {
            "status": "mismatch",
            "result": None,
            "result_sha256": actual_sha,
            "base_id": base_id,
            "decl_prefix": decl_prefix,
        }
        cache[ck] = out
        return out

    if not isinstance(parsed, Mapping) or not parsed.get("clauses"):
        out = {
            "status": "unresolved",
            "result": parsed if isinstance(parsed, Mapping) else None,
            "result_sha256": actual_sha,
            "base_id": base_id,
            "decl_prefix": decl_prefix,
        }
        cache[ck] = out
        return out

    rec_id_ok = str(parsed.get("record_id", "")) == base_id
    rec_sha_ok = str(parsed.get("record_sha256", "")).lower().startswith(decl_prefix)
    hash_ok = actual_sha == expected_sha
    status = "ok" if (rec_id_ok and rec_sha_ok and hash_ok) else "mismatch"
    out = {
        "status": status,
        "result": dict(parsed),
        "result_sha256": actual_sha,
        "base_id": base_id,
        "decl_prefix": decl_prefix,
    }
    cache[ck] = out
    return out


def _normalize_repo_url(url: str) -> str:
    """Normalize git repository URLs for same-repository comparison."""
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.rstrip("/").lower()


def _resolve_git_toplevel(start_dir: Path, cache: dict[Any, Any]) -> Path | None:
    """Return the git repository root containing *start_dir*, or ``None`` if unavailable."""
    resolved_dir = str(start_dir.resolve())
    ck = ("git_toplevel", resolved_dir)
    if ck in cache:
        return cache[ck]
    try:
        proc = subprocess.run(
            ["git", "-C", resolved_dir, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        cache[ck] = None
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        cache[ck] = None
        return None
    top = Path(proc.stdout.strip()).resolve()
    cache[ck] = top
    return top


def _verify_in_house_same_repo_reference(
    *,
    declaration: Mapping[str, Any] | None,
    ref_entry: Mapping[str, Any],
    exp_commit: str,
    obs_commit: str,
    obs_dirty: bool | None,
    decl_path: Path | None,
    cache: dict[Any, Any],
) -> dict[str, Any] | None:
    """Verify fail-closed whether a same-repo in-house reference entrypoint is unchanged at *obs_commit*.

    When a declaration cites an in-house ``reference_implementation`` living in the same
    repository as the implementation under test, subsequent commits cleanly advance ``HEAD``.
    This helper accepts *obs_commit* in place of exact commit equality only when the checkout is
    clean, ``implementation.repo`` matches ``reference.identity.repo``, *exp_commit* is an
    ancestor of *obs_commit*, and ``git diff --quiet <exp_commit> <obs_commit> -- <paths>``
    confirms the entrypoint module is byte-identical.
    """
    if (
        str(ref_entry.get("kind", "")) != "reference_implementation"
        or ref_entry.get("in_house") is not True
    ):
        return None
    if obs_dirty is not False:
        return None
    if not isinstance(declaration, Mapping) or decl_path is None:
        return None

    impl = declaration.get("implementation")
    ident = ref_entry.get("identity")
    if not isinstance(impl, Mapping) or not isinstance(ident, Mapping):
        return None
    impl_repo = _normalize_repo_url(str(impl.get("repo", "")))
    ref_repo = _normalize_repo_url(str(ident.get("repo", "")))
    if not impl_repo or impl_repo != ref_repo:
        return None

    entrypoint = str(ident.get("entrypoint", "")).strip()
    mod = entrypoint.split(":", 1)[0].strip()
    if not mod or not all(part.isidentifier() for part in mod.split(".")):
        return None

    repo_root = _resolve_git_toplevel(decl_path.resolve().parent, cache)
    if repo_root is None:
        return None

    ck = ("in_house_same_repo_ref", str(repo_root), exp_commit, obs_commit, entrypoint)
    if ck in cache:
        return cache[ck]

    def _run_git(args: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    for sha in (exp_commit, obs_commit):
        rev_proc = _run_git(["rev-parse", "--verify", f"{sha}^{{commit}}"])
        if rev_proc is None or rev_proc.returncode != 0:
            cache[ck] = None
            return None

    anc_proc = _run_git(["merge-base", "--is-ancestor", exp_commit, obs_commit])
    if anc_proc is None or anc_proc.returncode != 0:
        cache[ck] = None
        return None

    rel_stem = "/".join(mod.split("."))
    candidates = [
        f"src/{rel_stem}.py",
        f"src/{rel_stem}/__init__.py",
        f"{rel_stem}.py",
        f"{rel_stem}/__init__.py",
    ]
    exp_tree = _run_git(["ls-tree", "--name-only", exp_commit, "--", *candidates])
    if exp_tree is None or exp_tree.returncode != 0:
        cache[ck] = None
        return None
    matched = sorted(ln.strip() for ln in exp_tree.stdout.splitlines() if ln.strip())
    if not matched:
        cache[ck] = None
        return None

    obs_tree = _run_git(["ls-tree", "--name-only", obs_commit, "--", *matched])
    if obs_tree is None or obs_tree.returncode != 0:
        cache[ck] = None
        return None
    obs_matched = sorted(ln.strip() for ln in obs_tree.stdout.splitlines() if ln.strip())
    if obs_matched != matched:
        cache[ck] = None
        return None

    diff_targets = sorted(
        {p.rsplit("/__init__.py", 1)[0] if p.endswith("/__init__.py") else p for p in matched}
    )
    diff_proc = _run_git(["diff", "--quiet", exp_commit, obs_commit, "--", *diff_targets])
    if diff_proc is None or diff_proc.returncode != 0:
        cache[ck] = None
        return None

    result = {
        "exp_commit": exp_commit,
        "obs_commit": obs_commit,
        "entrypoint": entrypoint,
        "verified_paths": diff_targets,
        "git_diff_empty": True,
    }
    cache[ck] = result
    return result


def reference_revision_and_checkout(
    manifests: Sequence[Mapping[str, Any]],
    ref_entry: Mapping[str, Any] | None,
    store_root: Path | str,
    cache: dict[Any, Any],
    *,
    reference_runs_code: bool,
    declaration: Mapping[str, Any] | None = None,
    decl_path: Path | None = None,
) -> tuple[list[str], list[str], dict[str, Any]]:
    """G06 reference-revision and G07 clean-reference-checkout checks for one cell's manifests.

    This is a seam so legacy non-G06/G07 fixture seeds can pass through when no witnesses exist.
    """
    if not isinstance(ref_entry, Mapping) or not ref_entry:
        return [], [], {}

    rkind = str(ref_entry.get("kind", ""))
    ident = ref_entry.get("identity")
    if not isinstance(ident, Mapping):
        return [], [], {}

    g06_flags: set[str] = set()
    g07_flags: set[str] = set()
    ref_evidence: dict[str, Any] = {"kind": rkind}

    if rkind == "chained_record":
        base_info = resolve_chained_base_result(ref_entry, store_root, cache)
        ref_evidence["base_status"] = base_info["status"]
        ref_evidence["base_result_sha256"] = base_info.get("result_sha256")
        if base_info["status"] == "unresolved":
            g06_flags.add(FLAG_BASE_RESULT_UNRESOLVED)
        elif base_info["status"] == "mismatch":
            g06_flags.add(FLAG_BASE_RESULT_MISMATCH)

    if not reference_runs_code:
        return sorted(g06_flags), sorted(g07_flags), ref_evidence

    is_release_form = rkind == "upstream_live" and any(
        k in ident for k in ("package", "version", "artifact_sha256")
    )
    if is_release_form:
        exp_pkg = str(ident.get("package", ""))
        exp_ver = str(ident.get("version", ""))
        exp_sha = str(ident.get("artifact_sha256", "")).strip().lower()
        observed_releases: list[dict[str, Any]] = []
        for m in manifests:
            wit = m.get("witnesses")
            rr = wit.get("reference_release") if isinstance(wit, Mapping) else None
            if not isinstance(rr, Mapping):
                g06_flags.add(FLAG_REF_RELEASE_UNVERIFIED)
                continue
            observed_releases.append(dict(rr))
            rr_kind = rr.get("kind")
            if rr_kind == "wheel":
                wsha = str(rr.get("wheel_sha256") or "").strip().lower()
                if wsha != exp_sha:
                    g06_flags.add(FLAG_REF_WHEEL_SHA_MISMATCH)
                if rr.get("installed_name") != exp_pkg or rr.get("installed_version") != exp_ver:
                    g06_flags.add(FLAG_REF_VERSION_MISMATCH)
                ef = rr.get("entry_file_sha256")
                rf = rr.get("record_entry_sha256")
                if not (
                    isinstance(ef, str)
                    and _HEX64.fullmatch(ef)
                    and isinstance(rf, str)
                    and _HEX64.fullmatch(rf)
                    and ef == rf
                    and rr.get("record_match") is True
                ):
                    g06_flags.add(FLAG_REF_RECORD_HASH_MISMATCH)
            elif rr_kind == "executable":
                esha = str(rr.get("executable_sha256") or "").strip().lower()
                if esha != exp_sha:
                    g06_flags.add(FLAG_REF_EXE_SHA_MISMATCH)
            else:
                g06_flags.add(FLAG_REF_RELEASE_UNVERIFIED)
        if observed_releases:
            ref_evidence["reference_release"] = observed_releases[-1]
    elif rkind in LIVE_PAIRING_ALLOWED_REFS:
        exp_commit = str(ident.get("commit", "")).strip().lower()
        observed_checkouts: list[dict[str, Any]] = []
        for m in manifests:
            wit = m.get("witnesses")
            rc = wit.get("reference_checkout") if isinstance(wit, Mapping) else None
            obs_commit: str | None = None
            obs_dirty: bool | None = None
            if isinstance(rc, Mapping):
                cval = rc.get("commit")
                if isinstance(cval, str) and cval.strip():
                    obs_commit = cval.strip().lower()
                dval = rc.get("dirty")
                if isinstance(dval, bool):
                    obs_dirty = dval
            if obs_commit is None or obs_dirty is None:
                ref_blob = _load_blob_by_sha(m.get("ref_env_blob_sha256"), store_root, cache)
                ref_groups = (
                    ref_blob.get("groups")
                    if isinstance(ref_blob, Mapping) and isinstance(ref_blob.get("groups"), Mapping)
                    else ref_blob
                )
                git_grp = ref_groups.get("git") if isinstance(ref_groups, Mapping) else None
                if isinstance(git_grp, Mapping):
                    raw_commit = _unwrap_env_field(git_grp.get("commit"))
                    if obs_commit is None and isinstance(raw_commit, str) and raw_commit.strip():
                        obs_commit = raw_commit.strip().lower()
                    raw_dirty = _unwrap_env_field(git_grp.get("dirty"))
                    if obs_dirty is None and isinstance(raw_dirty, bool):
                        obs_dirty = bool(raw_dirty)
            if obs_commit is None:
                g06_flags.add(FLAG_REF_COMMIT_UNVERIFIED)
            elif exp_commit and not _commits_match(exp_commit, obs_commit):
                verified_in_house = _verify_in_house_same_repo_reference(
                    declaration=declaration,
                    ref_entry=ref_entry,
                    exp_commit=exp_commit,
                    obs_commit=obs_commit,
                    obs_dirty=obs_dirty,
                    decl_path=decl_path,
                    cache=cache,
                )
                if verified_in_house is not None:
                    ref_evidence["in_house_same_repo_verified"] = verified_in_house
                else:
                    g06_flags.add(FLAG_REF_COMMIT_MISMATCH)
            if obs_dirty is True:
                g07_flags.add(FLAG_REF_CHECKOUT_DIRTY)
            observed_checkouts.append({"commit": obs_commit, "dirty": obs_dirty})
        if observed_checkouts:
            ref_evidence["reference_checkout"] = observed_checkouts[-1]

    return sorted(g06_flags), sorted(g07_flags), ref_evidence


def _g06(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    store_root: Path | str,
    cache: dict[Any, Any],
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    flags: list[str] = []
    signatures: set[tuple[tuple[str, str], ...]] = set()
    rows_by_run: dict[str, list[dict[str, Any]]] = {}
    for run_id, manifests in runs:
        rows = our_code_keys(manifests, store_root, run_id, cache=cache)
        rows_by_run[run_id] = rows
        judged = [(row, _row_flag(row)) for row in rows]
        # D-S: a script-scope row counts only beside a valid package-scope row of the same run.
        has_package_row = any(flag is None for _row, flag in judged)
        pairs: list[tuple[str, str]] = []
        for row, flag in judged:
            if flag is None or (flag == FLAG_CODE_KEY_SCRIPT_SCOPE and has_package_row):
                sig = (
                    _graph_key_signature(row)
                    if _is_graph_key_row(row)
                    else str(_row_code_digest(row))
                )
                pairs.append((str(row.get("package", "")), sig))
            else:
                flags.append(
                    flag
                )  # absent and invalid rows, or a script row with no package row beside it
        if pairs:
            signatures.add(tuple(sorted(pairs)))
    if len(signatures) > 1:
        flags.append(FLAG_CODE_KEY_MISMATCH)
    return sorted(set(flags)), rows_by_run


def _runtime_signature(records: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(
        json.dumps(r["runtime"], sort_keys=True, separators=(",", ":"), default=str)
        for r in records
        if isinstance(r.get("runtime"), Mapping)
    )


def _runtime_block_complete(runtime: Mapping[str, Any]) -> bool:
    """Recompute completeness from the block, strictly: any malformed part reads as incomplete.

    Complete means every framework entry is a mapping, none is ``absent``, and every field is a mapping that
    is neither ``absent`` nor ``failed:*``. (``compared_call._runtime_complete`` assumes well-formed input
    and raises on a malformed one; a grade must not abort on a record.)
    """
    for block in runtime.values():
        if not isinstance(block, Mapping) or block.get("status") == "absent":
            return False
        fields = block.get("fields")
        if fields is None:
            continue
        if not isinstance(fields, Mapping):
            return False
        for fld in fields.values():
            if not isinstance(fld, Mapping):
                return False
            status = fld.get("status")
            if status == "absent" or (isinstance(status, str) and status.startswith("failed:")):
                return False
    return True


def _side_runtime_flags(records: Sequence[Mapping[str, Any]], declared: Sequence[str]) -> set[str]:
    """Runtime findings for one side of one run, against the frameworks the DECLARATION names.

    A framework the declaration names must read ``status == "captured"`` in the record's runtime block
    (``compared_call.runtime_snapshot``); anything else is partial: missing, ``absent``, ``not_applicable``,
    an unknown status, or a non-mapping entry.
    """
    flags: set[str] = set()
    # A side with no record at all is not judged here: ``side_not_invoked`` (evidence.compared_call_findings)
    # already makes that cell inconclusive.
    for rec in records:
        runtime = rec.get("runtime")
        if not isinstance(runtime, Mapping) or not runtime:
            flags.add(FLAG_RUNTIME_PARTIAL)
            continue
        if rec.get("runtime_complete") is not True or not _runtime_block_complete(runtime):
            flags.add(FLAG_RUNTIME_PARTIAL)
        for fw in RUNTIME_FRAMEWORKS:
            block = runtime.get(fw)
            status = block.get("status") if isinstance(block, Mapping) else None
            if fw in declared:
                if status != "captured":
                    flags.add(FLAG_RUNTIME_PARTIAL)
                    if status in (None, "not_applicable"):
                        # The declaration names it, the script did not declare it.
                        flags.add(FLAG_FRAMEWORK_MISMATCH)
            elif status not in (None, "not_applicable"):
                flags.add(FLAG_FRAMEWORK_MISMATCH)
    return flags


def _pin_failures(copy: Mapping[str, Any]) -> list[str]:
    """The pin-snapshot conditions (spec §3.11.2) that the copy fails, by field name."""
    failed: list[str] = []
    if copy.get("dirty") is not True:
        failed.append("dirty")
    if copy.get("snapshot_mode") != "full":
        failed.append("snapshot_mode")
    if copy.get("wip_ref_ok") is not True:
        failed.append("wip_ref_ok")
    if copy.get("run_ref_ok") is not True:
        failed.append("run_ref_ok")
    wip = copy.get("wip_commit")
    if not (isinstance(wip, str) and wip.strip()):
        failed.append("wip_commit")
    for name in ("skipped_paths", "ignored_declared_paths"):
        if copy.get(name):
            failed.append(name)
    if copy.get("unpinned_reason"):
        failed.append("unpinned_reason")
    return failed


def _pin_copy(store_root: Path | str, run_id: str, cache: dict[Any, Any]) -> dict[str, Any] | None:
    """The run's pin copy, read once per run per *cache*; None when there is none."""
    ck = ("pin", run_id)
    if ck not in cache:
        try:
            cache[ck] = load_pin_copy(store_root, run_id)
        except (PinCopyError, ValueError, OSError):
            cache[ck] = None
    return cache[ck]


def _g07(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    declared: Mapping[str, Sequence[str]],
    reference_runs_code: bool,
    cache: dict[Any, Any],
    *,
    declaration: Mapping[str, Any] | None = None,
    ref_kind: str = "",
    plan_cell: Mapping[str, Any] | None = None,
    declared_kind: str | None = None,
    dump_sha256: str | None = None,
    usable_manifests: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[str], list[dict[str, str]]]:
    flags: set[str] = set()
    snapshots: list[dict[str, str]] = []
    sides = ("ours", "reference") if reference_runs_code else ("ours",)
    for names in declared.values():
        if any(name not in DECLARABLE_FRAMEWORKS for name in names):
            flags.update({FLAG_UNKNOWN_FRAMEWORK, FLAG_RUNTIME_PARTIAL})

    eff_kind = (
        declared_kind if declared_kind is not None else _infer_declared_kind(declaration, plan_cell)
    )
    requires_f64 = cell_requires_float64(plan_cell, declaration, usable_manifests)
    if eff_kind == "bitwise":
        need_det_ops = True
        need_tf32_off = True
    elif eff_kind == "within_tolerance":
        tol_specs = cell_tolerance_spec_for_gpu(plan_cell, declaration, usable_manifests)
        need_det_ops = any(
            requires_gpu_deterministic_ops(eff_kind, td, at, rt) for td, at, rt in tol_specs
        )
        need_tf32_off = any(
            requires_gpu_tf32_disabled(eff_kind, td, at, rt) for td, at, rt in tol_specs
        )
    else:
        need_det_ops = False
        need_tf32_off = False

    env_sec = declaration.get("environment") if isinstance(declaration, Mapping) else None
    raw_pc = env_sec.get("pool_critical") if isinstance(env_sec, Mapping) else None
    declared_pc = (
        tuple(str(k) for k in raw_pc)
        if isinstance(raw_pc, Sequence) and not isinstance(raw_pc, (str, bytes))
        else ()
    )
    custom_pc = tuple(
        k.strip() for k in declared_pc if k.strip() and k.strip() not in _BUILTIN_POOL_CRITICAL_KEYS
    )

    runtime_by_side: dict[str, set[frozenset[str]]] = {side: set() for side in sides}
    static_by_side: dict[str, set[str]] = {side: set() for side in sides}
    ours_git_shas: set[str] = set()
    for run_id, manifests in runs:
        run = runs_by_id.get(run_id)
        if run is None:
            flags.add(FLAG_ENV_INCOMPLETE)
            continue
        # getattr: a test double or an older row may lack a field; a missing field reads as not recorded.
        if not pool_complete(getattr(run, "env_completeness", None)):
            flags.add(FLAG_ENV_INCOMPLETE)
        raw_hash = getattr(run, "git_hash", None)
        if isinstance(raw_hash, str) and _FULL_SHA.fullmatch(raw_hash):
            ours_git_shas.add(raw_hash)
        proc_mode = _process_mode(manifests) if reference_runs_code else "same_process"
        if reference_runs_code:
            own = None if proc_mode == "same_process" else getattr(run, "env_blob_sha256", None)
            for m in manifests:
                flags.update(reference_env_complete(m, store_root, own))
        ours_env_blob = _load_run_env_blob(run, store_root, cache)
        if isinstance(ours_env_blob, Mapping):
            ours_raw_groups = ours_env_blob.get("groups")
            ours_groups: Mapping[str, Any] = (
                ours_raw_groups if isinstance(ours_raw_groups, Mapping) else ours_env_blob
            )
            ours_plugins_grp = _lookup_blob_group(ours_env_blob, ours_groups, "plugins")
            if isinstance(ours_plugins_grp, Mapping):
                p_status = ours_plugins_grp.get("status")
                if isinstance(p_status, str) and p_status.startswith("failed:"):
                    flags.add(FLAG_ENV_INCOMPLETE)
        for side in sides:
            records = _records(manifests, side)
            if (
                side == "ours"
                and custom_pc
                and _custom_pool_critical_missing(ours_env_blob, records, custom_pc)
            ):
                flags.add(FLAG_ENV_INCOMPLETE)
            side_fws = declared.get(side, ())
            flags.update(_side_runtime_flags(records, side_fws))
            runtime_by_side[side].add(_runtime_signature(records))
            if side == "ours" or proc_mode == "same_process":
                side_blobs: list[Mapping[str, Any] | None] = [ours_env_blob for _ in manifests]
            else:
                side_blobs = [
                    _load_blob_by_sha(m.get("ref_env_blob_sha256"), store_root, cache)
                    for m in manifests
                ]
            for sb in side_blobs:
                if isinstance(sb, Mapping):
                    sig = _static_pool_critical_signature(sb, pool_critical=declared_pc)
                    static_by_side[side].add(sig if sig is not None else "")
            for m, side_env_blob in zip(manifests, side_blobs, strict=True):
                m_records = [
                    r
                    for r in (m.get("compared_calls") or ())
                    if isinstance(r, Mapping) and r.get("side") == side
                ]
                for rec in m_records:
                    rt = rec.get("runtime")
                    if requires_f64 and "torch" in side_fws:
                        flags.update(
                            _check_torch_default_dtype_block(
                                rt if isinstance(rt, Mapping) else None
                            )
                        )
                    if isinstance(rt, Mapping) and rt:
                        flags.update(
                            _check_runtime_gpu(
                                rt,
                                side_fws,
                                need_det_ops=need_det_ops,
                                need_tf32_off=need_tf32_off,
                                env_blob=side_env_blob,
                            )
                        )
        raw_hash = getattr(run, "git_hash", None)
        git_hash = raw_hash if isinstance(raw_hash, str) else ""
        git_prov = getattr(run, "git_provenance_source", None)
        if git_prov == "standalone":
            if getattr(run, "env_completeness", None) != "complete" or not getattr(
                run, "env_blob_sha256", None
            ):
                flags.add(FLAG_GIT_STATE_UNUSABLE)
        elif not _FULL_SHA.fullmatch(git_hash) or git_prov == "none":
            flags.add(FLAG_GIT_STATE_UNUSABLE)
        if getattr(run, "git_dirty", False):
            copy = _pin_copy(store_root, run_id, cache)
            if copy is None:
                flags.add(FLAG_DIRTY_NO_PIN_COPY)
                continue
            failed = _pin_failures(copy)
            if failed:
                flags.update(PIN_FLAG_PREFIX + name for name in failed)
            else:
                snapshots.append({"run_id": run_id, "wip_commit": str(copy["wip_commit"])})
    if any(len(seen) > 1 for seen in runtime_by_side.values()):
        flags.add(FLAG_RUNTIME_NOT_UNANIMOUS)
    if len(runs) > 1:
        if len(ours_git_shas) > 1:
            flags.add(FLAG_GIT_SHA_NOT_UNANIMOUS)
        if any(len(seen) > 1 for seen in static_by_side.values()):
            flags.add(FLAG_STATIC_ENV_NOT_UNANIMOUS)
    if ref_kind == "sealed_dump":
        flags.update(
            _check_sealed_dump_v1(
                dump_sha256=dump_sha256,
                declaration=declaration,
                plan_cell=plan_cell,
                usable_manifests=usable_manifests,
                store_root=store_root,
                declared_ref_fws=declared.get("reference", ()),
                requires_f64=requires_f64,
                need_det_ops=need_det_ops,
                need_tf32_off=need_tf32_off,
                cache=cache,
            )
        )
    return sorted(flags), sorted(snapshots, key=lambda s: s["run_id"])


def _evidence(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    rows_by_run: Mapping[str, Sequence[Mapping[str, Any]]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    cache: dict[Any, Any],
    reference_runs_code: bool = False,
    ref_evidence_by_run: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What decided, per pooled run: the code key rows, the loaded-record digest, the pin-copy digest and,
    where the reference side is checked, the reference env blob digests the run's manifests name."""
    out: list[dict[str, Any]] = []
    for run_id, manifests in runs:
        keys = [
            {
                "package": row.get("package"),
                "status": row.get("status"),
                "code_digest": _row_code_digest(row),
                "scope": row.get("scope"),
                "coverage": row.get("coverage"),
                **(
                    {"provider": row.get("provider")}
                    if (_is_graph_key_row(row) or _is_executable_key_row(row))
                    else {}
                ),
                **(
                    {"constants_digest": row.get("constants_digest")}
                    if _is_graph_key_row(row) and row.get("constants_digest") is not None
                    else {}
                ),
            }
            for row in rows_by_run.get(run_id, ())
        ]
        entry: dict[str, Any] = {
            "run_id": run_id,
            "code_keys": keys,
            "loaded_record_sha256": _index_digest(
                store_root, "loaded", run_id, "record_sha256", cache
            ),
        }
        run = runs_by_id.get(run_id)
        if getattr(run, "git_dirty", False):
            entry["pin_copy_sha256"] = _index_digest(
                store_root, "pins", run_id, "pin_sha256", cache
            )
            pin = _pin_copy(store_root, run_id, cache)
            entry["pin_copy"] = (
                dict(pin) if pin is not None else None
            )  # a copy: the cache is shared
        if reference_runs_code:
            entry["ref_env_blob_sha256"] = sorted(
                {str(m.get("ref_env_blob_sha256")) for m in manifests}
            )
            entry["reference_env"] = _process_mode(manifests)
        if ref_evidence_by_run and ref_evidence_by_run.get(run_id):
            entry["reference_evidence"] = dict(ref_evidence_by_run[run_id])
        out.append(entry)
    return out


def check_cell(
    *,
    usable_manifests: Sequence[Mapping[str, Any]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    declaration: Mapping[str, Any] | None = None,
    ref_kind: str = "",
    pairing: str | None = None,
    cache: dict[Any, Any] | None = None,
    plan_cell: Mapping[str, Any] | None = None,
    declared_kind: str | None = None,
    dump_sha256: str | None = None,
    ref_entry: Mapping[str, Any] | None = None,
    decl_path: Path | None = None,
) -> CellEnvFindings:
    """G06 and G07 over the runs that survived G03/G05 and G04 for this cell (dropped runs are not pooled).

    The reference side is checked when the cell's pairing is ``live`` (the reference ran in the evidence
    run); a fixture-paired cell has no reference side here, its producer key covers it (spec §3.15.3). A
    cell that carries no pairing falls back to the reference kind: the kinds that can be live.

    *cache* holds the stored reads for one grade (code key rows, pin copies, index digests), so a run that
    feeds many cells is read once.
    """
    cache = cache if cache is not None else {}
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for m in usable_manifests:
        by_run.setdefault(str(m["run_id"]), []).append(m)
    runs = sorted(by_run.items())
    findings = CellEnvFindings()
    if not runs:
        return findings
    reference_runs_code = pairing == "live" if pairing else ref_kind in REFERENCE_KINDS_THAT_RUN
    eff_ref_entry = ref_entry
    if eff_ref_entry is None and isinstance(declaration, Mapping) and declaration.get("reference"):
        eff_ref_entry = resolve_authoritative_reference(declaration)

    g06_code, rows_by_run = _g06(runs, store_root, cache)
    g07_base, findings.snapshot_commits = _g07(
        runs,
        runs_by_id,
        store_root,
        declared_frameworks(declaration or {}),
        reference_runs_code,
        cache,
        declaration=declaration,
        ref_kind=ref_kind,
        plan_cell=plan_cell,
        declared_kind=declared_kind,
        dump_sha256=dump_sha256,
        usable_manifests=usable_manifests,
    )
    g06_ref_all: set[str] = set(g06_code)
    g07_ref_all: set[str] = set(g07_base)
    ref_evidence_by_run: dict[str, dict[str, Any]] = {}
    for run_id, r_manifests in runs:
        g06_r, g07_r, r_ev = reference_revision_and_checkout(
            r_manifests,
            eff_ref_entry,
            store_root,
            cache,
            reference_runs_code=reference_runs_code,
            declaration=declaration,
            decl_path=decl_path,
        )
        g06_ref_all.update(g06_r)
        g07_ref_all.update(g07_r)
        if r_ev:
            ref_evidence_by_run[run_id] = r_ev
    findings.g06_flags = sorted(g06_ref_all)
    findings.g07_flags = sorted(g07_ref_all)
    findings.evidence = _evidence(
        runs,
        rows_by_run,
        runs_by_id,
        store_root,
        cache,
        reference_runs_code,
        ref_evidence_by_run=ref_evidence_by_run,
    )
    return findings
