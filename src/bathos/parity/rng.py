"""Draw sites, C-RNG0 per side, generator interception, and discovered-generator state diff (WP09a; spec 261123 §3.8).

Implements:
- Draw-site schema handling (``[rng]``, ``[rng.uses.<use_id>]``, ``[rng.<use_id>]``) and
  reference-side recording C-RNG0 verification (``recorded == consumed`` per draw site).
- Our-side C-RNG0 global state verification across Python ``random``, NumPy legacy global RNG,
  and (when loaded in ``sys.modules``) PyTorch CPU + CUDA global RNG states (without initialising
  CUDA prematurely).
- Generator construction interception during monitored/compared calls:
  ``numpy.random.default_rng``, ``numpy.random.Generator``, ``numpy.random.RandomState``,
  ``random.Random``, and (when ``torch`` is loaded) ``torch.Generator`` + ``torch.random.fork_rng``.
- Discovered-generator state diff: traverses generators reachable from the compared function's
  module globals, closure cells, bound ``__self__``, and partial arguments, diffing their states
  before vs after the call.
- Structured ``uncovered_paths`` reporting interception gaps.

CRITICAL: This module NEVER imports ``torch``, ``jax``, or ``xtrax``. ``torch`` is inspected only
when already present in ``sys.modules``.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import json
import random
import sys
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from bathos.errors import RngCheckError
from bathos.parity.schema import RNG_STRATEGIES, RNG_TRANSFORMS

_MAX_DISCOVERY_DEPTH = 5
_MAX_DISCOVERY_NODES = 4096
_SKIPPED_GLOBAL_KEYS: frozenset[str] = frozenset(
    {
        "__builtins__",
        "__loader__",
        "__spec__",
        "__cached__",
        "__file__",
        "__doc__",
        "__name__",
        "__package__",
        "__annotations__",
    }
)


@dataclass(frozen=True)
class DrawSite:
    """Declared RNG draw site (§3.8)."""

    id: str
    distribution: str
    shape: tuple[int, ...]
    dtype: str
    side: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "distribution": self.distribution,
            "shape": list(self.shape),
            "dtype": self.dtype,
        }
        if self.side is not None:
            out["side"] = self.side
        return out


@dataclass(frozen=True)
class SchemeMapping:
    """Mapping from a reference draw site to our draw site with transform (§3.8)."""

    reference_site: str
    our_site: str
    transform: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_site": self.reference_site,
            "our_site": self.our_site,
            "transform": self.transform,
        }


@dataclass(frozen=True)
class RngUseConfig:
    """Resolved RNG declaration for one use or default."""

    strategy: str = "deterministic"
    stream_bundle_sha256: str | None = None
    draw_sites: tuple[DrawSite, ...] = ()
    scheme_mapping: tuple[SchemeMapping, ...] = ()

    @property
    def site_ids(self) -> frozenset[str]:
        return frozenset(s.id for s in self.draw_sites)


@dataclass(frozen=True)
class RngDeclaration:
    """Parsed ``[rng]`` declaration across default and per-use overrides."""

    default: RngUseConfig
    by_use: dict[str, RngUseConfig] = field(default_factory=dict)


def _parse_draw_site(raw: Mapping[str, Any]) -> DrawSite:
    sid = raw.get("id")
    dist = raw.get("distribution")
    shape = raw.get("shape")
    dtype = raw.get("dtype")
    if not isinstance(sid, str) or not sid.strip():
        raise RngCheckError(f"draw_site.id must be a non-empty string, got {sid!r}")
    if not isinstance(dist, str) or not dist.strip():
        raise RngCheckError(f"draw_site.distribution must be a non-empty string, got {dist!r}")
    if not isinstance(shape, Sequence) or isinstance(shape, (str, bytes)) or any(
        isinstance(d, bool) or not isinstance(d, int) or d < 0 for d in shape
    ):
        raise RngCheckError(f"draw_site.shape must be a list of non-negative ints, got {shape!r}")
    if not isinstance(dtype, str) or not dtype.strip():
        raise RngCheckError(f"draw_site.dtype must be a non-empty string, got {dtype!r}")
    side = raw.get("side")
    return DrawSite(
        id=sid.strip(),
        distribution=dist.strip(),
        shape=tuple(int(d) for d in shape),
        dtype=dtype.strip(),
        side=str(side).strip() if isinstance(side, str) and side.strip() else None,
    )


def _parse_rng_entry(entry: Mapping[str, Any]) -> RngUseConfig:
    strat = str(entry.get("strategy", "deterministic"))
    if strat not in RNG_STRATEGIES:
        raise RngCheckError(f"invalid rng strategy {strat!r}; expected one of {sorted(RNG_STRATEGIES)}")
    raw_sites = entry.get("draw_sites") or ()
    sites = tuple(_parse_draw_site(s) for s in raw_sites)
    seen: set[str] = set()
    for s in sites:
        if s.id in seen:
            raise RngCheckError(f"duplicate draw_site id {s.id!r}")
        seen.add(s.id)
    raw_maps = entry.get("scheme_mapping") or ()
    mappings: list[SchemeMapping] = []
    for mp in raw_maps:
        tf = str(mp.get("transform", ""))
        if tf not in RNG_TRANSFORMS:
            raise RngCheckError(f"invalid rng transform {tf!r}; expected one of {sorted(RNG_TRANSFORMS)}")
        mappings.append(
            SchemeMapping(
                reference_site=str(mp["reference_site"]),
                our_site=str(mp["our_site"]),
                transform=tf,
            )
        )
    sbs = entry.get("stream_bundle_sha256")
    return RngUseConfig(
        strategy=strat,
        stream_bundle_sha256=str(sbs) if isinstance(sbs, str) and sbs.strip() else None,
        draw_sites=sites,
        scheme_mapping=tuple(mappings),
    )


def parse_rng_declaration(declaration: Mapping[str, Any]) -> RngDeclaration:
    """Parse ``[rng]`` from a parity declaration (defaulting to ``deterministic`` when absent)."""
    rng = declaration.get("rng")
    if not isinstance(rng, Mapping):
        return RngDeclaration(default=RngUseConfig(strategy="deterministic"))
    default_cfg = _parse_rng_entry(rng) if "strategy" in rng else RngUseConfig(strategy="deterministic")
    by_use: dict[str, RngUseConfig] = {}
    uses_tbl = rng.get("uses")
    if isinstance(uses_tbl, Mapping):
        for uid, entry in uses_tbl.items():
            if isinstance(entry, Mapping):
                by_use[str(uid)] = _parse_rng_entry(entry)
    reserved = {"strategy", "draw_sites", "scheme_mapping", "stream_bundle_sha256", "uses"}
    for key, val in rng.items():
        if key not in reserved and isinstance(val, Mapping):
            by_use[str(key)] = _parse_rng_entry(val)
    return RngDeclaration(default=default_cfg, by_use=by_use)


def resolve_rng_for_use(declaration: Mapping[str, Any], use_id: str) -> RngUseConfig:
    """Resolve the effective :class:`RngUseConfig` for *use_id*."""
    parsed = parse_rng_declaration(declaration)
    return parsed.by_use.get(use_id, parsed.default)


@dataclass(frozen=True)
class RngViolation:
    """One C-RNG0, interception, discovered-generator, or stream-count violation."""

    code: str
    detail: str
    site_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.site_id is not None:
            out["site_id"] = self.site_id
        return out


@dataclass(frozen=True)
class RngCheckResult:
    """Full WP09a verification report for a call or reference recording run."""

    strategy: str
    passed: bool
    c_rng0_passed: bool
    violations: tuple[RngViolation, ...]
    intercepted_constructions: tuple[dict[str, Any], ...]
    discovered_generators: tuple[dict[str, Any], ...]
    uncovered_paths: tuple[dict[str, str], ...]
    site_counts: dict[str, dict[str, int]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "passed": self.passed,
            "c_rng0_passed": self.c_rng0_passed,
            "violations": [v.to_dict() for v in self.violations],
            "intercepted_constructions": list(self.intercepted_constructions),
            "discovered_generators": list(self.discovered_generators),
            "uncovered_paths": list(self.uncovered_paths),
            "site_counts": dict(self.site_counts),
        }


class DrawSiteTracker:
    """Runtime draw-site tracker for reference recording runs (C-RNG0: recorded == consumed per site)."""

    def __init__(self, draw_sites: Sequence[DrawSite | Mapping[str, Any]] = ()) -> None:
        self._sites: dict[str, DrawSite] = {}
        for item in draw_sites:
            site = item if isinstance(item, DrawSite) else _parse_draw_site(item)
            if site.id in self._sites:
                raise RngCheckError(f"duplicate draw_site id {site.id!r}")
            self._sites[site.id] = site
        self._recorded: dict[str, int] = {sid: 0 for sid in self._sites}
        self._consumed: dict[str, int] = {sid: 0 for sid in self._sites}
        self._outside_draws: list[str] = []

    def _require_site(self, site_id: str) -> DrawSite:
        if site_id not in self._sites:
            raise RngCheckError(f"draw at undeclared draw site {site_id!r}")
        return self._sites[site_id]

    def record_draw(
        self,
        site_id: str,
        *,
        shape: Sequence[int] | None = None,
        dtype: str | None = None,
    ) -> None:
        site = self._require_site(site_id)
        if shape is not None and tuple(int(d) for d in shape) != site.shape:
            raise RngCheckError(
                f"draw_site {site_id!r} recorded shape {tuple(shape)} does not match declared {site.shape}"
            )
        if dtype is not None and str(dtype) != site.dtype:
            raise RngCheckError(
                f"draw_site {site_id!r} recorded dtype {dtype!r} does not match declared {site.dtype!r}"
            )
        self._recorded[site_id] += 1

    def consume_draw(
        self,
        site_id: str,
        *,
        shape: Sequence[int] | None = None,
        dtype: str | None = None,
    ) -> None:
        site = self._require_site(site_id)
        if shape is not None and tuple(int(d) for d in shape) != site.shape:
            raise RngCheckError(
                f"draw_site {site_id!r} consumed shape {tuple(shape)} does not match declared {site.shape}"
            )
        if dtype is not None and str(dtype) != site.dtype:
            raise RngCheckError(
                f"draw_site {site_id!r} consumed dtype {dtype!r} does not match declared {site.dtype!r}"
            )
        self._consumed[site_id] += 1

    def note_outside_site_advance(self, detail: str) -> None:
        self._outside_draws.append(detail)

    def verify_reference_recording(self) -> RngCheckResult:
        """Verify C-RNG0 for a reference recording run: recorded == consumed per site, no outside advances."""
        violations: list[RngViolation] = []
        counts: dict[str, dict[str, int]] = {}
        for sid in sorted(self._sites):
            rec = self._recorded[sid]
            cons = self._consumed[sid]
            counts[sid] = {"recorded": rec, "consumed": cons}
            if cons < rec:
                violations.append(
                    RngViolation(
                        code="STREAM_UNUSED",
                        site_id=sid,
                        detail=f"draw_site {sid!r} recorded {rec} draw(s) but consumed only {cons}",
                    )
                )
            elif cons > rec:
                violations.append(
                    RngViolation(
                        code="STREAM_EXHAUSTED",
                        site_id=sid,
                        detail=f"draw_site {sid!r} consumed {cons} draw(s) exceeding {rec} recorded",
                    )
                )
        for detail in self._outside_draws:
            violations.append(
                RngViolation(
                    code="outside_draw_site_advance",
                    detail=detail,
                )
            )
        passed = not violations
        return RngCheckResult(
            strategy="injected_stream",
            passed=passed,
            c_rng0_passed=passed,
            violations=tuple(violations),
            intercepted_constructions=(),
            discovered_generators=(),
            uncovered_paths=tuple(collect_uncovered_paths()),
            site_counts=counts,
        )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_python_random_state(state: Any) -> str:
    return _sha256_bytes(repr(state).encode("utf-8"))


def _hash_np_legacy_state(state: Any) -> str:
    name, keys, pos, has_gauss, cached_gaussian = state
    raw_keys = keys.tobytes() if hasattr(keys, "tobytes") else repr(keys).encode("utf-8")
    meta = json.dumps([str(name), int(pos), int(has_gauss), float(cached_gaussian)], separators=(",", ":"))
    return _sha256_bytes(meta.encode("utf-8") + b"|" + raw_keys)


def _hash_np_generator_state(gen: Any) -> str:
    return _sha256_bytes(json.dumps(gen.bit_generator.state, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _tensor_bytes(tensor: Any) -> bytes:
    cpu_t = tensor.cpu() if hasattr(tensor, "cpu") else tensor
    if hasattr(cpu_t, "numpy"):
        return bytes(cpu_t.numpy().tobytes())
    if hasattr(cpu_t, "tolist"):
        return json.dumps(cpu_t.tolist(), separators=(",", ":")).encode("utf-8")
    return repr(cpu_t).encode("utf-8")


def _torch_mod() -> types.ModuleType | None:
    mod = sys.modules.get("torch")
    return mod if isinstance(mod, types.ModuleType) else None


def _numpy_mod() -> types.ModuleType | None:
    if "numpy" in sys.modules:
        mod = sys.modules["numpy"]
        return mod if isinstance(mod, types.ModuleType) else None
    try:
        import numpy as _np

        return _np
    except ImportError:
        return None


def _snapshot_global_states() -> dict[str, Any]:
    snap: dict[str, Any] = {
        "python_random": _hash_python_random_state(random.getstate()),
    }
    np_mod = _numpy_mod()
    if np_mod is not None and hasattr(np_mod, "random"):
        try:
            snap["numpy_legacy"] = _hash_np_legacy_state(np_mod.random.get_state(legacy=True))
        except TypeError:
            snap["numpy_legacy"] = _hash_np_legacy_state(np_mod.random.get_state())

    torch_mod = _torch_mod()
    if torch_mod is not None:
        get_state = getattr(torch_mod, "get_rng_state", None)
        if callable(get_state):
            with contextlib.suppress(Exception):
                snap["torch_cpu"] = _sha256_bytes(_tensor_bytes(get_state()))
        cuda = getattr(torch_mod, "cuda", None)
        if cuda is not None:
            is_avail = getattr(cuda, "is_available", None)
            is_init = getattr(cuda, "is_initialized", None)
            get_all = getattr(cuda, "get_rng_state_all", None)
            avail = bool(is_avail()) if callable(is_avail) else False
            init = bool(is_init()) if callable(is_init) else False
            snap["torch_cuda_available"] = avail
            snap["torch_cuda_initialized"] = init
            if avail and init and callable(get_all):
                with contextlib.suppress(Exception):
                    states = [_sha256_bytes(_tensor_bytes(s)) for s in get_all()]
                    snap["torch_cuda"] = tuple(states)
    return snap


def collect_uncovered_paths() -> list[dict[str, str]]:
    """Return structured ``uncovered_paths`` describing RNG paths outside interception (§3.8)."""
    paths: list[dict[str, str]] = [
        {"path": "os.urandom", "framework": "os", "reason": "os_entropy_not_intercepted"},
        {"path": "secrets", "framework": "stdlib", "reason": "secrets_module_not_intercepted"},
        {
            "path": "foreign_runtimes",
            "framework": "ctypes/cffi/external",
            "reason": "native_rng_not_intercepted",
        },
    ]
    torch_mod = _torch_mod()
    if torch_mod is None:
        paths.append({"path": "torch.random", "framework": "torch", "reason": "torch_not_loaded"})
    else:
        cuda = getattr(torch_mod, "cuda", None)
        is_avail = getattr(cuda, "is_available", None) if cuda is not None else None
        if not (callable(is_avail) and is_avail()):
            paths.append({"path": "torch.cuda", "framework": "torch", "reason": "cuda_unavailable"})
        else:
            paths.append(
                {
                    "path": "torch.cuda.explicit_generator_state_diff",
                    "framework": "torch",
                    "reason": "excluded_from_global_cuda_state_relies_on_interception_or_discovery",
                }
            )
    if "jax" in sys.modules:
        paths.append(
            {
                "path": "jax.random",
                "framework": "jax",
                "reason": "jax_keys_not_global_state_requires_jaxpr_scan",
            }
        )
    return paths


@dataclass
class _DiscoveredGen:
    obj_id: int
    kind: str
    path: str
    obj: Any
    before_hash: str


def _generator_kind_and_hash(obj: Any, *, np_mod: types.ModuleType | None, torch_mod: types.ModuleType | None) -> tuple[str, str] | None:
    global_py_inst = getattr(random, "_inst", None)
    if isinstance(obj, random.Random) and obj is not global_py_inst:
        return "random.Random", _hash_python_random_state(obj.getstate())

    if np_mod is not None and hasattr(np_mod, "random"):
        gen_cls = getattr(np_mod.random, "Generator", None)
        if isinstance(gen_cls, type) and isinstance(obj, gen_cls):
            return "numpy.random.Generator", _hash_np_generator_state(obj)
        rs_cls = getattr(np_mod.random, "RandomState", None)
        global_np_inst = getattr(getattr(np_mod.random, "mtrand", None), "_rand", None)
        if isinstance(rs_cls, type) and isinstance(obj, rs_cls) and obj is not global_np_inst:
            try:
                return "numpy.random.RandomState", _hash_np_legacy_state(obj.get_state(legacy=True))
            except TypeError:
                return "numpy.random.RandomState", _hash_np_legacy_state(obj.get_state())

    if torch_mod is not None:
        t_gen_cls = getattr(torch_mod, "Generator", None)
        if isinstance(t_gen_cls, type) and isinstance(obj, t_gen_cls) and hasattr(obj, "get_state"):
            with contextlib.suppress(Exception):
                return "torch.Generator", _sha256_bytes(_tensor_bytes(obj.get_state()))
    return None


def _unwrap_roots(fn: Any) -> list[tuple[str, Any]]:
    direct_roots: list[tuple[str, Any]] = []
    global_roots: list[tuple[str, Any]] = []
    cur = fn
    seen_fn: set[int] = set()
    for step in range(32):
        if cur is None or id(cur) in seen_fn:
            break
        seen_fn.add(id(cur))
        g = getattr(cur, "__globals__", None)
        if isinstance(g, dict):
            global_roots.append((f"globals@{step}", g))
        closure = getattr(cur, "__closure__", None)
        if closure:
            for idx, cell in enumerate(closure):
                with contextlib.suppress(ValueError):
                    direct_roots.append((f"closure[{idx}]@{step}", cell.cell_contents))
        if isinstance(cur, functools.partial):
            direct_roots.append((f"partial.args@{step}", cur.args))
            direct_roots.append((f"partial.keywords@{step}", cur.keywords))
            cur = cur.func
            continue
        if inspect.ismethod(cur):
            direct_roots.append((f"method.__self__@{step}", cur.__self__))
            cur = cur.__func__
            continue
        wrapped = getattr(cur, "__wrapped__", None)
        if wrapped is not None:
            cur = wrapped
            continue
        break
    return direct_roots + global_roots


def _discover_generators(fn: Any) -> list[_DiscoveredGen]:
    """Find generator instances reachable from *fn*'s globals, closure cells, and bound targets."""
    if fn is None:
        return []
    np_mod = _numpy_mod()
    torch_mod = _torch_mod()
    found: list[_DiscoveredGen] = []
    seen_ids: set[int] = set()
    visited_containers: set[int] = set()
    nodes_visited = 0

    def _walk(obj: Any, path: str, depth: int) -> None:
        nonlocal nodes_visited
        if nodes_visited >= _MAX_DISCOVERY_NODES or depth > _MAX_DISCOVERY_DEPTH or obj is None:
            return
        nodes_visited += 1
        oid = id(obj)

        info = _generator_kind_and_hash(obj, np_mod=np_mod, torch_mod=torch_mod)
        if info is not None:
            if oid not in seen_ids:
                seen_ids.add(oid)
                found.append(_DiscoveredGen(obj_id=oid, kind=info[0], path=path, obj=obj, before_hash=info[1]))
            return

        if isinstance(obj, (str, bytes, bytearray, int, float, bool, complex, types.ModuleType, type)):
            return
        if oid in visited_containers:
            return
        visited_containers.add(oid)

        if isinstance(obj, Mapping):
            for k, v in list(obj.items()):
                if isinstance(k, str) and (
                    k in {"__builtins__", "__loader__", "__spec__"}
                    or (depth == 0 and path.startswith("globals@") and k in _SKIPPED_GLOBAL_KEYS)
                ):
                    continue
                _walk(v, f"{path}[{k!r}]", depth + 1)
        elif isinstance(obj, (list, tuple, set, frozenset)):
            for idx, item in enumerate(list(obj)):
                _walk(item, f"{path}[{idx}]", depth + 1)
        elif hasattr(obj, "__dict__") and not inspect.isroutine(obj):
            with contextlib.suppress(Exception):
                obj_dict = vars(obj)
                if isinstance(obj_dict, Mapping):
                    for k, v in list(obj_dict.items()):
                        _walk(v, f"{path}.{k}", depth + 1)

    for root_name, root_val in _unwrap_roots(fn):
        _walk(root_val, root_name, 0)
    return found


def _collect_callable_bindings(fn: Any) -> tuple[list[dict[str, Any]], list[Any]]:
    """Collect globals dicts and closure cells from *fn* (unwrapping partials/methods/wrappers)."""
    globals_list: list[dict[str, Any]] = []
    cells_list: list[Any] = []
    seen_globals: set[int] = set()
    seen_cells: set[int] = set()
    cur = fn
    seen_fn: set[int] = set()
    for _ in range(32):
        if cur is None or id(cur) in seen_fn:
            break
        seen_fn.add(id(cur))
        g = getattr(cur, "__globals__", None)
        if isinstance(g, dict) and id(g) not in seen_globals:
            seen_globals.add(id(g))
            globals_list.append(g)
        closure = getattr(cur, "__closure__", None)
        if closure:
            for cell in closure:
                if id(cell) not in seen_cells:
                    seen_cells.add(id(cell))
                    cells_list.append(cell)
        if isinstance(cur, functools.partial):
            cur = cur.func
        elif inspect.ismethod(cur):
            cur = cur.__func__
        elif hasattr(cur, "__wrapped__"):
            cur = cur.__wrapped__
        else:
            break
    return globals_list, cells_list


@contextmanager
def _intercept_generators(
    fn: Any,
    events: list[dict[str, Any]],
) -> Iterator[None]:
    """Intercept generator constructions & ``fork_rng`` across module attrs, globals, and closures."""
    restores: list[Callable[[], None]] = []
    target_map: dict[int, tuple[str, Any]] = {}

    def _record(kind: str, detail: str) -> None:
        events.append({"kind": kind, "detail": detail})

    # 1. random.Random.__init__ (catches random.Random(...) and imported Random(...))
    orig_py_init = random.Random.__init__

    def _wrapped_py_init(self: Any, *args: Any, **kwargs: Any) -> Any:
        _record("random.Random", f"constructed {type(self).__qualname__}")
        return orig_py_init(self, *args, **kwargs)

    random.Random.__init__ = _wrapped_py_init  # type: ignore[method-assign]
    restores.append(lambda: setattr(random.Random, "__init__", orig_py_init))

    # 2. NumPy default_rng, Generator, RandomState
    np_mod = _numpy_mod()
    if np_mod is not None and hasattr(np_mod, "random"):
        npr = np_mod.random
        np_gen_mod = getattr(npr, "_generator", None)

        orig_default_rng = getattr(npr, "default_rng", None)
        if callable(orig_default_rng):
            def _wrapped_default_rng(*args: Any, **kwargs: Any) -> Any:
                _record("numpy.random.default_rng", "constructed via numpy.random.default_rng")
                return orig_default_rng(*args, **kwargs)

            npr.default_rng = _wrapped_default_rng
            restores.append(lambda: setattr(npr, "default_rng", orig_default_rng))
            target_map[id(orig_default_rng)] = ("numpy.random.default_rng", _wrapped_default_rng)
            if np_gen_mod is not None and getattr(np_gen_mod, "default_rng", None) is orig_default_rng:
                np_gen_mod.default_rng = _wrapped_default_rng
                restores.append(lambda: setattr(np_gen_mod, "default_rng", orig_default_rng))

        orig_generator = getattr(npr, "Generator", None)
        if isinstance(orig_generator, type):
            class _GenMeta(type):
                def __instancecheck__(cls, instance: Any) -> bool:
                    return isinstance(instance, orig_generator)

            class _InterceptedNpGenerator(orig_generator, metaclass=_GenMeta):  # type: ignore[valid-type, misc]
                def __new__(cls, *args: Any, **kwargs: Any) -> Any:
                    _record("numpy.random.Generator", "constructed via numpy.random.Generator")
                    return orig_generator(*args, **kwargs)

            npr.Generator = _InterceptedNpGenerator
            restores.append(lambda: setattr(npr, "Generator", orig_generator))
            target_map[id(orig_generator)] = ("numpy.random.Generator", _InterceptedNpGenerator)
            if np_gen_mod is not None and getattr(np_gen_mod, "Generator", None) is orig_generator:
                np_gen_mod.Generator = _InterceptedNpGenerator
                restores.append(lambda: setattr(np_gen_mod, "Generator", orig_generator))

        orig_rs = getattr(npr, "RandomState", None)
        if isinstance(orig_rs, type):
            class _RsMeta(type):
                def __instancecheck__(cls, instance: Any) -> bool:
                    return isinstance(instance, orig_rs)

            class _InterceptedNpRandomState(orig_rs, metaclass=_RsMeta):  # type: ignore[valid-type, misc]
                def __new__(cls, *args: Any, **kwargs: Any) -> Any:
                    _record("numpy.random.RandomState", "constructed via numpy.random.RandomState")
                    return orig_rs(*args, **kwargs)

            npr.RandomState = _InterceptedNpRandomState
            restores.append(lambda: setattr(npr, "RandomState", orig_rs))
            target_map[id(orig_rs)] = ("numpy.random.RandomState", _InterceptedNpRandomState)

    # 3. PyTorch Generator and fork_rng (when torch is already loaded)
    torch_mod = _torch_mod()
    if torch_mod is not None:
        orig_t_gen = getattr(torch_mod, "Generator", None)
        if isinstance(orig_t_gen, type):
            try:
                class _TGenMeta(type):
                    def __instancecheck__(cls, instance: Any) -> bool:
                        return isinstance(instance, orig_t_gen)

                class _InterceptedTorchGenerator(orig_t_gen, metaclass=_TGenMeta):  # type: ignore[valid-type, misc]
                    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
                        _record("torch.Generator", "constructed via torch.Generator")
                        return orig_t_gen(*args, **kwargs)

                t_gen_wrapper: Any = _InterceptedTorchGenerator
            except TypeError:
                def _wrapped_t_gen(*args: Any, **kwargs: Any) -> Any:
                    _record("torch.Generator", "constructed via torch.Generator")
                    return orig_t_gen(*args, **kwargs)

                t_gen_wrapper = _wrapped_t_gen

            setattr(torch_mod, "Generator", t_gen_wrapper)
            restores.append(lambda: setattr(torch_mod, "Generator", orig_t_gen))
            target_map[id(orig_t_gen)] = ("torch.Generator", t_gen_wrapper)

        t_random = getattr(torch_mod, "random", None)
        orig_fork = getattr(t_random, "fork_rng", None) if t_random is not None else None
        if callable(orig_fork) and t_random is not None:
            @functools.wraps(orig_fork)
            def _wrapped_fork_rng(*args: Any, **kwargs: Any) -> Any:
                _record("torch.random.fork_rng", "invoked torch.random.fork_rng")
                return orig_fork(*args, **kwargs)

            t_random.fork_rng = _wrapped_fork_rng
            restores.append(lambda: setattr(t_random, "fork_rng", orig_fork))
            target_map[id(orig_fork)] = ("torch.random.fork_rng", _wrapped_fork_rng)
            if getattr(torch_mod, "fork_rng", None) is orig_fork:
                setattr(torch_mod, "fork_rng", _wrapped_fork_rng)
                restores.append(lambda: setattr(torch_mod, "fork_rng", orig_fork))

    # 4. Also patch any direct `from ... import default_rng / Generator / fork_rng` bindings on fn
    if fn is not None and target_map:
        globals_list, cells_list = _collect_callable_bindings(fn)
        for g in globals_list:
            for k, val in list(g.items()):
                hit = target_map.get(id(val))
                if hit is not None:
                    old_val = val
                    g[k] = hit[1]
                    restores.append(lambda gd=g, key=k, ov=old_val: gd.__setitem__(key, ov))
        for cell in cells_list:
            with contextlib.suppress(ValueError):
                cval = cell.cell_contents
                hit = target_map.get(id(cval))
                if hit is not None:
                    old_val = cval
                    cell.cell_contents = hit[1]
                    restores.append(lambda c=cell, ov=old_val: setattr(c, "cell_contents", ov))

    try:
        yield
    finally:
        for restore in reversed(restores):
            with contextlib.suppress(Exception):
                restore()


class RngMonitorSession:
    """Handle yielded by :func:`rng_monitor` containing the final :attr:`result` after exit."""

    def __init__(self, strategy: str) -> None:
        self.strategy = strategy
        self.result: RngCheckResult | None = None


@contextmanager
def rng_monitor(
    fn: Any = None,
    *,
    strategy: str = "deterministic",
    declared_sites: Sequence[DrawSite | Mapping[str, Any]] = (),
) -> Iterator[RngMonitorSession]:
    """Monitor global RNG state, generator construction, and discovered-generator state across a call."""
    if strategy not in RNG_STRATEGIES:
        raise RngCheckError(f"invalid rng strategy {strategy!r}")

    session = RngMonitorSession(strategy)
    if strategy != "deterministic":
        # Non-deterministic strategies are governed by DrawSiteTracker / stream injection (WP09b/WP08).
        session.result = RngCheckResult(
            strategy=strategy,
            passed=True,
            c_rng0_passed=True,
            violations=(),
            intercepted_constructions=(),
            discovered_generators=(),
            uncovered_paths=tuple(collect_uncovered_paths()),
        )
        yield session
        return

    _ = declared_sites  # reserved for deterministic exception sites if declared
    np_mod = _numpy_mod()
    torch_mod = _torch_mod()

    before_global = _snapshot_global_states()
    discovered_before = _discover_generators(fn)
    intercepted: list[dict[str, Any]] = []

    try:
        with _intercept_generators(fn, intercepted):
            yield session
    finally:
        after_global = _snapshot_global_states()
        violations: list[RngViolation] = []
        c_rng0_ok = True

        for key, label in (
            ("python_random", "Python random global RNG state changed during deterministic call"),
            ("numpy_legacy", "NumPy legacy global RNG state changed during deterministic call"),
            ("torch_cpu", "PyTorch CPU global RNG state changed during deterministic call"),
        ):
            if key in before_global and key in after_global and before_global[key] != after_global[key]:
                c_rng0_ok = False
                violations.append(RngViolation(code=f"global_state_changed:{key}", detail=label))

        # CUDA global RNG state check (including initialization transition during call)
        cuda_init_before = bool(before_global.get("torch_cuda_initialized", False))
        cuda_init_after = bool(after_global.get("torch_cuda_initialized", False))
        if cuda_init_before and "torch_cuda" in before_global and "torch_cuda" in after_global:
            if before_global["torch_cuda"] != after_global["torch_cuda"]:
                c_rng0_ok = False
                violations.append(
                    RngViolation(
                        code="global_state_changed:torch_cuda",
                        detail="PyTorch CUDA global RNG state changed during deterministic call",
                    )
                )
        elif not cuda_init_before and cuda_init_after:
            c_rng0_ok = False
            violations.append(
                RngViolation(
                    code="global_state_changed:torch_cuda_initialized",
                    detail="CUDA was initialised during a deterministic call",
                )
            )

        for ev in intercepted:
            violations.append(
                RngViolation(
                    code=f"intercepted_construction:{ev['kind']}",
                    detail=str(ev["detail"]),
                )
            )

        discovered_summaries: list[dict[str, Any]] = []
        for dg in discovered_before:
            after_info = _generator_kind_and_hash(dg.obj, np_mod=np_mod, torch_mod=torch_mod)
            after_hash = after_info[1] if after_info is not None else dg.before_hash
            changed = after_hash != dg.before_hash
            discovered_summaries.append(
                {
                    "kind": dg.kind,
                    "path": dg.path,
                    "changed": changed,
                }
            )
            if changed:
                violations.append(
                    RngViolation(
                        code="discovered_generator_state_changed",
                        detail=f"pre-built {dg.kind} reachable at {dg.path} changed state during call",
                    )
                )

        session.result = RngCheckResult(
            strategy=strategy,
            passed=not violations,
            c_rng0_passed=c_rng0_ok,
            violations=tuple(violations),
            intercepted_constructions=tuple(intercepted),
            discovered_generators=tuple(discovered_summaries),
            uncovered_paths=tuple(collect_uncovered_paths()),
        )


def monitor_rng_call(
    fn: Callable[..., Any],
    *args: Any,
    strategy: str = "deterministic",
    declared_sites: Sequence[DrawSite | Mapping[str, Any]] = (),
    **kwargs: Any,
) -> tuple[Any, RngCheckResult]:
    """Invoke *fn(*args, **kwargs)* under :func:`rng_monitor` and return ``(output, RngCheckResult)``."""
    with rng_monitor(fn, strategy=strategy, declared_sites=declared_sites) as session:
        output = fn(*args, **kwargs)
    assert session.result is not None
    return output, session.result
