"""Optional PyTorch capture adapter for Parity Evidence Standard (WP07; spec 261123 §3.5.3, §5 G24).

Implements ``bathos[torch]`` cell capture and witnesses:
- Forward-hook component capture returning ``None`` (spike S4: hooks never mutate/replace outputs).
- Required check C-NP (§3.5.3): runs capture-off twice and capture-on once, emits canonical
  output digests, and evaluates bitwise reproducibility or declared ``[[tolerance]]`` repro floor
  (``c_np_within_repro_floor`` vs explicit ``no_repro_floor`` when tolerance is absent).
- ``compared_call`` torch runtime extension fields (``torch_version``, ``cuda_version``,
  ``cudnn_version``, ``cudnn_deterministic``, ``cudnn_benchmark``, ``num_threads``,
  ``cublas_workspace_config``).
- G24 dispatch-counter witness for non-lowered implementations: counts invocations of the
  declared implementation entry during the compared call, reporting ``dispatch_count == 0``
  (``own_path_not_shown``) if the implementation silently delegates to the reference instead.
- :func:`write_cell_evidence` producing a validated ``cell_evidence.v1`` manifest.

CRITICAL: This module is an optional ``bathos[torch]`` adapter and MUST NEVER be imported by
``bathos`` core modules.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
import os
import re
import sys
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from bathos.errors import TorchAdapterError
from bathos.parity.compared_call import compared_call, digest_value, resolve_callable
from bathos.parity.evidence import write_cell_evidence as _core_write_cell_evidence
from bathos.parity.metrics import compare_bitwise, compare_within_tolerance
from bathos.parity.npy_stdlib import StringArray, canonical_array_digest, coerce_to_raw_array
from bathos.parity.store import ParityStore

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


def _get_torch(torch_mod: Any = None) -> Any:
    """Resolve ``torch`` lazily without assuming it is installed at import time."""
    if torch_mod is not None:
        return torch_mod
    loaded = sys.modules.get("torch")
    if loaded is not None:
        return loaded
    try:
        return importlib.import_module("torch")
    except ImportError as exc:
        raise TorchAdapterError(
            "PyTorch is required for bathos.parity.torch_adapter (install `bathos[torch]`)"
        ) from exc


def tensor_to_numpy(value: Any) -> Any:
    """Recursively convert tensor-like objects to detached CPU NumPy arrays without mutating inputs."""
    if value is None or isinstance(value, (bool, int, float, str, bytes, np.ndarray, StringArray)):
        return value
    if isinstance(value, Mapping):
        return {str(k): tensor_to_numpy(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(tensor_to_numpy(v) for v in value)
    if isinstance(value, list):
        return [tensor_to_numpy(v) for v in value]
    obj = value
    if hasattr(obj, "detach"):
        obj = obj.detach()
    if hasattr(obj, "cpu"):
        obj = obj.cpu()
    if hasattr(obj, "numpy"):
        return np.array(obj.numpy(), copy=True)
    if hasattr(obj, "tolist"):
        return np.asarray(obj.tolist())
    return obj


def _flatten_leaf_arrays(value: Any, prefix: str = "output") -> dict[str, np.ndarray]:
    """Flatten nested arrays/tensors into a deterministic name -> ndarray mapping."""
    conv = tensor_to_numpy(value)
    out: dict[str, np.ndarray] = {}

    def _visit(node: Any, key: str) -> None:
        if isinstance(node, Mapping):
            for sub_k in sorted(node):
                _visit(node[sub_k], f"{key}.{sub_k}")
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _visit(item, f"{key}_{idx}")
        elif isinstance(node, np.ndarray):
            out[key] = np.ascontiguousarray(node)
        elif isinstance(node, (int, float, bool)):
            out[key] = np.asarray(node)

    _visit(conv, prefix)
    return out


def canonical_output_digests(value: Any, *, prefix: str = "output") -> tuple[str, dict[str, str]]:
    """Return ``(combined_sha256, per_array_canonical_digests)`` for a model output."""
    conv = tensor_to_numpy(value)
    combined = digest_value(conv)
    leaf_arrays = _flatten_leaf_arrays(conv, prefix=prefix)
    per_array: dict[str, str] = {}
    for key, arr in sorted(leaf_arrays.items()):
        raw = coerce_to_raw_array(arr)
        per_array[key] = canonical_array_digest(raw.dtype, raw.shape, raw.data)
    return combined, per_array


def _invoke_model(
    model: Any,
    inputs: Any,
    *,
    call_fn: Callable[..., Any] | None = None,
) -> Any:
    if call_fn is not None:
        return call_fn(model, inputs)
    if isinstance(inputs, Mapping):
        return model(**inputs)
    if isinstance(inputs, tuple):
        return model(*inputs)
    return model(inputs)


def resolve_torch_module(root_model: Any, target: Any) -> Any:
    """Resolve *target* (module object or dotted submodule path) from *root_model*."""
    if not isinstance(target, str):
        return target
    if not target:
        return root_model
    get_sub = getattr(root_model, "get_submodule", None)
    if callable(get_sub):
        try:
            return get_sub(target)
        except Exception as exc:
            raise TorchAdapterError(f"Failed to resolve submodule {target!r}: {exc}") from exc
    cur = root_model
    for part in target.split("."):
        if not hasattr(cur, part):
            raise TorchAdapterError(f"Model has no submodule {part!r} along path {target!r}")
        cur = getattr(cur, part)
    return cur


def make_forward_hook(
    component_id: str,
    sink: dict[str, list[np.ndarray]],
    *,
    hook_fn: Callable[[Any, Any, Any], Any] | None = None,
    invoked: set[str] | None = None,
) -> Callable[[Any, Any, Any], Any]:
    """Create a ``register_forward_hook`` callback that copies all leaf outputs and returns ``None`` (S4).

    When *hook_fn* is supplied (for negative-control testing), its return value is propagated so
    C-NP detects output perturbation.
    """

    def _hook(module: Any, args: Any, output: Any) -> Any:
        if invoked is not None:
            invoked.add(component_id)
        leafs = _flatten_leaf_arrays(output, prefix=component_id)
        for leaf_key in sorted(leafs):
            sink.setdefault(leaf_key, []).append(np.array(leafs[leaf_key], copy=True))
        if hook_fn is not None:
            return hook_fn(module, args, output)
        return None

    return _hook


def _capture_torch_components_detailed(
    model: Any,
    inputs: Any,
    *,
    component_modules: Mapping[str, Any] | None = None,
    hook_overrides: Mapping[str, Callable[[Any, Any, Any], Any]] | None = None,
    call_fn: Callable[..., Any] | None = None,
) -> tuple[Any, dict[str, np.ndarray], tuple[str, ...]]:
    """Run *model* once with non-perturbing forward hooks and return ``(output, captured_arrays, missing_components)``."""
    targets = dict(component_modules) if component_modules is not None else {"root": model}
    overrides = dict(hook_overrides) if hook_overrides is not None else {}
    sink: dict[str, list[np.ndarray]] = {}
    invoked: set[str] = set()
    handles: list[Any] = []

    try:
        for cid, target in targets.items():
            submod = resolve_torch_module(model, target)
            reg_fn = getattr(submod, "register_forward_hook", None)
            if not callable(reg_fn):
                raise TorchAdapterError(
                    f"Component target {cid!r} ({type(submod).__qualname__}) lacks register_forward_hook"
                )
            hook_cb = make_forward_hook(cid, sink, hook_fn=overrides.get(cid), invoked=invoked)
            handles.append(reg_fn(hook_cb))

        output = _invoke_model(model, inputs, call_fn=call_fn)
    finally:
        for handle in reversed(handles):
            with contextlib.suppress(Exception):
                handle.remove()

    captured: dict[str, np.ndarray] = {}
    for leaf_key, arrays in sorted(sink.items()):
        if len(arrays) == 1:
            captured[leaf_key] = arrays[0]
        elif all(a.shape == arrays[0].shape and a.dtype == arrays[0].dtype for a in arrays):
            captured[leaf_key] = np.stack(arrays, axis=0)
        else:
            for call_idx, arr in enumerate(arrays):
                captured[f"{leaf_key}.call_{call_idx}"] = arr
    missing_components = tuple(cid for cid in targets if cid not in invoked)
    return output, captured, missing_components


def capture_torch_components(
    model: Any,
    inputs: Any,
    *,
    component_modules: Mapping[str, Any] | None = None,
    hook_overrides: Mapping[str, Callable[[Any, Any, Any], Any]] | None = None,
    call_fn: Callable[..., Any] | None = None,
) -> tuple[Any, dict[str, np.ndarray]]:
    """Run *model* once with non-perturbing forward hooks and return ``(output, captured_arrays)``."""
    output, captured, _ = _capture_torch_components_detailed(
        model,
        inputs,
        component_modules=component_modules,
        hook_overrides=hook_overrides,
        call_fn=call_fn,
    )
    return output, captured


# ── C-NP Non-Perturbation Procedure (§3.5.3) ──────────────────────────────────


@dataclass(frozen=True)
class CNPResult:
    """Canonical C-NP non-perturbation witness (§3.5.3)."""

    status: str  # passed | c_np_within_repro_floor | failed | inconclusive
    passed: bool
    bitwise_reproducible: bool
    c_np_within_repro_floor: bool
    has_repro_floor: bool
    repro_floor_status: str
    reason: str | None
    capture_off_1_sha256: str
    capture_off_2_sha256: str
    capture_on_sha256: str
    capture_off_digests: dict[str, str]
    capture_on_digests: dict[str, str]
    tolerance: dict[str, Any] | None = None
    max_abs_diff_off: float | None = None
    max_abs_diff_on: float | None = None
    missing_components: tuple[str, ...] = ()
    diagnostic_flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "c_np.v1",
            "status": self.status,
            "passed": self.passed,
            "bitwise_reproducible": self.bitwise_reproducible,
            "c_np_within_repro_floor": self.c_np_within_repro_floor,
            "has_repro_floor": self.has_repro_floor,
            "repro_floor_status": self.repro_floor_status,
            "reason": self.reason,
            "capture_off_1_sha256": self.capture_off_1_sha256,
            "capture_off_2_sha256": self.capture_off_2_sha256,
            "capture_on_sha256": self.capture_on_sha256,
            "capture_off_digests": dict(self.capture_off_digests),
            "capture_on_digests": dict(self.capture_on_digests),
            "tolerance": dict(self.tolerance) if self.tolerance is not None else None,
            "max_abs_diff_off": self.max_abs_diff_off,
            "max_abs_diff_on": self.max_abs_diff_on,
            "missing_components": list(self.missing_components),
            "diagnostic_flags": list(self.diagnostic_flags),
        }


def _all_leaf_bitwise_equal(a: Any, b: Any) -> bool:
    la = _flatten_leaf_arrays(a)
    lb = _flatten_leaf_arrays(b)
    if set(la) != set(lb):
        return False
    if not la:
        return digest_value(tensor_to_numpy(a)) == digest_value(tensor_to_numpy(b))
    for k in la:
        res = compare_bitwise(la[k], lb[k], allow_all_nonfinite_matching_masks=False)
        if not res.equal:
            return False
    return True


def _all_leaf_within_tolerance(
    a: Any, b: Any, *, atol: float, rtol: float
) -> tuple[bool, float | None]:
    la = _flatten_leaf_arrays(a)
    lb = _flatten_leaf_arrays(b)
    if set(la) != set(lb) or not la:
        return False, None
    worst_abs = 0.0
    all_ok = True
    for k in la:
        cmp_res = compare_within_tolerance(
            la[k],
            lb[k],
            atol=atol,
            rtol=rtol,
            allow_all_nonfinite_matching_masks=False,
        )
        if cmp_res.max_abs_diff is not None:
            worst_abs = max(worst_abs, float(cmp_res.max_abs_diff))
        if not cmp_res.within_tolerance:
            all_ok = False
    return all_ok, worst_abs


def _evaluate_c_np(
    off_1: Any,
    off_2: Any,
    on_out: Any,
    *,
    tolerance: Mapping[str, Any] | None = None,
    missing_components: tuple[str, ...] = (),
) -> CNPResult:
    """Evaluate C-NP digests and reproducibility floor from ``(off_1, off_2, on_out)``."""
    off1_sha, off1_digests = canonical_output_digests(off_1)
    off2_sha, _ = canonical_output_digests(off_2)
    on_sha, on_digests = canonical_output_digests(on_out)

    norm_tol: dict[str, Any] | None = None
    if tolerance is not None:
        if "atol" not in tolerance or "rtol" not in tolerance:
            raise TorchAdapterError("C-NP tolerance mapping must contain 'atol' and 'rtol'")
        norm_tol = {k: v for k, v in tolerance.items()}
        norm_tol["atol"] = float(tolerance["atol"])
        norm_tol["rtol"] = float(tolerance["rtol"])

    diag_flags: tuple[str, ...] = ("missing_components",) if missing_components else ()

    off_bitwise = (off1_sha == off2_sha) and _all_leaf_bitwise_equal(off_1, off_2)
    if off_bitwise:
        on_bitwise = (on_sha == off1_sha) and _all_leaf_bitwise_equal(on_out, off_1)
        if on_bitwise:
            return CNPResult(
                status="passed",
                passed=True,
                bitwise_reproducible=True,
                c_np_within_repro_floor=False,
                has_repro_floor=norm_tol is not None,
                repro_floor_status="bitwise_reproducible",
                reason=None,
                capture_off_1_sha256=off1_sha,
                capture_off_2_sha256=off2_sha,
                capture_on_sha256=on_sha,
                capture_off_digests=off1_digests,
                capture_on_digests=on_digests,
                tolerance=norm_tol,
                max_abs_diff_off=0.0,
                max_abs_diff_on=0.0,
                missing_components=missing_components,
                diagnostic_flags=diag_flags,
            )
        return CNPResult(
            status="failed",
            passed=False,
            bitwise_reproducible=True,
            c_np_within_repro_floor=False,
            has_repro_floor=norm_tol is not None,
            repro_floor_status="capture_perturbed",
            reason="c_np_failed",
            capture_off_1_sha256=off1_sha,
            capture_off_2_sha256=off2_sha,
            capture_on_sha256=on_sha,
            capture_off_digests=off1_digests,
            capture_on_digests=on_digests,
            tolerance=norm_tol,
            max_abs_diff_off=0.0,
            max_abs_diff_on=None,
            missing_components=missing_components,
            diagnostic_flags=diag_flags,
        )

    # Non-bitwise-reproducible (or degenerate all-nonfinite) capture-off runs
    if norm_tol is None:
        return CNPResult(
            status="inconclusive",
            passed=False,
            bitwise_reproducible=False,
            c_np_within_repro_floor=False,
            has_repro_floor=False,
            repro_floor_status="no_repro_floor",
            reason="c_np_failed",
            capture_off_1_sha256=off1_sha,
            capture_off_2_sha256=off2_sha,
            capture_on_sha256=on_sha,
            capture_off_digests=off1_digests,
            capture_on_digests=on_digests,
            tolerance=None,
            missing_components=missing_components,
            diagnostic_flags=diag_flags,
        )

    atol = float(norm_tol["atol"])
    rtol = float(norm_tol["rtol"])
    off_ok, max_off = _all_leaf_within_tolerance(off_2, off_1, atol=atol, rtol=rtol)
    on_ok, max_on = _all_leaf_within_tolerance(on_out, off_1, atol=atol, rtol=rtol)
    if off_ok and on_ok:
        return CNPResult(
            status="c_np_within_repro_floor",
            passed=True,
            bitwise_reproducible=False,
            c_np_within_repro_floor=True,
            has_repro_floor=True,
            repro_floor_status="c_np_within_repro_floor",
            reason=None,
            capture_off_1_sha256=off1_sha,
            capture_off_2_sha256=off2_sha,
            capture_on_sha256=on_sha,
            capture_off_digests=off1_digests,
            capture_on_digests=on_digests,
            tolerance=norm_tol,
            max_abs_diff_off=max_off,
            max_abs_diff_on=max_on,
            missing_components=missing_components,
            diagnostic_flags=diag_flags,
        )

    return CNPResult(
        status="failed",
        passed=False,
        bitwise_reproducible=False,
        c_np_within_repro_floor=False,
        has_repro_floor=True,
        repro_floor_status="exceeds_repro_floor",
        reason="c_np_failed",
        capture_off_1_sha256=off1_sha,
        capture_off_2_sha256=off2_sha,
        capture_on_sha256=on_sha,
        capture_off_digests=off1_digests,
        capture_on_digests=on_digests,
        tolerance=norm_tol,
        max_abs_diff_off=max_off,
        max_abs_diff_on=max_on,
        missing_components=missing_components,
        diagnostic_flags=diag_flags,
    )


def run_c_np(
    model: Any,
    inputs: Any,
    *,
    component_modules: Mapping[str, Any] | None = None,
    hook_overrides: Mapping[str, Callable[[Any, Any, Any], Any]] | None = None,
    tolerance: Mapping[str, Any] | None = None,
    call_fn: Callable[..., Any] | None = None,
) -> tuple[CNPResult, dict[str, np.ndarray], Any]:
    """Execute C-NP (§3.5.3): two capture-off runs followed by one capture-on run."""
    off_1 = _invoke_model(model, inputs, call_fn=call_fn)
    off_2 = _invoke_model(model, inputs, call_fn=call_fn)
    on_out, captured, missing_components = _capture_torch_components_detailed(
        model,
        inputs,
        component_modules=component_modules,
        hook_overrides=hook_overrides,
        call_fn=call_fn,
    )
    res = _evaluate_c_np(
        off_1,
        off_2,
        on_out,
        tolerance=tolerance,
        missing_components=missing_components,
    )
    return res, captured, on_out


# ── Extended Torch Runtime Fields for compared_call ───────────────────────────


def capture_torch_runtime_extension(torch_mod: Any = None) -> dict[str, dict[str, Any]]:
    """Capture extended PyTorch runtime fields for ``compared_call`` records without CUDA init."""
    mod = torch_mod if torch_mod is not None else sys.modules.get("torch")
    if mod is None:
        return {}

    fields: dict[str, dict[str, Any]] = {}

    def _cap(name: str, reader: Callable[[], Any]) -> None:
        try:
            val = reader()
        except AttributeError:
            fields[name] = {"status": "not_applicable", "reason": "attr_unavailable"}
        except Exception as exc:  # noqa: BLE001
            fields[name] = {"status": f"failed:{type(exc).__name__}"}
        else:
            fields[name] = {"status": "captured", "value": val}

    _cap("torch_version", lambda: str(mod.__version__))
    _cap("cuda_version", lambda: getattr(getattr(mod, "version", None), "cuda", None))
    _cap("cudnn_version", lambda: mod.backends.cudnn.version())
    _cap("cudnn_deterministic", lambda: bool(mod.backends.cudnn.deterministic))
    _cap("cudnn_benchmark", lambda: bool(mod.backends.cudnn.benchmark))
    _cap("num_threads", lambda: int(mod.get_num_threads()))
    _cap("cublas_workspace_config", lambda: os.environ.get("CUBLAS_WORKSPACE_CONFIG"))
    return fields


def enrich_compared_call_records(
    records: Sequence[Mapping[str, Any]],
    *,
    torch_mod: Any = None,
) -> list[dict[str, Any]]:
    """Return copies of *records* with extended torch runtime fields merged into ``runtime.torch.fields``."""
    ext = capture_torch_runtime_extension(torch_mod=torch_mod)
    out: list[dict[str, Any]] = []
    for rec in records:
        copied = dict(rec)
        runtime = copied.get("runtime")
        if isinstance(runtime, Mapping) and ext:
            rt_copy = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in runtime.items()}
            t_block = rt_copy.get("torch")
            if isinstance(t_block, dict) and t_block.get("status") == "captured":
                merged_fields = dict(t_block.get("fields") or {})
                for fk, fv in ext.items():
                    merged_fields.setdefault(fk, fv)
                t_block["fields"] = merged_fields
            copied["runtime"] = rt_copy
        out.append(copied)
    return out


# ── G24 Dispatch-Counter Witness (Non-Lowered Implementations) ────────────────


@dataclass(frozen=True)
class G24DispatchWitness:
    """Runtime G24 own-code-path witness for non-lowered implementations (§5 G24)."""

    dispatch_count: int
    raw_entry_calls: int
    reference_calls_during_ours: int
    delegated_to_reference: bool
    passed: bool
    reason: str | None
    declared_impl: str
    ours_code_key: Any = None
    reference_code_key: Any = None
    code_keys_differ: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "g24_dispatch.v1",
            "kind": "dispatch_counter",
            "dispatch_count": self.dispatch_count,
            "raw_entry_calls": self.raw_entry_calls,
            "reference_calls_during_ours": self.reference_calls_during_ours,
            "delegated_to_reference": self.delegated_to_reference,
            "passed": self.passed,
            "reason": self.reason,
            "declared_impl": self.declared_impl,
            "ours_code_key": self.ours_code_key,
            "reference_code_key": self.reference_code_key,
            "code_keys_differ": self.code_keys_differ,
        }


def _collect_callable_bindings(
    fn: Any,
    *,
    max_depth: int = 3,
    max_callables: int = 256,
) -> tuple[list[dict[str, Any]], list[Any]]:
    globals_list: list[dict[str, Any]] = []
    cells_list: list[Any] = []
    seen_globals: set[int] = set()
    seen_cells: set[int] = set()
    seen_fn: set[int] = set()
    queue: list[tuple[Any, int]] = [(fn, 0)]

    while queue and len(seen_fn) < max_callables:
        cur, depth = queue.pop(0)
        for _ in range(32):
            if cur is None or id(cur) in seen_fn:
                break
            seen_fn.add(id(cur))
            g = getattr(cur, "__globals__", None)
            if isinstance(g, dict) and id(g) not in seen_globals:
                seen_globals.add(id(g))
                globals_list.append(g)
                if depth < max_depth:
                    for val in list(g.values()):
                        if callable(val) and not isinstance(val, type) and id(val) not in seen_fn:
                            mod_name = getattr(val, "__module__", "") or ""
                            if not mod_name.startswith(
                                ("builtins", "typing", "collections", "functools", "inspect")
                            ):
                                queue.append((val, depth + 1))
            closure = getattr(cur, "__closure__", None)
            if closure:
                for cell in closure:
                    if id(cell) not in seen_cells:
                        seen_cells.add(id(cell))
                        cells_list.append(cell)
                    if depth < max_depth:
                        with contextlib.suppress(ValueError):
                            cval = cell.cell_contents
                            if (
                                callable(cval)
                                and not isinstance(cval, type)
                                and id(cval) not in seen_fn
                            ):
                                queue.append((cval, depth + 1))
            if isinstance(cur, functools.partial):
                cur = cur.func
            elif inspect.ismethod(cur):
                cur = cur.__func__
            elif hasattr(cur, "__wrapped__"):
                cur = cur.__wrapped__
            elif not inspect.isroutine(cur) and callable(getattr(cur, "forward", None)):
                cur = cur.forward
            elif not inspect.isroutine(cur) and callable(getattr(cur, "__call__", None)):
                cur = cur.__call__
            else:
                break
    return globals_list, cells_list


@contextmanager
def _instrument_callable_target(
    entry_context: Any,
    target: Any,
    *,
    explicit_slot: tuple[Any, str] | None,
    on_call: Callable[[], None],
) -> Iterator[None]:
    """Instrument *target* via hook, explicit ``(obj, attr)``, module attr, ``__call__``, or bindings."""
    restores: list[Callable[[], None]] = []

    if explicit_slot is not None:
        container, key = explicit_slot
        if isinstance(container, dict):
            orig = container[key]

            def _wrapped_dict(*args: Any, **kwargs: Any) -> Any:
                on_call()
                return orig(*args, **kwargs)

            container[key] = _wrapped_dict
            restores.append(lambda c=container, k=key, o=orig: c.__setitem__(k, o))
        else:
            orig = getattr(container, key)

            def _wrapped_attr(*args: Any, **kwargs: Any) -> Any:
                on_call()
                return orig(*args, **kwargs)

            setattr(container, key, _wrapped_attr)
            restores.append(lambda c=container, k=key, o=orig: setattr(c, k, o))

    if target is not None:
        reg_hook = getattr(target, "register_forward_hook", None)
        if callable(reg_hook):

            def _counter_hook(_mod: Any, _args: Any, _out: Any) -> None:
                on_call()
                return None

            handle = reg_hook(_counter_hook)
            restores.append(handle.remove)

        # Bound method: instrument attribute on __self__ (and hook __self__ if nn.Module.forward)
        if inspect.ismethod(target) and target.__self__ is not None:
            meth_self = target.__self__
            meth_name = getattr(target.__func__, "__name__", "")
            if meth_name and getattr(meth_self, meth_name, None) == target:
                orig_meth = getattr(meth_self, meth_name)

                def _wrapped_meth(*args: Any, _orig: Any = orig_meth, **kwargs: Any) -> Any:
                    on_call()
                    return _orig(*args, **kwargs)

                with contextlib.suppress(AttributeError, TypeError):
                    setattr(meth_self, meth_name, _wrapped_meth)
                    restores.append(
                        lambda o=meth_self, n=meth_name, orig=orig_meth: setattr(o, n, orig)
                    )
            if meth_name == "forward" and callable(
                getattr(meth_self, "register_forward_hook", None)
            ):

                def _meth_hook(_mod: Any, _args: Any, _out: Any) -> None:
                    on_call()
                    return None

                mhandle = meth_self.register_forward_hook(_meth_hook)
                restores.append(mhandle.remove)

        # Custom callable instance without register_forward_hook: wrap cls.__call__ for this instance
        if (
            not callable(reg_hook)
            and not inspect.isroutine(target)
            and not isinstance(target, (type, functools.partial))
        ):
            tgt_cls = type(target)
            raw_cls_call = tgt_cls.__dict__.get("__call__")
            if isinstance(raw_cls_call, types.FunctionType):

                def _wrapped_cls_call(
                    self_obj: Any,
                    *args: Any,
                    _orig: Any = raw_cls_call,
                    _tgt: Any = target,
                    **kwargs: Any,
                ) -> Any:
                    if self_obj is _tgt:
                        on_call()
                    return _orig(self_obj, *args, **kwargs)

                with contextlib.suppress(TypeError, AttributeError):
                    setattr(tgt_cls, "__call__", _wrapped_cls_call)
                    restores.append(
                        lambda cls=tgt_cls, orig=raw_cls_call: setattr(cls, "__call__", orig)
                    )

        # Patch module-level attribute if target is a module-level function/callable
        resolved_target = resolve_callable(target)
        mod_name = getattr(resolved_target, "__module__", None)
        attr_name = getattr(resolved_target, "__name__", None)
        if isinstance(mod_name, str) and isinstance(attr_name, str) and attr_name:
            mod_obj = sys.modules.get(mod_name)
            if mod_obj is not None and isinstance(getattr(mod_obj, "__dict__", None), dict):
                cur_attr = mod_obj.__dict__.get(attr_name)
                if cur_attr is target or cur_attr is resolved_target:

                    def _wrapped_mod_attr(*args: Any, _orig: Any = cur_attr, **kwargs: Any) -> Any:
                        on_call()
                        return _orig(*args, **kwargs)

                    mod_obj.__dict__[attr_name] = _wrapped_mod_attr
                    restores.append(
                        lambda md=mod_obj.__dict__, k=attr_name, ov=cur_attr: md.__setitem__(k, ov)
                    )

        # Also patch bindings in entry_context (and reachable helper) __globals__ and __closure__
        globals_list, cells_list = _collect_callable_bindings(entry_context)

        def _make_binding_wrapper(orig_fn: Any) -> Callable[..., Any]:
            def _wrapped_binding(*args: Any, **kwargs: Any) -> Any:
                on_call()
                return orig_fn(*args, **kwargs)

            return _wrapped_binding

        for g in globals_list:
            for k, val in list(g.items()):
                if val is target or (
                    not isinstance(val, type) and resolve_callable(val) is resolved_target
                ):
                    wrapped_val = _make_binding_wrapper(val)
                    g[k] = wrapped_val
                    restores.append(lambda gd=g, key=k, ov=val: gd.__setitem__(key, ov))

        for cell in cells_list:
            with contextlib.suppress(ValueError):
                cval = cell.cell_contents
                if cval is target or (
                    not isinstance(cval, type) and resolve_callable(cval) is resolved_target
                ):
                    wrapped_cell = _make_binding_wrapper(cval)
                    cell.cell_contents = wrapped_cell
                    restores.append(lambda c=cell, ov=cval: setattr(c, "cell_contents", ov))

    try:
        yield
    finally:
        for restore in reversed(restores):
            with contextlib.suppress(Exception):
                restore()


def _normalize_code_key(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, Mapping):
        status = val.get("status")
        if status == "absent":
            return None
        if status == "ok":
            return (
                val.get("graph_key")
                or val.get("code_digest")
                or val.get("key")
                or val.get("implementation_sha256")
                or dict(val)
            )
        return dict(val)
    return val


def _evaluate_code_keys(
    ours_code_key: Any,
    reference_code_key: Any,
    *,
    require_code_keys: bool,
) -> tuple[bool | None, bool]:
    """Return ``(code_keys_differ, code_keys_ok)``."""
    checking = require_code_keys or (ours_code_key is not None) or (reference_code_key is not None)
    if not checking:
        return None, True
    norm_o = _normalize_code_key(ours_code_key)
    norm_r = _normalize_code_key(reference_code_key)
    if norm_o is not None and norm_r is not None:
        differ = norm_o != norm_r
        return differ, differ is True
    if norm_o is not None or norm_r is not None:
        return False, False
    return None, False


def run_with_dispatch_counter(
    ours_entry: Callable[..., Any],
    *args: Any,
    impl_entry: Any = None,
    impl_target: tuple[Any, str] | None = None,
    reference_entry: Any = None,
    ours_code_key: Any = None,
    reference_code_key: Any = None,
    require_code_keys: bool = False,
    **kwargs: Any,
) -> tuple[Any, G24DispatchWitness]:
    """Invoke *ours_entry* while counting calls into the declared internal implementation entry (G24).

    Requires an explicit internal *impl_entry* (distinct from outer *ours_entry*) or *impl_target*.
    If *ours_entry* calls *reference_entry* anywhere during execution (even alongside a decoy
    *impl_entry*), aliases it, omits an internal *impl_entry*, or fails code-key distinction when
    checked, ``dispatch_count`` / ``passed`` fails closed with ``reason="own_path_not_shown"``.
    """
    target_impl = impl_entry
    impl_name = (
        f"{getattr(target_impl, '__module__', '<unknown>')}.{getattr(target_impl, '__qualname__', type(target_impl).__qualname__)}"
        if target_impl is not None
        else f"{impl_target[1]}"
        if impl_target is not None
        else "<unknown>"
    )

    impl_calls = 0
    raw_entry_calls = 0
    ref_calls = 0

    def _on_impl() -> None:
        nonlocal impl_calls
        impl_calls += 1

    def _on_ref() -> None:
        nonlocal ref_calls
        ref_calls += 1

    direct_alias = reference_entry is not None and (
        ours_entry is reference_entry
        or resolve_callable(ours_entry) is resolve_callable(reference_entry)
    )
    impl_is_outer = (
        impl_target is None
        and target_impl is not None
        and (
            target_impl is ours_entry
            or resolve_callable(target_impl) is resolve_callable(ours_entry)
        )
    )
    impl_is_ref = (
        reference_entry is not None
        and target_impl is not None
        and (
            target_impl is reference_entry
            or resolve_callable(target_impl) is resolve_callable(reference_entry)
        )
    )
    has_internal_impl = (target_impl is not None or impl_target is not None) and (not impl_is_outer)

    ref_cm = (
        _instrument_callable_target(
            ours_entry, reference_entry, explicit_slot=None, on_call=_on_ref
        )
        if (reference_entry is not None and not direct_alias)
        else contextlib.nullcontext()
    )
    impl_cm = (
        _instrument_callable_target(
            ours_entry, target_impl, explicit_slot=impl_target, on_call=_on_impl
        )
        if (has_internal_impl and not direct_alias and not impl_is_ref)
        else contextlib.nullcontext()
    )

    with ref_cm, impl_cm:
        raw_entry_calls += 1
        output = ours_entry(*args, **kwargs)

    delegated = direct_alias or impl_is_ref or (ref_calls > 0)
    effective_count = 0 if (delegated or not has_internal_impl) else impl_calls

    code_keys_differ, code_keys_ok = _evaluate_code_keys(
        ours_code_key,
        reference_code_key,
        require_code_keys=require_code_keys,
    )

    passed = (effective_count > 0) and (not delegated) and code_keys_ok
    reason = None if passed else "own_path_not_shown"
    witness = G24DispatchWitness(
        dispatch_count=effective_count,
        raw_entry_calls=raw_entry_calls,
        reference_calls_during_ours=ref_calls,
        delegated_to_reference=delegated,
        passed=passed,
        reason=reason,
        declared_impl=impl_name,
        ours_code_key=ours_code_key,
        reference_code_key=reference_code_key,
        code_keys_differ=code_keys_differ,
    )
    return output, witness


# ── cell_evidence.v1 Writer Helper ────────────────────────────────────────────


def _assemble_arrays_dict(
    output: Any,
    captured: Mapping[str, np.ndarray],
    *,
    prefix: str = "output",
) -> dict[str, np.ndarray]:
    arrays = dict(_flatten_leaf_arrays(output, prefix=prefix))
    for cid, arr in sorted(captured.items()):
        arrays[f"component.{cid}"] = arr
    return arrays


def _extract_non_absent_code_key(records: Sequence[Mapping[str, Any]]) -> Any:
    if not records:
        return None
    ck = records[-1].get("code_key")
    if isinstance(ck, Mapping) and ck.get("status") == "absent":
        return None
    return ck


def _apply_explicit_code_key_to_records(records: list[dict[str, Any]], explicit_ck: Any) -> None:
    if not records or explicit_ck is None:
        return
    last = records[-1]
    existing = last.get("code_key")
    if isinstance(existing, Mapping) and existing.get("status") != "absent":
        return
    if isinstance(explicit_ck, Mapping):
        last["code_key"] = dict(explicit_ck)
    elif isinstance(explicit_ck, str) and _HEX64_RE.match(explicit_ck.strip().lower()):
        norm = explicit_ck.strip().lower()
        last["code_key"] = {
            "status": "ok",
            "provider": "explicit",
            "graph_key": norm,
            "code_digest": norm,
        }


def write_cell_evidence(
    *,
    store: ParityStore | Path | str,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours_model: Any,
    inputs: Any,
    reference_model: Any = None,
    component_modules: Mapping[str, Any] | None = None,
    reference_component_modules: Mapping[str, Any] | None = None,
    hook_overrides: Mapping[str, Callable[[Any, Any, Any], Any]] | None = None,
    tolerance: Mapping[str, Any] | None = None,
    impl_entry: Any = None,
    impl_target: tuple[Any, str] | None = None,
    ours_code_key: Any = None,
    reference_code_key: Any = None,
    require_code_keys: bool = False,
    rng_strategy: str | None = None,
    declared_draw_sites: Sequence[Any] = (),
    witnesses: Mapping[str, Any] | None = None,
    ref_env_blob_sha256: str | None = None,
    torch_mod: Any = None,
    call_fn: Callable[..., Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run C-NP capture, ``compared_call``, and G24 dispatch counting, then write ``cell_evidence.v1``."""
    t_mod = _get_torch(torch_mod)
    torch_ver = str(getattr(t_mod, "__version__", "unknown"))

    # 1. Two capture-off invocations on ours
    off_1 = _invoke_model(ours_model, inputs, call_fn=call_fn)
    off_2 = _invoke_model(ours_model, inputs, call_fn=call_fn)

    # 2. Single capture-on invocation inside compared_call (+ optional G24 dispatch counter)
    if call_fn is not None:
        call_args: tuple[Any, ...] = (ours_model, inputs)
        call_kwargs: dict[str, Any] = {}
        entry_callable: Callable[..., Any] = call_fn
    elif isinstance(inputs, Mapping):
        call_args = ()
        call_kwargs = dict(inputs)
        entry_callable = ours_model
    elif isinstance(inputs, tuple):
        call_args = inputs
        call_kwargs = {}
        entry_callable = ours_model
    else:
        call_args = (inputs,)
        call_kwargs = {}
        entry_callable = ours_model

    on_out: Any = None
    captured_ours: dict[str, np.ndarray] = {}
    missing_ours: tuple[str, ...] = ()
    ours_arrays: dict[str, np.ndarray] = {}
    dispatch_witness: G24DispatchWitness | None = None
    run_g24 = (
        impl_entry is not None
        or impl_target is not None
        or reference_model is not None
        or require_code_keys
    )

    @functools.wraps(entry_callable)
    def _ours_capture_call(*a: Any, **kw: Any) -> dict[str, np.ndarray]:
        nonlocal on_out, captured_ours, missing_ours, ours_arrays, dispatch_witness

        def _invoke_with_optional_g24(_model: Any, _inputs: Any) -> Any:
            nonlocal dispatch_witness
            if run_g24:
                out_val, dw = run_with_dispatch_counter(
                    entry_callable,
                    *a,
                    impl_entry=impl_entry,
                    impl_target=impl_target,
                    reference_entry=reference_model,
                    ours_code_key=ours_code_key,
                    reference_code_key=reference_code_key,
                    require_code_keys=require_code_keys,
                    **kw,
                )
                dispatch_witness = dw
                return out_val
            if call_fn is not None:
                return call_fn(*a, **kw)
            if kw:
                return ours_model(**kw)
            return ours_model(*a)

        on_out, captured_ours, missing_ours = _capture_torch_components_detailed(
            ours_model,
            inputs,
            component_modules=component_modules,
            hook_overrides=hook_overrides,
            call_fn=_invoke_with_optional_g24,
        )
        ours_arrays = _assemble_arrays_dict(
            on_out,
            captured_ours if component_modules is not None else {},
            prefix="output",
        )
        return ours_arrays

    with compared_call(
        side="ours",
        frameworks=["torch"],
        rng_strategy=rng_strategy,
        declared_draw_sites=declared_draw_sites,
    ) as cc_ours:
        cc_ours.call(_ours_capture_call, *call_args, **call_kwargs)

    ours_records = enrich_compared_call_records(cc_ours.records, torch_mod=t_mod)
    _apply_explicit_code_key_to_records(ours_records, ours_code_key)

    c_np_res = _evaluate_c_np(
        off_1,
        off_2,
        on_out,
        tolerance=tolerance,
        missing_components=missing_ours,
    )

    # 3. Optional reference_model call + host NumPy dict capture
    ref_arrays: dict[str, np.ndarray] | None = None
    ref_records: list[dict[str, Any]] = []
    if reference_model is not None:
        if call_fn is not None:
            ref_call_args: tuple[Any, ...] = (reference_model, inputs)
            ref_call_kwargs: dict[str, Any] = {}
            ref_entry_callable: Callable[..., Any] = call_fn
        elif isinstance(inputs, Mapping):
            ref_call_args = ()
            ref_call_kwargs = dict(inputs)
            ref_entry_callable = reference_model
        elif isinstance(inputs, tuple):
            ref_call_args = inputs
            ref_call_kwargs = {}
            ref_entry_callable = reference_model
        else:
            ref_call_args = (inputs,)
            ref_call_kwargs = {}
            ref_entry_callable = reference_model

        @functools.wraps(ref_entry_callable)
        def _ref_capture_call(*a: Any, **kw: Any) -> dict[str, np.ndarray]:
            if reference_component_modules is not None:
                ref_out, captured_ref, _ = _capture_torch_components_detailed(
                    reference_model,
                    inputs,
                    component_modules=reference_component_modules,
                    call_fn=(lambda _m, _i: ref_entry_callable(*a, **kw)),
                )
                return _assemble_arrays_dict(ref_out, captured_ref, prefix="output")
            ref_out = ref_entry_callable(*a, **kw)
            return dict(_flatten_leaf_arrays(ref_out, prefix="output"))

        with compared_call(
            side="reference",
            frameworks=["torch"],
            rng_strategy=rng_strategy,
            declared_draw_sites=declared_draw_sites,
        ) as cc_ref:
            ref_arrays = cc_ref.call(_ref_capture_call, *ref_call_args, **ref_call_kwargs)
        ref_records = enrich_compared_call_records(cc_ref.records, torch_mod=t_mod)
        _apply_explicit_code_key_to_records(ref_records, reference_code_key)

    all_calls = [*ours_records, *ref_records]

    # Reconcile G24 code-key distinction with compared_calls code_key records when evaluated
    if dispatch_witness is not None:
        eff_ours_ck = (
            ours_code_key
            if ours_code_key is not None
            else _extract_non_absent_code_key(ours_records)
        )
        eff_ref_ck = (
            reference_code_key
            if reference_code_key is not None
            else _extract_non_absent_code_key(ref_records)
        )
        ck_differ, ck_ok = _evaluate_code_keys(
            eff_ours_ck,
            eff_ref_ck,
            require_code_keys=require_code_keys,
        )
        final_passed = (
            (dispatch_witness.dispatch_count > 0)
            and (not dispatch_witness.delegated_to_reference)
            and ck_ok
        )
        dispatch_witness = G24DispatchWitness(
            dispatch_count=dispatch_witness.dispatch_count,
            raw_entry_calls=dispatch_witness.raw_entry_calls,
            reference_calls_during_ours=dispatch_witness.reference_calls_during_ours,
            delegated_to_reference=dispatch_witness.delegated_to_reference,
            passed=final_passed,
            reason=None if final_passed else "own_path_not_shown",
            declared_impl=dispatch_witness.declared_impl,
            ours_code_key=eff_ours_ck,
            reference_code_key=eff_ref_ck,
            code_keys_differ=ck_differ,
        )

    inp_sha, _ = canonical_output_digests(inputs, prefix="input")
    inp_map = {
        "ours": [inp_sha],
        "reference": [inp_sha] if reference_model is not None else [],
    }

    merged_witnesses: dict[str, Any] = dict(witnesses) if witnesses is not None else {}
    merged_witnesses["c_np"] = c_np_res.to_dict()
    if dispatch_witness is not None:
        merged_witnesses["g24_dispatch"] = dispatch_witness.to_dict()

    return _core_write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays=ours_arrays,
        reference_arrays=ref_arrays,
        input_sha256=inp_map,
        adapter={"name": "bathos.torch", "version": torch_ver},
        compared_calls=all_calls,
        witnesses=merged_witnesses,
        ref_env_blob_sha256=ref_env_blob_sha256,
    )
