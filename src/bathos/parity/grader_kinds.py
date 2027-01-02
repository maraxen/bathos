"""WP05c grading primitives: A102 Clopper-Pearson, G10/G11/G12/G23/G25, corpus & precision amplification."""

from __future__ import annotations

import ast
import base64
import contextlib
import csv
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

from bathos.parity.compared_call import _array_digest, digest_value
from bathos.parity.control_choice import control_stem
from bathos.parity.grader_env import _FLOAT_EPS, _normalize_friendly_dtype
from bathos.parity.judgement import (
    JudgementActor,
    JudgementError,
    independence_problem,
    load_judgement,
    parse_actor,
)
from bathos.parity.metrics import (
    AssociationComparisonResult,
    DistributionalComparisonResult,
    ParityMetricError,
    compare_association,
    compare_bitwise,
    compare_ci_within_margin,
    compare_distributional,
    compare_kendall,
    compare_pearson,
    compare_spearman,
    compare_tost,
    compare_within_tolerance,
)
from bathos.parity.nc_checks import (
    ACTOR_NOT_INDEPENDENT,
    CALLS_MISMATCH,
    CRASHED,
    DEFECT_OUTSIDE,
    DID_NOT_FAIL,
    EXPECT_CELLS_HINT,
    NO_CALLS,
    NO_CONTROL,
    PER_INPUT_REFUSED,
    RUN_NOT_FINISHED,
    UNREADABLE,
    SealedReference,
    calls_problem,
    per_input_calls_problem,
    problem,
    record_hint,
    stamp_problem,
    unbroken_problem,
)
from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    STRING_DTYPE,
    RawArray,
    StringArray,
    decode_npz,
    encode_npz,
)
from bathos.parity.raised_calls import is_listed_rejection, listed_rejections
from bathos.parity.run_order import basis_started_first
from bathos.parity.schema import (
    CORRELATION_RANK_METRICS,
    DATA_TIER_RANK,
    PARITY_KINDS_ORDER,
    ParityValidationError,
    ValidationIssue,
    is_sha256_hex,
    normalize_repo_url,
    parse_decision_function_spec,
    parse_use_metric_spec,
)
from bathos.parity.sealed_dump import (
    SealedDumpError,
    compute_sealed_dump_floor,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    atomic_write_json,
    validate_safe_store_segment,
)

_NON_FLOAT_FRIENDLY = frozenset(
    {
        "str.utf8",
        "string",
        "bool",
        "int",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "complex64",
        "complex128",
    }
)
_COMPLEX_FRIENDLY = frozenset({"complex64", "complex128"})
_EXACT_ONLY_KINDS = frozenset({"bitwise", "behavioural"})
_CORRELATION_METRIC_ALIASES = frozenset(CORRELATION_RANK_METRICS) | frozenset(
    {"compare_pearson", "compare_spearman", "compare_kendall", "compare_association"}
)
_DEFAULT_FLOOR_MULTIPLE = 4.0
_PLUGIN_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "SYSTEMROOT",
)

_METRIC_ALLOWED_STDLIB = frozenset(
    {
        "__future__",
        "array",
        "bisect",
        "cmath",
        "collections",
        "copy",
        "dataclasses",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "heapq",
        "itertools",
        "json",
        "math",
        "numbers",
        "re",
        "statistics",
        "struct",
        "typing",
    }
)
_METRIC_BANNED_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "open",
        "getattr",
        "setattr",
        "delattr",
        "vars",
        "globals",
        "locals",
        "dir",
        "type",
        "object",
        "memoryview",
        "breakpoint",
        "input",
        "attrgetter",
        "methodcaller",
        "itemgetter",
    }
)
_METRIC_BANNED_ATTR_PREFIXES = ("f_", "tb_", "gi_", "cr_", "ag_", "co_")
_METRIC_BANNED_ATTR_EXACT = frozenset({"format", "format_map"})

_PLUGIN_CHILD_CODE = r"""
import ast
import base64
import builtins
import csv
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.metadata
import importlib.util
import inspect
import io
import json
import os
import random
import resource
import sys
from pathlib import Path
import numpy as np
import numpy.fft  # noqa: F401
import numpy.linalg  # noqa: F401
import numpy.ma  # noqa: F401
import numpy.matrixlib  # noqa: F401
import numpy.polynomial  # noqa: F401
import numpy.random  # noqa: F401
from bathos.parity.npy_stdlib import RawArray, decode_npz

_ALLOWED_STDLIB = frozenset({
    "__future__", "array", "bisect", "cmath", "collections", "copy",
    "dataclasses", "decimal", "enum", "fractions", "functools", "heapq",
    "itertools", "json", "math", "numbers", "re",
    "statistics", "struct", "typing",
})
_BANNED_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "open", "getattr", "setattr",
    "delattr", "vars", "globals", "locals", "dir", "type", "object",
    "memoryview", "breakpoint", "input", "attrgetter", "methodcaller", "itemgetter",
})
_BANNED_PREFIXES = ("f_", "tb_", "gi_", "cr_", "ag_", "co_")
_BANNED_ATTRS = frozenset({"format", "format_map"})
_BLOCKED_AUDIT_EXACT = frozenset({
    "open", "exec", "compile",
    "os.open", "os.scandir", "os.listdir", "os.stat", "os.lstat",
    "os.system", "os.popen", "os.fork", "os.posix_spawn",
    "os.mkdir", "os.rmdir", "os.unlink", "os.remove", "os.rename",
    "os.replace", "os.chmod", "os.chown", "os.symlink", "os.link", "os.exec",
    "sys._getframe", "sys.addaudithook", "sys.settrace", "sys.setprofile",
})
_BLOCKED_AUDIT_PREFIXES = (
    "os.", "shutil.", "socket.", "urllib.", "http.", "ftplib.", "subprocess.", "ctypes.", "importlib.",
)

def _fail(code, msg, exit_code=4):
    print(json.dumps({"error_code": code, "error": msg}))
    sys.exit(exit_code)

def _check_ast(src, requires_scipy):
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        _fail("G12_PLUGIN_UNSAFE_AST", f"metric syntax error: {exc}", 4)
    allowed_roots = _ALLOWED_STDLIB | {"numpy"} | ({"scipy"} if requires_scipy else set())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in allowed_roots:
                    _fail("G12_PLUGIN_DISALLOWED_IMPORT", f"disallowed import {alias.name!r}", 4)
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module:
                _fail("G12_PLUGIN_DISALLOWED_IMPORT", "relative imports are forbidden in metrics", 4)
            root = node.module.split(".", 1)[0]
            if root not in allowed_roots:
                _fail("G12_PLUGIN_DISALLOWED_IMPORT", f"disallowed import from {node.module!r}", 4)
        elif isinstance(node, ast.Attribute):
            if (node.attr.startswith("__") and node.attr.endswith("__")) or node.attr.startswith(_BANNED_PREFIXES) or node.attr in _BANNED_ATTRS:
                _fail("G12_PLUGIN_UNSAFE_AST", f"disallowed attribute access '.{node.attr}'", 4)
        elif isinstance(node, ast.Name):
            if node.id in _BANNED_NAMES or (node.id.startswith("__") and node.id.endswith("__")):
                _fail("G12_PLUGIN_UNSAFE_AST", f"disallowed identifier {node.id!r}", 4)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__") and node.name.endswith("__"):
                _fail("G12_PLUGIN_UNSAFE_AST", f"disallowed dunder definition {node.name!r}", 4)
        elif isinstance(node, ast.arg):
            if node.arg.startswith("__") and node.arg.endswith("__"):
                _fail("G12_PLUGIN_UNSAFE_AST", f"disallowed dunder argument {node.arg!r}", 4)
        elif isinstance(node, ast.JoinedStr):
            for fv in node.values:
                if isinstance(fv, ast.FormattedValue) and fv.format_spec is not None:
                    for sub in ast.walk(fv.format_spec):
                        if isinstance(sub, (ast.Attribute, ast.Subscript)):
                            _fail("G12_PLUGIN_UNSAFE_AST", "attribute/subscript in f-string format_spec is forbidden", 4)

def _to_obj(v):
    if isinstance(v, RawArray):
        arr = np.frombuffer(v.data, dtype=np.dtype(v.dtype).newbyteorder("<")).reshape(v.shape).copy()
        arr.setflags(write=False)
        return arr
    return v

def _parse_record_hashes(dist):
    out = {}
    try:
        rec_txt = dist.read_text("RECORD")
    except Exception:
        rec_txt = None
    if not rec_txt:
        return out
    dist_root = Path(dist.locate_file("")).resolve()
    for row in csv.reader(io.StringIO(rec_txt)):
        if len(row) >= 2 and row[1].startswith("sha256="):
            try:
                p = (dist_root / row[0]).resolve()
            except Exception:
                continue
            out[p] = row[1][len("sha256="):].rstrip("=")
    return out

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
source_kind = payload.get("source_kind", "entry_point")
requires_scipy = bool(payload.get("requires_scipy", False))
attr_name = payload["attr_name"]
expected_sha = payload.get("expected_sha256") or ""

ours = {k: _to_obj(v) for k, v in decode_npz(Path(payload["ours_npz"]).read_bytes()).items()}
ref = {k: _to_obj(v) for k, v in decode_npz(Path(payload["ref_npz"]).read_bytes()).items()}
eff_kwargs = dict(payload.get("kwargs") or {})
if payload.get("stochastic") and "seed" in payload:
    seed_val = int(payload["seed"])
    eff_kwargs["seed"] = seed_val
    random.seed(seed_val)
    np.random.seed(seed_val & 0xFFFFFFFF)

if requires_scipy:
    try:
        import scipy  # noqa: F401
        for _sp_sub in (
            "scipy.linalg",
            "scipy.stats",
            "scipy.spatial",
            "scipy.spatial.distance",
            "scipy.optimize",
            "scipy.special",
        ):
            try:
                importlib.import_module(_sp_sub)
            except Exception:
                pass
    except ImportError as exc:
        _fail("G12_PLUGIN_REFUSED", f"requires_scipy=true but scipy is unavailable: {exc}", 4)

allowed_dist_records = {}
ep_mod_name = payload.get("module_name") or ""
metric_source_text = None

if source_kind == "file_pinned":
    mpath = Path(payload["metric_file_path"]).resolve(strict=True)
    mbytes = mpath.read_bytes()
    actual_sha = hashlib.sha256(mbytes).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        _fail("G12_PLUGIN_REFUSED", f"file_pinned sha256 mismatch: expected {expected_sha}, got {actual_sha}", 4)
    metric_source_text = mbytes.decode("utf-8")
    _check_ast(metric_source_text, requires_scipy)
else:
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    pkg_decl = str(payload.get("package") or "").partition("[")[0].strip()
    ver_decl = str(payload.get("version") or "").strip()
    ep_decl = str(payload.get("entry_point") or payload.get("metric_id") or "").strip()
    wheel_sha_decl = str(payload.get("wheel_sha256") or "").strip().lower()
    parity_mode = str(payload.get("parity_mode") or "confirmatory")
    matches = []
    for ep in importlib.metadata.entry_points(group="bathos.parity_metrics"):
        if ep.dist is None:
            continue
        ep_mod, _, ep_attr = str(getattr(ep, "value", "")).partition(":")
        ep_attr = ep_attr.split()[0] if ep_attr else ""
        if pkg_decl:
            dist_name = canonicalize_name(str(ep.dist.metadata.get("Name") or ""))
            if dist_name != canonicalize_name(pkg_decl):
                continue
        if ver_decl:
            try:
                if Version(str(ep.dist.version)) != Version(ver_decl):
                    continue
            except Exception:
                continue
        if ep_decl and (pkg_decl or payload.get("entry_point")):
            if ep.name != ep_decl:
                continue
        if ep_mod_name and ep_mod.strip() != ep_mod_name:
            continue
        if attr_name and ep_attr.strip() != attr_name:
            continue
        matches.append(ep)
    if len(matches) != 1:
        _fail("METRIC_PLUGIN_UNAVAILABLE", f"entry_point {ep_decl!r} ({pkg_decl}=={ver_decl}) unavailable or ambiguous (matches={len(matches)})", 4)
    ep = matches[0]
    ep_mod_name = str(ep.value).partition(":")[0].strip()
    attr_name = str(ep.value).partition(":")[2].split()[0].strip()
    spec = importlib.util.find_spec(ep_mod_name)
    if spec is None or spec.origin is None:
        _fail("METRIC_PLUGIN_UNAVAILABLE", f"entry_point module {ep_mod_name!r} has no origin", 2)
    origin = Path(spec.origin).resolve(strict=True)
    dist_root = Path(ep.dist.locate_file("")).resolve(strict=True)
    dist_files = {(dist_root / f).resolve() for f in (ep.dist.files or ())}
    if origin not in dist_files:
        _fail("G12_PLUGIN_REFUSED", f"entry_point origin {origin} is not owned by distribution {ep.dist.metadata['Name']}", 3)
    origin_bytes = origin.read_bytes()
    origin_sha = hashlib.sha256(origin_bytes).hexdigest()
    if expected_sha and origin_sha != expected_sha:
        _fail("G12_PLUGIN_REFUSED", f"entry_point sha256 mismatch: expected {expected_sha}, got {origin_sha}", 4)
    rec_map = _parse_record_hashes(ep.dist)
    exp_b64 = base64.urlsafe_b64encode(hashlib.sha256(origin_bytes).digest()).rstrip(b"=").decode("ascii")
    if origin not in rec_map or rec_map[origin] != exp_b64:
        _fail("G12_PLUGIN_REFUSED", f"entry_point origin {origin.name} failed .dist-info/RECORD verification", 4)
    try:
        du_raw = ep.dist.read_text("direct_url.json")
    except Exception:
        du_raw = None
    if du_raw:
        du = json.loads(du_raw)
        is_editable = bool((du.get("dir_info") or {}).get("editable")) or (
            str(du.get("url", "")).startswith("file://") and "dir_info" in du
        )
        if is_editable and parity_mode == "confirmatory":
            _fail("G12_PLUGIN_EDITABLE_FORBIDDEN", f"editable entry_point package {ep.dist.metadata['Name']!r} is forbidden in confirmatory mode", 4)
        if wheel_sha_decl:
            arch_sha = str(((du.get("archive_info") or {}).get("hashes") or {}).get("sha256") or "").strip().lower()
            if arch_sha and arch_sha != wheel_sha_decl:
                _fail("G12_PLUGIN_REFUSED", f"entry_point wheel_sha256 mismatch: expected {wheel_sha_decl}, got {arch_sha}", 4)
    if origin.suffix == ".py":
        _check_ast(origin_bytes.decode("utf-8"), requires_scipy)
    allowed_dist_records = rec_map

# Save refs needed for load phase before pruning sys.modules & locking meta_path
_path_finder = importlib.machinery.PathFinder
_builtin_importer = importlib.machinery.BuiltinImporter
_frozen_importer = importlib.machinery.FrozenImporter
_import_module = importlib.import_module
_inspect_sig = inspect.signature
_inspect_param = inspect.Parameter
_json_dumps = json.dumps
_saved_sys_path = list(sys.path)
_allowed_roots = _ALLOWED_STDLIB | {"numpy"} | ({"scipy"} if requires_scipy else set())
# Allow NumPy/SciPy internal C/stdlib helpers (e.g., `warnings` inside np.linalg/np.percentile)
# at runtime without permitting user metric code to import them (AST check enforces `_ALLOWED_STDLIB`).
_runtime_allowed_roots = _allowed_roots | {"warnings", "contextlib", "weakref", "threading"}

class _AllowlistFinder(importlib.abc.MetaPathFinder):
    def __init__(self, dist_records, saved_sys_path):
        self._dist_records = dict(dist_records)
        self._saved_sys_path = list(saved_sys_path)

    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split(".", 1)[0]
        if root in _runtime_allowed_roots:
            for imp in (_builtin_importer, _frozen_importer):
                sp = imp.find_spec(fullname, path, target)
                if sp is not None:
                    return sp
            return _path_finder.find_spec(fullname, path or self._saved_sys_path, target)
        if self._dist_records:
            sp = _path_finder.find_spec(fullname, path or self._saved_sys_path, target)
            if sp is not None and sp.origin is not None:
                try:
                    orig = Path(sp.origin).resolve(strict=True)
                except Exception:
                    return None
                if orig in self._dist_records:
                    actual_b64 = base64.urlsafe_b64encode(hashlib.sha256(orig.read_bytes()).digest()).rstrip(b"=").decode("ascii")
                    if actual_b64 == self._dist_records[orig]:
                        return sp
        return None

_PRUNE_PREFIXES = (
    "bathos", "cisternal", "cisternal_core", "packaging", "tempfile",
    "pathlib", "shutil", "subprocess", "socket", "ssl", "http", "urllib",
    "ftplib", "ctypes", "importlib", "pkgutil", "inspect", "traceback",
    "linecache", "tokenize", "zipfile", "tarfile", "pickle", "marshal",
    "ast", "os", "io",
)
for mod_k in list(sys.modules):
    if any(mod_k == p or mod_k.startswith(p + ".") for p in _PRUNE_PREFIXES):
        sys.modules.pop(mod_k, None)

sys.meta_path[:] = [_AllowlistFinder(allowed_dist_records, _saved_sys_path)]
sys.path_importer_cache.clear()
sys.path[:] = []

_orig_import = builtins.__import__
def _make_guarded_import(allowed_roots, dist_records, orig_import):
    def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level != 0:
            raise ImportError(f"G12_PLUGIN_DISALLOWED_IMPORT: relative import {name!r} forbidden")
        root = str(name).split(".", 1)[0]
        if root not in allowed_roots and not dist_records:
            raise ImportError(f"G12_PLUGIN_DISALLOWED_IMPORT: import of {name!r} forbidden")
        return orig_import(name, globals, locals, fromlist, level)
    return _guarded_import
builtins.__import__ = _make_guarded_import(_runtime_allowed_roots, allowed_dist_records, _orig_import)

if source_kind == "file_pinned":
    ns = {"__name__": "__bth_metric__"}
    code = compile(metric_source_text, "<file_pinned>", "exec")
    exec(code, ns)
    if attr_name not in ns:
        _fail("G12_PLUGIN_REFUSED", f"file_pinned module missing attribute {attr_name!r}", 4)
    fn = ns[attr_name]
else:
    mod = _import_module(ep_mod_name)
    fn = getattr(mod, attr_name)

if not callable(fn):
    _fail("G12_PLUGIN_SIGNATURE_ERROR", f"metric {attr_name!r} is not callable", 4)
sig = _inspect_sig(fn)
pos_params = [
    p for p in sig.parameters.values()
    if p.kind in (_inspect_param.POSITIONAL_ONLY, _inspect_param.POSITIONAL_OR_KEYWORD)
]
has_var_pos = any(p.kind == _inspect_param.VAR_POSITIONAL for p in sig.parameters.values())
if not has_var_pos and len(pos_params) < 2:
    _fail("G12_PLUGIN_SIGNATURE_ERROR", f"metric {attr_name!r} must accept >= 2 positional args (ours, ref)", 4)
has_var_kw = any(p.kind == _inspect_param.VAR_KEYWORD for p in sig.parameters.values())
if not has_var_kw:
    kw_names = {
        p.name for p in sig.parameters.values()
        if p.kind in (_inspect_param.POSITIONAL_OR_KEYWORD, _inspect_param.KEYWORD_ONLY)
    }
    missing_kw = [k for k in eff_kwargs if k not in kw_names]
    if missing_kw:
        _fail("G12_PLUGIN_SIGNATURE_ERROR", f"metric {attr_name!r} missing kwargs {missing_kw}", 4)

# Phase B: Call Phase — enforce RLIMIT_AS, strip dangerous builtins, arm deny-all audit hook
if hasattr(resource, "RLIMIT_AS"):
    limit_bytes = 4096 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    new_soft = limit_bytes if hard == resource.RLIM_INFINITY else min(limit_bytes, hard)
    if soft == resource.RLIM_INFINITY or soft > new_soft:
        resource.setrlimit(resource.RLIMIT_AS, (new_soft, hard))

for _k in ("payload", "metric_source_text", "allowed_dist_records", "_saved_sys_path", "mpath", "origin", "dist_root", "dist_files"):
    globals().pop(_k, None)

_PHASE_B_STRIP_GLOBAL = (
    "eval", "exec", "compile", "setattr",
    "vars", "globals", "locals", "dir",
    "open", "breakpoint", "input", "delattr",
)
_PHASE_B_STRIP_METRIC = _PHASE_B_STRIP_GLOBAL + ("getattr",)
for _bname in _PHASE_B_STRIP_GLOBAL:
    builtins.__dict__.pop(_bname, None)

_metric_builtins = dict(builtins.__dict__)
for _bname in _PHASE_B_STRIP_METRIC:
    _metric_builtins.pop(_bname, None)
if isinstance(getattr(fn, "__globals__", None), dict):
    fn.__globals__["__builtins__"] = _metric_builtins

_audit_violations = []
def _call_audit_hook(event, args):
    if event in _BLOCKED_AUDIT_EXACT or any(event.startswith(p) for p in _BLOCKED_AUDIT_PREFIXES):
        _audit_violations.append(event)
        raise PermissionError(f"G12_PLUGIN_SANDBOX_VIOLATION: blocked {event}")

sys.addaudithook(_call_audit_hook)

try:
    res = fn(ours, ref, **eff_kwargs)
except Exception as exc:
    if _audit_violations:
        _fail("G12_PLUGIN_REFUSED", f"sandbox audit violation during metric call: {_audit_violations[0]}", 7)
    if type(exc).__name__ == "ParityMetricError":
        print(_json_dumps({"result": {"undefined": True, "reason": str(exc) or "ParityMetricError"}}, allow_nan=False))
        sys.exit(0)
    _fail("G12_PLUGIN_REFUSED", f"metric raised {type(exc).__name__}: {exc}", 5)

if _audit_violations:
    _fail("G12_PLUGIN_REFUSED", f"sandbox audit violation during metric call: {_audit_violations[0]}", 7)

if not isinstance(res, dict):
    _fail("G12_PLUGIN_REFUSED", f"plugin metric must return a dict, got {type(res).__name__}", 5)
clean = {}
for k, v in res.items():
    if isinstance(v, (bool, int, float, str)) or v is None:
        clean[k] = v
    elif isinstance(v, np.generic):
        clean[k] = v.item()
    else:
        clean[k] = str(v)
try:
    print(_json_dumps({"result": clean}, allow_nan=False))
except (ValueError, TypeError) as exc:
    _fail("G12_PLUGIN_REFUSED", f"plugin metric returned non-JSON-finite result: {exc}", 6)
"""


def _issue(code: str, field: str, message: str) -> list[ValidationIssue]:
    return [ValidationIssue(field, code, message)]


# ---------------------------------------------------------------------------
# A102: Pure-Python Exact Clopper-Pearson Binomial Confidence Interval
# ---------------------------------------------------------------------------


def _logsumexp(log_vals: list[float]) -> float:
    finite = [v for v in log_vals if math.isfinite(v)]
    if not finite:
        return -math.inf
    m = max(finite)
    return m + math.log(sum(math.exp(v - m) for v in finite))


def _binom_tail_prob(k: int, n: int, p: float, *, upper: bool) -> float:
    """Exact binomial tail probability P(X >= k) if upper else P(X <= k) in log space."""
    if p <= 0.0:
        return 1.0 if (not upper or k == 0) else 0.0
    if p >= 1.0:
        return 1.0 if (upper or k == n) else 0.0
    log_p = math.log(p)
    log_q = math.log1p(-p)
    log_nf = math.lgamma(n + 1)
    j_range = range(k, n + 1) if upper else range(0, k + 1)
    terms = [
        log_nf - math.lgamma(j + 1) - math.lgamma(n - j + 1) + j * log_p + (n - j) * log_q
        for j in j_range
    ]
    val = math.exp(_logsumexp(terms))
    return min(1.0, max(0.0, val))


def clopper_pearson_ci(k: int, n: int, alpha: float = 0.05) -> tuple[float, float]:
    """Exact two-sided (1 - alpha) Clopper-Pearson binomial confidence interval (zero scipy)."""
    if (
        isinstance(k, bool)
        or not isinstance(k, int)
        or isinstance(n, bool)
        or not isinstance(n, int)
    ):
        raise ValueError(f"k and n must be integers, got k={k!r}, n={n!r}")
    if n < 1 or k < 0 or k > n:
        raise ValueError(f"require n >= 1 and 0 <= k <= n, got k={k}, n={n}")
    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, (int, float))
        or not math.isfinite(float(alpha))
    ):
        raise ValueError(f"alpha must be a finite float in (0, 1), got {alpha!r}")
    alpha_f = float(alpha)
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must satisfy 0 < alpha < 1, got {alpha_f}")
    target = alpha_f / 2.0

    if k == 0:
        lo_bound = 0.0
    else:
        lo, hi = 0.0, 1.0
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            if _binom_tail_prob(k, n, mid, upper=True) < target:
                lo = mid
            else:
                hi = mid
        lo_bound = 0.5 * (lo + hi)

    if k == n:
        hi_bound = 1.0
    else:
        lo, hi = 0.0, 1.0
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            if _binom_tail_prob(k, n, mid, upper=False) < target:
                hi = mid
            else:
                lo = mid
        hi_bound = 0.5 * (lo + hi)

    return lo_bound, hi_bound


def clopper_pearson_p_value(k: int, n: int, p0: float, *, alternative: str = "greater") -> float:
    """Exact binomial test p-value against null proportion p0."""
    if alternative == "greater":
        return _binom_tail_prob(k, n, p0, upper=True)
    if alternative == "less":
        return _binom_tail_prob(k, n, p0, upper=False)
    p_hi = _binom_tail_prob(k, n, p0, upper=True)
    p_lo = _binom_tail_prob(k, n, p0, upper=False)
    return min(1.0, 2.0 * min(p_hi, p_lo))


# ---------------------------------------------------------------------------
# G10 Validation: Numeric Guards, Dtype/Kind & Metric Compatibility, Late Fallback
# ---------------------------------------------------------------------------


def validate_finite_number(
    value: Any,
    *,
    field_name: str,
    positive: bool = False,
    unit_open: bool = False,
    bounds: tuple[float, float] | None = None,
) -> float:
    """Validate that a numeric scalar is finite (never bool/NaN/inf) and within bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParityValidationError(
            _issue(
                "G10_NON_FINITE_PARAMETER",
                field_name,
                f"{field_name} must be a finite float, got {value!r}",
            )
        )
    num = float(value)
    if not math.isfinite(num):
        raise ParityValidationError(
            _issue(
                "G10_NON_FINITE_PARAMETER",
                field_name,
                f"{field_name} must be finite (got {value!r})",
            )
        )
    if positive and num <= 0.0:
        raise ParityValidationError(
            _issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be > 0, got {num}")
        )
    if unit_open and not (0.0 < num < 1.0):
        raise ParityValidationError(
            _issue(
                "G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be in (0, 1), got {num}"
            )
        )
    if bounds is not None and not (bounds[0] <= num <= bounds[1]):
        raise ParityValidationError(
            _issue(
                "G10_NON_FINITE_PARAMETER",
                field_name,
                f"{field_name} must be in {bounds}, got {num}",
            )
        )
    return num


def _metric_id_and_impl(use: Mapping[str, Any]) -> tuple[str, str]:
    metric = use.get("metric")
    if isinstance(metric, Mapping):
        return str(metric.get("id", "")).strip().lower(), str(metric.get("impl", "")).strip()
    return "", ""


def _threshold_scalar(use: Mapping[str, Any]) -> float | None:
    raw = use.get("threshold")
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        raw = raw.get("value")
    if raw is None:
        return None
    return validate_finite_number(raw, field_name="use.threshold")


def _extract_declared_dtypes(use: Mapping[str, Any], tol: Mapping[str, Any] | None) -> list[str]:
    out: list[str] = []
    for src in (use.get("output_dtype"), use.get("dtype")):
        if isinstance(src, str) and src.strip():
            out.append(src.strip().lower())
    if tol is not None:
        td = tol.get("dtype")
        if isinstance(td, str) and td.strip():
            out.append(td.strip().lower())
        be = tol.get("basis_evidence")
        if isinstance(be, Mapping):
            dtypes_map = be.get("dtypes")
            if isinstance(dtypes_map, Mapping):
                out.extend(str(v).strip().lower() for v in dtypes_map.values() if str(v).strip())
    return out


def validate_kind_declaration_rules(
    decl: Mapping[str, Any],
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None = None,
) -> None:
    """Enforce WP05c G10 validation rules on a single use (and optional tolerance)."""
    kind = str(use.get("parity_kind", "")).strip()
    uid = str(use.get("id", "<unknown>"))
    metric_id, impl = _metric_id_and_impl(use)
    impl_fn = impl.split("@", 1)[0].split(":")[-1].strip().lower() if impl else ""

    metric = use.get("metric")
    if isinstance(metric, Mapping):
        parsed_m = parse_use_metric_spec(metric, prefix=f"use[{uid}].metric")
        if (
            kind in {"bitwise", "within_tolerance", "behavioural"}
            and parsed_m["source"] != "builtin"
        ):
            raise ParityValidationError(
                _issue(
                    "G10_METRIC_FORBIDDEN_FOR_KIND",
                    f"use[{uid}].metric.impl",
                    f"custom metric {impl!r} is forbidden for parity_kind={kind!r}; only built-in metrics are allowed",
                )
            )

    if (
        metric_id in _CORRELATION_METRIC_ALIASES or impl_fn in _CORRELATION_METRIC_ALIASES
    ) and kind != "association":
        raise ParityValidationError(
            _issue(
                "G10_CORRELATION_REQUIRES_ASSOCIATION",
                f"use[{uid}].metric",
                f"correlation/rank metric {metric_id or impl!r} requires parity_kind='association', got {kind!r}",
            )
        )

    declared_dtypes = _extract_declared_dtypes(use, tol)
    is_custom_metric = _is_custom_metric_use(use)
    for dt in declared_dtypes:
        norm = _normalize_friendly_dtype(dt)
        if kind not in _EXACT_ONLY_KINDS and (
            norm in _NON_FLOAT_FRIENDLY or dt in _NON_FLOAT_FRIENDLY
        ):
            if is_custom_metric and (norm in _COMPLEX_FRIENDLY or dt in _COMPLEX_FRIENDLY):
                continue
            raise ParityValidationError(
                _issue(
                    "G10_NON_FLOAT_KIND",
                    f"use[{uid}].dtype",
                    f"dtype {dt!r} is only valid under bitwise or behavioural parity_kind, not {kind!r}",
                )
            )

    if tol is not None:
        if "atol" in tol:
            atol = validate_finite_number(
                tol["atol"], field_name=f"tolerance[{tol.get('id')}].atol"
            )
            if atol < 0.0:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FINITE_PARAMETER",
                        "tolerance.atol",
                        f"atol must be >= 0, got {atol}",
                    )
                )
        if "rtol" in tol:
            rtol = validate_finite_number(
                tol["rtol"], field_name=f"tolerance[{tol.get('id')}].rtol"
            )
            if rtol < 0.0:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FINITE_PARAMETER",
                        "tolerance.rtol",
                        f"rtol must be >= 0, got {rtol}",
                    )
                )

    if kind == "distributional":
        validate_finite_number(use.get("delta"), field_name=f"use[{uid}].delta", positive=True)
        validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "association":
        validate_finite_number(
            _threshold_scalar(use),
            field_name=f"use[{uid}].threshold",
            bounds=(-1.0, 1.0),
        )
        if use.get("alpha") is not None:
            validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "behavioural":
        thr = _threshold_scalar(use)
        if thr is not None:
            if not (0.0 < thr <= 1.0):
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FINITE_PARAMETER",
                        f"use[{uid}].threshold",
                        f"behavioural threshold must be in (0, 1], got {thr}",
                    )
                )
            if thr < 1.0:
                mult = use.get("multiplicity")
                if not isinstance(mult, str) or mult.strip() not in {"holm", "none"}:
                    raise ParityValidationError(
                        _issue(
                            "G10_BEHAVIOURAL_MULTIPLICITY_REQUIRED",
                            f"use[{uid}].multiplicity",
                            f"behavioural use {uid!r} with threshold={thr} < 1.0 must declare multiplicity ('holm' or 'none')",
                        )
                    )
        if use.get("alpha") is not None:
            validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "approximate":
        if use.get("margin") is not None:
            validate_finite_number(
                use.get("margin"), field_name=f"use[{uid}].margin", positive=True
            )
        for opt_tol_key in ("atol", "rtol"):
            if use.get(opt_tol_key) is not None:
                val = validate_finite_number(
                    use.get(opt_tol_key), field_name=f"use[{uid}].{opt_tol_key}"
                )
                if val < 0.0:
                    raise ParityValidationError(
                        _issue(
                            "G10_NON_FINITE_PARAMETER",
                            f"use[{uid}].{opt_tol_key}",
                            f"{opt_tol_key} must be >= 0, got {val}",
                        )
                    )
        qb = use.get("quality_budget")
        if isinstance(qb, (int, float, bool)):
            val = validate_finite_number(qb, field_name=f"use[{uid}].quality_budget")
            if val < 0.0:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FINITE_PARAMETER",
                        f"use[{uid}].quality_budget",
                        f"quality_budget must be >= 0, got {val}",
                    )
                )
        elif isinstance(qb, Mapping):
            for bk in ("atol", "rtol", "margin", "max_abs_diff", "threshold"):
                if qb.get(bk) is not None:
                    bval = validate_finite_number(
                        qb.get(bk), field_name=f"use[{uid}].quality_budget.{bk}"
                    )
                    if bk in ("atol", "rtol", "margin", "max_abs_diff") and bval < 0.0:
                        raise ParityValidationError(
                            _issue(
                                "G10_NON_FINITE_PARAMETER",
                                f"use[{uid}].quality_budget.{bk}",
                                f"{bk} must be >= 0, got {bval}",
                            )
                        )

    # Also validate embedded fallback_use if present
    pa = use.get("precision_amplification")
    if isinstance(pa, Mapping):
        max_ut = pa.get("max_useful_tolerance")
        if isinstance(max_ut, Mapping):
            for dt_k, tol_spec in max_ut.items():
                if isinstance(tol_spec, Mapping):
                    if "atol" in tol_spec:
                        validate_finite_number(
                            tol_spec["atol"],
                            field_name=f"use[{uid}].precision_amplification.{dt_k}.atol",
                        )
                    if "rtol" in tol_spec:
                        validate_finite_number(
                            tol_spec["rtol"],
                            field_name=f"use[{uid}].precision_amplification.{dt_k}.rtol",
                        )
        fb = pa.get("fallback_use")
        if isinstance(fb, Mapping):
            validate_kind_declaration_rules(decl, fb, None)


_AGREEMENT_QUALITY_METRICS = frozenset({"exact_match_rate", "agreement_rate"})


def is_agreement_approximate_use(use: Mapping[str, Any] | None) -> bool:
    """True when an approximate use declares a lower-bounded categorical agreement metric."""
    if not isinstance(use, Mapping):
        return False
    qm = str(use.get("quality_metric") or "").strip()
    mid, _impl = _metric_id_and_impl(use)
    return qm in _AGREEMENT_QUALITY_METRICS or mid in _AGREEMENT_QUALITY_METRICS


def agreement_threshold_from_use(use: Mapping[str, Any]) -> float | None:
    qb = use.get("quality_budget")
    raw: Any = None
    if isinstance(qb, Mapping):
        for key in ("threshold", "min_agreement", "lower_bound"):
            if qb.get(key) is not None:
                raw = qb.get(key)
                break
    elif isinstance(qb, (int, float)) and not isinstance(qb, bool):
        raw = qb
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def validate_arrays_for_kind(
    parity_kind: str,
    array_maps: Sequence[Mapping[str, Any]],
    *,
    allow_mask_keys: Collection[str] = (),
    allow_complex: bool = False,
    allow_categorical: bool = False,
) -> None:
    """Reject non-float arrays under tolerance/distributional/association and prevent silent int64/complex casts."""
    if parity_kind in _EXACT_ONLY_KINDS:
        return
    if allow_categorical and parity_kind == "approximate":
        return
    mask_key_set = {str(k) for k in allow_mask_keys if str(k)}
    for amap in array_maps:
        for key, arr in amap.items():
            if isinstance(arr, StringArray) or getattr(arr, "dtype", None) == STRING_DTYPE:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FLOAT_KIND",
                        f"arrays.{key}",
                        f"string array {key!r} cannot be graded under parity_kind={parity_kind!r}; use 'bitwise' or 'behavioural'",
                    )
                )
            np_arr = np.asarray(arr)
            kind_char = np_arr.dtype.kind
            if kind_char in {"U", "S", "O"}:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FLOAT_KIND",
                        f"arrays.{key}",
                        f"string/object array {key!r} cannot be graded under parity_kind={parity_kind!r}",
                    )
                )
            if kind_char in {"b", "i", "u"}:
                if key in mask_key_set or key == "mask" or key.endswith("_mask"):
                    continue
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FLOAT_KIND",
                        f"arrays.{key}",
                        f"integer/boolean dtype {np_arr.dtype} for {key!r} is forbidden under {parity_kind!r} (no silent cast to float)",
                    )
                )
            if kind_char == "c" and not allow_complex:
                raise ParityValidationError(
                    _issue(
                        "G10_NON_FLOAT_KIND",
                        f"arrays.{key}",
                        f"complex dtype {np_arr.dtype} for {key!r} is forbidden under {parity_kind!r} (no silent cast to real)",
                    )
                )


STORED_MASK_FLAG = "stored_mask_not_applied"
# mask, masks, mask_1, x_mask, pad.mask; not masked_scores or mask_ratio.
_MASK_NAME = re.compile(r"(^|[._-])masks?([._-]?\d+)?$", re.IGNORECASE)


def stored_mask_keys(
    parity_kind: str, use: Mapping[str, Any], array_maps: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Mask arrays that a built-in distributional or association metric would count as data.

    Looks at every map, so a mask on one side or in one run only is found too.
    """
    if parity_kind not in {"distributional", "association"} or _is_custom_metric_use(use):
        return []
    named = set(_mask_keys_from_use(use))
    return sorted(
        {
            key
            for amap in array_maps
            for key in amap
            if key in named or _MASK_NAME.search(key)
        }
    )


def stored_mask_text(keys: Sequence[str]) -> str:
    listed = ", ".join(f"`{k}`" for k in keys)
    return (
        f"stores a mask ({listed}). Built-in metrics do not apply masks and would count it as "
        "data. Remove masked values before storing, or use a declared metric with `mask_key`. "
        "If it is not a mask, rename the array."
    )


def check_nonfinite_arrays(
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    *,
    allow_all_nonfinite_matching_masks: bool = False,
) -> str | None:
    """Return a degeneracy reason if any numeric array contains NaN/Inf (unless matching bug_compatible)."""
    if allow_all_nonfinite_matching_masks:
        return None
    for side, amap in (("ours", ours_arrays), ("ref", ref_arrays)):
        for key in sorted(amap):
            arr = amap[key]
            if isinstance(arr, StringArray) or getattr(arr, "dtype", None) == STRING_DTYPE:
                continue
            np_arr = np.asarray(arr)
            if (
                np.issubdtype(np_arr.dtype, np.floating)
                or np.issubdtype(np_arr.dtype, np.complexfloating)
            ) and not np.all(np.isfinite(np_arr)):
                return f"non-finite values in {side} array {key!r}"
    return None


def _has_fallback_spec(decl: Mapping[str, Any]) -> bool:
    if isinstance(decl.get("incompatibility"), Mapping) and decl["incompatibility"].get(
        "fallback_use"
    ):
        return True
    for cell in decl.get("cell_plan") or []:
        if (
            isinstance(cell, Mapping)
            and isinstance(cell.get("incompatibility"), Mapping)
            and cell["incompatibility"].get("fallback_use")
        ):
            return True
    for use in decl.get("uses") or decl.get("use") or []:
        if isinstance(use, Mapping):
            if isinstance(use.get("incompatibility"), Mapping) and use["incompatibility"].get(
                "fallback_use"
            ):
                return True
            if isinstance(use.get("precision_amplification"), Mapping) and use[
                "precision_amplification"
            ].get("fallback_use"):
                return True
    return False


def check_fallback_declared_after_results(
    store: ParityStore,
    decl: Mapping[str, Any],
    *,
    record_id: str,
    first_result_ts: str | None,
    result_decl_shas: Sequence[str] = (),
    stamped_after_results: Callable[[Any], bool] | None = None,
) -> None:
    """Reject fallback_use or precision_amplification introduced after results already existed."""
    if not first_result_ts or not _has_fallback_spec(decl):
        return
    import tomllib

    from bathos.parity.ledger import KIND_DECLARATION, read_entries

    def _parsed_has_fallback(sha: str) -> bool | None:
        if not sha or not store.has(sha):
            return None
        parsed = tomllib.loads(store.get_bytes(sha).decode("utf-8"))
        if "uses" not in parsed and "use" in parsed:
            parsed["uses"] = parsed["use"]
        return _has_fallback_spec(parsed)

    # 1. If any result already ran against an earlier declaration that lacked fallback, adding it now is late.
    for r_sha in result_decl_shas:
        had_fb = _parsed_has_fallback(r_sha)
        if had_fb is False:
            raise ParityValidationError(
                _issue(
                    "G10_FALLBACK_AFTER_RESULTS",
                    "incompatibility.fallback_use",
                    f"fallback_use / precision_amplification on record {record_id!r} was declared after results already ran against {r_sha[:12]}",
                )
            )

    # 2. Also inspect ledger declaration chain timestamps vs first_result_ts.
    def _after(entry: Any) -> bool:
        if stamped_after_results is not None:
            return stamped_after_results(entry)
        return entry.appended_at > first_result_ts

    prior_without_fallback = False
    for entry in read_entries(store.root):
        if entry.record_id != record_id or entry.kind != KIND_DECLARATION:
            continue
        had_fb = _parsed_has_fallback(entry.declaration_sha256)
        if had_fb is None:
            continue
        if not had_fb and (not _after(entry) or entry.supersedes == ""):
            prior_without_fallback = True
        if (
            had_fb
            and prior_without_fallback
            and (_after(entry) or bool(entry.supersedes))
        ):
            raise ParityValidationError(
                _issue(
                    "G10_FALLBACK_AFTER_RESULTS",
                    "incompatibility.fallback_use",
                    f"fallback_use / precision_amplification on record {record_id!r} was declared after first result ({first_result_ts})",
                )
            )


# ---------------------------------------------------------------------------
# G25: Compared-Call Invocation, Output Digest Integrity, Inputs & Rejections
# ---------------------------------------------------------------------------


def expected_output_digests(arrays: Mapping[str, Any]) -> set[str]:
    """Return every canonical digest representation accepted for an output array mapping."""
    if not arrays:
        return set()
    digests: set[str] = set()
    if len(arrays) == 1:
        only = next(iter(arrays.values()))
        digests.add(_array_digest(only))
        digests.add(digest_value(only))
        digests.add(digest_value(dict(arrays)))
        return digests
    digests.add(digest_value(dict(arrays)))
    return digests


def _decision_identity(value: Any) -> Any:
    return value


def _decision_sign(value: Any) -> tuple[bool, ...]:
    arr = np.asarray(value)
    return tuple(bool(x > 0.0) for x in arr.ravel().tolist())


def _decision_positive(value: Any) -> bool:
    arr = np.asarray(value).reshape(-1)
    if arr.size == 0:
        raise ValueError("positive decision_function requires a non-empty array")
    return bool(float(arr[0]) > 0.0)


def _decision_argmax(value: Any) -> int:
    arr = np.asarray(value)
    if arr.size == 0:
        raise ValueError("argmax decision_function requires a non-empty array")
    return int(np.argmax(arr))


_DECISION_BUILTINS: dict[str, Callable[[Any], Any]] = {
    "identity": _decision_identity,
    "sign": _decision_sign,
    "positive": _decision_positive,
    "argmax": _decision_argmax,
    "argmax_class": _decision_argmax,
}

_DECISION_CHILD_CODE = r"""
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
src = Path(cfg["module_path"])
spec = importlib.util.spec_from_file_location("_bth_decision", src)
if spec is None or spec.loader is None:
    raise SystemExit("cannot load decision module")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
fn = getattr(mod, cfg["attr_name"], None)
if not callable(fn):
    raise SystemExit("decision attr is not callable")
kind = cfg["input_kind"]
in_path = Path(cfg["input_path"])
if kind == "json":
    arg = json.loads(in_path.read_text(encoding="utf-8"))
else:
    loaded = np.load(in_path, allow_pickle=False)
    if kind == "npz_value":
        arg = loaded["__value__"]
    else:
        arg = {k: loaded[k] for k in loaded.files}
out = fn(arg)
out_dir = Path(cfg["output_dir"])
meta = {"kind": "json"}
if isinstance(out, np.ndarray):
    np.savez(out_dir / "out.npz", __value__=out)
    meta["kind"] = "npz_value"
elif isinstance(out, np.generic):
    meta["value"] = out.item()
elif isinstance(out, tuple):
    meta["value"] = list(out)
    meta["as_tuple"] = True
else:
    meta["value"] = out
(out_dir / "out.json").write_text(json.dumps(meta), encoding="utf-8")
"""


def _encode_decision_input(value: Any, tmp: Path) -> tuple[str, Path]:
    npz_path = tmp / "input.npz"
    json_path = tmp / "input.json"
    if isinstance(value, StringArray):
        npz_path.write_bytes(encode_npz({"__value__": value}))
        return "npz_value", npz_path
    if isinstance(value, np.ndarray):
        np.savez(npz_path, __value__=value)
        return "npz_value", npz_path
    if isinstance(value, Mapping):
        arrays: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, (np.ndarray, StringArray)):
                arrays[str(key)] = item
            else:
                arrays = {}
                break
        if arrays:
            if any(isinstance(v, StringArray) for v in arrays.values()):
                npz_path.write_bytes(encode_npz(arrays))
            else:
                np.savez(npz_path, **arrays)
            return "npz_map", npz_path
    json_path.write_text(json.dumps(value, default=str), encoding="utf-8")
    return "json", json_path


def _decode_decision_output(out_dir: Path) -> Any:
    meta = json.loads((out_dir / "out.json").read_text(encoding="utf-8"))
    kind = str(meta.get("kind", "json"))
    if kind == "npz_value":
        loaded = np.load(out_dir / "out.npz", allow_pickle=False)
        return loaded["__value__"]
    value = meta.get("value")
    if meta.get("as_tuple") and isinstance(value, list):
        return tuple(value)
    return value


def _run_file_pinned_decision(
    *,
    module_bytes: bytes,
    attr_name: str,
    value: Any,
) -> Any:
    sanitized_env = {k: os.environ[k] for k in _PLUGIN_ENV_ALLOWLIST if k in os.environ}
    sanitized_env["OMP_NUM_THREADS"] = "1"
    sanitized_env["PYTHONHASHSEED"] = "0"
    with tempfile.TemporaryDirectory(prefix="bth_decision_") as tmp_dir:
        tmp = Path(tmp_dir)
        module_path = tmp / "staged_decision.py"
        module_path.write_bytes(module_bytes)
        input_kind, input_path = _encode_decision_input(value, tmp)
        cfg_path = tmp / "req.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "module_path": str(module_path),
                    "attr_name": attr_name,
                    "input_kind": input_kind,
                    "input_path": str(input_path),
                    "output_dir": str(tmp),
                }
            ),
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-E", "-s", "-P", "-c", _DECISION_CHILD_CODE, str(cfg_path)],
                capture_output=True,
                text=True,
                env=sanitized_env,
                cwd=str(tmp),
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("file_pinned decision_function timed out") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "decision subprocess failed").strip()
            raise RuntimeError(err)
        return _decode_decision_output(tmp)


class DecisionFunctionResolutionError(ValueError):
    """Raised when a declared decision_function cannot be resolved or evaluated."""


def resolve_decision_fn(
    spec: Any,
    *,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
) -> Callable[[Any], Any] | None:
    """Resolve a fail-closed decision function: allowlisted builtin or SHA-pinned file.

    Arbitrary ``module:attr`` strings are refused and never imported in-process.
    """
    parsed, issues = parse_decision_function_spec(spec)
    if issues:
        return None
    source = parsed["source"]
    if source == "builtin":
        return _DECISION_BUILTINS.get(parsed["name"])
    if source != "file_pinned":
        return None
    try:
        module_bytes = resolve_file_pinned_metric_bytes(
            rel_file=parsed["file"],
            expected_sha256=parsed["sha256"],
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
        )
    except Exception:
        if store is not None and not prefer_cas_metrics:
            try:
                module_bytes = resolve_file_pinned_metric_bytes(
                    rel_file=parsed["file"],
                    expected_sha256=parsed["sha256"],
                    record_root=record_root,
                    store=store,
                    prefer_cas_metrics=True,
                )
            except Exception:
                return None
        else:
            return None
    attr_name = parsed["attr"]

    def _pinned(value: Any) -> Any:
        return _run_file_pinned_decision(
            module_bytes=module_bytes, attr_name=attr_name, value=value
        )

    return _pinned


def decisions_equal(dec_o: Any, dec_r: Any) -> bool:
    """Safely compare two decision-function outputs, handling arrays and rejecting matching NaNs."""
    try:
        if isinstance(dec_o, StringArray) or isinstance(dec_r, StringArray):
            if not (isinstance(dec_o, StringArray) and isinstance(dec_r, StringArray)):
                return False
            return dec_o.shape == dec_r.shape and dec_o.to_list() == dec_r.to_list()
        if isinstance(dec_o, np.ndarray) or isinstance(dec_r, np.ndarray):
            a = np.asarray(dec_o)
            b = np.asarray(dec_r)
            if a.shape != b.shape:
                return False
            if a.dtype == object or b.dtype == object:
                return all(
                    decisions_equal(x, y)
                    for x, y in zip(a.ravel().tolist(), b.ravel().tolist(), strict=True)
                )
            return bool(np.array_equal(a, b, equal_nan=False))
        if isinstance(dec_o, Mapping) or isinstance(dec_r, Mapping):
            if not (isinstance(dec_o, Mapping) and isinstance(dec_r, Mapping)):
                return False
            if set(dec_o.keys()) != set(dec_r.keys()):
                return False
            return all(decisions_equal(dec_o[k], dec_r[k]) for k in dec_o)
        if isinstance(dec_o, (list, tuple)) or isinstance(dec_r, (list, tuple)):
            if type(dec_o) is not type(dec_r) or len(dec_o) != len(dec_r):
                return False
            return all(decisions_equal(x, y) for x, y in zip(dec_o, dec_r, strict=True))
        if isinstance(dec_o, (float, np.floating)) or isinstance(dec_r, (float, np.floating)):
            fo = float(dec_o)
            fr = float(dec_r)
            if math.isnan(fo) or math.isnan(fr):
                return False
            return fo == fr
        if isinstance(dec_o, (bool, np.bool_)) != isinstance(dec_r, (bool, np.bool_)):
            return False
        return bool(dec_o == dec_r)
    except Exception:
        return False


def _validate_single_transform_entry(entry: Any) -> tuple[bool, tuple[str, str] | None]:
    if not isinstance(entry, Mapping):
        return False, None
    name_ok = any(
        isinstance(entry.get(k), str) and bool(str(entry[k]).strip())
        for k in ("name", "id", "transform", "kind", "impl", "description")
    )
    if not name_ok:
        return False, None
    sha_ok = False
    for sk in ("sha256", "transform_sha256", "digest", "hash", "impl_sha256", "sha"):
        sv = entry.get(sk)
        if isinstance(sv, str) and is_sha256_hex(sv.strip().lower()):
            sha_ok = True
            break
    if not sha_ok and isinstance(entry.get("impl"), str) and "@" in entry["impl"]:
        pin = entry["impl"].partition("@")[2].strip().lower()
        if is_sha256_hex(pin):
            sha_ok = True
    if not sha_ok:
        return False, None
    src_sha = entry.get("ours_sha256") or entry.get("source_sha256") or entry.get("input_sha256")
    dst_sha = entry.get("reference_sha256") or entry.get("target_sha256")
    if src_sha is not None or dst_sha is not None:
        if not (
            isinstance(src_sha, str)
            and isinstance(dst_sha, str)
            and is_sha256_hex(src_sha.strip().lower())
            and is_sha256_hex(dst_sha.strip().lower())
        ):
            return False, None
        return True, (src_sha.strip().lower(), dst_sha.strip().lower())
    return True, None


def has_valid_input_transform(
    manifest: Mapping[str, Any],
    use: Mapping[str, Any],
    *,
    ours_inputs: Sequence[str] | None = None,
    ref_inputs: Sequence[str] | None = None,
) -> bool:
    """Return True iff a structured, hashed input transform validly covers differing input digests."""
    candidates = [
        manifest.get("declared_input_transform"),
        manifest.get("input_transforms"),
        use.get("input_transform"),
        use.get("input_transforms"),
    ]
    present = [c for c in candidates if c is not None]
    if not present:
        return False
    for raw in present:
        if isinstance(raw, Mapping):
            entries: list[Any] = [raw]
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            if not raw:
                continue
            entries = list(raw)
        else:
            return False
        parsed_pairs: list[tuple[str, str] | None] = []
        for entry in entries:
            ok, pair = _validate_single_transform_entry(entry)
            if not ok:
                return False
            parsed_pairs.append(pair)
        if ours_inputs and ref_inputs:
            bound_pairs = {p for p in parsed_pairs if p is not None}
            if bound_pairs:
                if len(ours_inputs) != len(ref_inputs):
                    return False
                for o_s, r_s in zip(ours_inputs, ref_inputs, strict=True):
                    if o_s != r_s and (str(o_s).lower(), str(r_s).lower()) not in bound_pairs:
                        return False
        return True
    return False


def _matching_side_calls(
    calls: Sequence[Mapping[str, Any]],
    side: str,
    input_sha: str | None = None,
) -> list[Mapping[str, Any]]:
    return [
        c
        for c in calls
        if str(c.get("side", "")) == side
        and (input_sha is None or str(c.get("input_sha256", "")) == input_sha)
    ]


def _ours_entry_file_matches_loaded(
    entry: Mapping[str, Any],
    loaded_files: Mapping[str, Any] | None,
) -> bool:
    fsha_raw = entry.get("file_sha256")
    if fsha_raw is None:
        return True
    fsha = str(fsha_raw).strip().lower()
    if not is_sha256_hex(fsha):
        return False
    if not isinstance(loaded_files, Mapping):
        return True
    modules = loaded_files.get("modules")
    if not isinstance(modules, list) or not modules:
        return True
    by_path: dict[str, str] = {}
    by_mod: dict[str, str] = {}
    all_shas: set[str] = set()
    has_path_rows = False
    for row in modules:
        if not isinstance(row, Mapping):
            continue
        rsha = str(row.get("sha256", "")).strip().lower()
        if is_sha256_hex(rsha):
            all_shas.add(rsha)
        rpath = row.get("path")
        if isinstance(rpath, str) and rpath.strip():
            has_path_rows = True
            if is_sha256_hex(rsha):
                by_path[rpath.strip()] = rsha
        rmod = row.get("module")
        if isinstance(rmod, str) and rmod.strip() and is_sha256_hex(rsha):
            by_mod[rmod.strip()] = rsha

    efile = str(entry.get("file") or "").strip()
    if efile and efile in by_path:
        return by_path[efile] == fsha
    qual = str(entry.get("qualname") or "").strip()
    if qual and by_mod:
        matching_mods = [m for m in by_mod if qual == m or qual.startswith(m + ".")]
        if matching_mods:
            best_mod = max(matching_mods, key=len)
            return by_mod[best_mod] == fsha
    if ("processes" in loaded_files or has_path_rows) and all_shas:
        return fsha in all_shas
    return True


def _manifest_side_descriptors(
    manifest: Mapping[str, Any],
    *,
    side: str,
    input_sha: str | None,
) -> Mapping[str, Any]:
    if input_sha is not None:
        pi = manifest.get("per_input")
        if isinstance(pi, Mapping):
            inp_entry = pi.get(input_sha)
            if isinstance(inp_entry, Mapping):
                side_entry = inp_entry.get(side)
                if isinstance(side_entry, Mapping):
                    arrs = side_entry.get("arrays")
                    if isinstance(arrs, Mapping):
                        return arrs
    top = manifest.get("ours_arrays" if side == "ours" else "reference_arrays")
    return top if isinstance(top, Mapping) else {}


def _arrays_with_manifest_dtypes(
    arrays: Mapping[str, Any],
    descriptors: Mapping[str, Any],
) -> dict[str, Any]:
    if not arrays or not descriptors:
        return dict(arrays)
    out: dict[str, Any] = {}
    for k, val in arrays.items():
        desc = descriptors.get(k)
        if (
            isinstance(desc, Mapping)
            and desc.get("dtype") == BF16_DTYPE
            and isinstance(val, np.ndarray)
            and val.dtype == np.dtype(np.float32)
        ):
            u16 = np.right_shift(
                np.ascontiguousarray(val, dtype="<f4").view(np.uint32),
                16,
            ).astype("<u2")
            out[k] = RawArray(
                dtype=BF16_DTYPE,
                shape=tuple(int(d) for d in val.shape),
                data=u16.tobytes("C"),
            )
        else:
            out[k] = val
    return out


def check_g25_manifest(
    manifest: Mapping[str, Any],
    *,
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    dump_arrays: Mapping[str, Any] | None,
    ref_dump_keys: Mapping[str, str],
    use: Mapping[str, Any],
    input_sha: str | None = None,
    rejection_mode: bool = False,
    rejection_sides: Collection[str] | None = None,
    is_sealed_ref: bool | None = None,
    loaded_files: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify G25 invocation, digest integrity, sealed dump key membership, and input digest matching."""
    flags: list[str] = []
    # 1. Input SHA matching (when declared on both sides and no valid hashed transform)
    in_map = manifest.get("input_sha256")
    if isinstance(in_map, Mapping):
        o_in = [str(x) for x in (in_map.get("ours") or [])]
        r_in = [str(x) for x in (in_map.get("reference") or [])]
        if (
            o_in
            and r_in
            and o_in != r_in
            and not has_valid_input_transform(manifest, use, ours_inputs=o_in, ref_inputs=r_in)
        ):
            return {"verdict": "inconclusive", "flags": ["input_mismatch"]}

    # 2. Sealed dump member key presence
    sealed_ref = (
        bool(is_sealed_ref)
        if is_sealed_ref is not None
        else bool(manifest.get("reference_dump_sha256") or ref_dump_keys)
    )
    if sealed_ref and ref_dump_keys:
        if dump_arrays is None:
            return {"verdict": "fail", "flags": ["fixture_mismatch"]}
        for _local_k, member_k in ref_dump_keys.items():
            if member_k not in dump_arrays:
                return {"verdict": "fail", "flags": ["fixture_mismatch"]}

    calls = [c for c in (manifest.get("compared_calls") or []) if isinstance(c, Mapping)]
    sides_to_check = ("ours",) if sealed_ref else ("ours", "reference")
    eff_rejection_sides = (
        set(rejection_sides)
        if rejection_sides is not None
        else (set(sides_to_check) if rejection_mode else set())
    )

    for side in sides_to_check:
        matches = _matching_side_calls(calls, side, input_sha=input_sha)
        if not matches:
            return {"verdict": "inconclusive", "flags": ["side_not_invoked"]}

        if side == "ours":
            for c in matches:
                entry = c.get("entry")
                if isinstance(entry, Mapping) and not _ours_entry_file_matches_loaded(
                    entry, loaded_files
                ):
                    return {"verdict": "fail", "flags": ["digest_mismatch"]}

        outcomes = [str(c.get("outcome", "")) for c in matches]
        if side in eff_rejection_sides:
            if any(o == "returned" for o in outcomes):
                return {"verdict": "fail", "flags": ["digest_mismatch"]}
            raised_recs = [c for c in matches if str(c.get("outcome", "")) == "raised"]
            if not raised_recs:
                return {"verdict": "inconclusive", "flags": ["side_not_invoked"]}
            listed = listed_rejections(use)
            for c in raised_recs:
                if listed and not is_listed_rejection(c, listed):
                    return {"verdict": "fail", "flags": ["crashed"], "crashed": True}
            continue

        # Normal call mode: require outcome == "returned" with non-empty matching output_sha256;
        # inspect ALL relevant call records so trailing "deferred" cannot hide an earlier mismatch.
        side_arrays = ours_arrays if side == "ours" else ref_arrays
        side_descs = _manifest_side_descriptors(manifest, side=side, input_sha=input_sha)
        effective_side_arrays = _arrays_with_manifest_dtypes(side_arrays, side_descs)
        expected_digests = (
            expected_output_digests(effective_side_arrays) if effective_side_arrays else set()
        )
        returned_recs = [c for c in matches if str(c.get("outcome", "")) == "returned"]
        for c in returned_recs:
            out_sha = str(c.get("output_sha256") or "").strip()
            if (
                not out_sha
                or out_sha.startswith("failed:")
                or (expected_digests and out_sha not in expected_digests)
            ):
                return {"verdict": "fail", "flags": ["digest_mismatch"]}
        if not returned_recs:
            if any(o == "raised" for o in outcomes):
                return {"verdict": "fail", "flags": ["crashed"], "crashed": True}
            return {"verdict": "inconclusive", "flags": ["side_not_invoked"]}

    return {"verdict": None, "flags": flags}


# ---------------------------------------------------------------------------
# G11: Tolerance Basis, Reference-Only Floor, Precedence, Precision Amplification
# ---------------------------------------------------------------------------


def write_basis_evidence(
    store: Path | ParityStore,
    *,
    run_id: str,
    data_tier: str,
    shapes: Mapping[str, Any],
    dtypes: Mapping[str, str],
    floor_atol: float = 0.0,
    floor_rtol: float = 0.0,
    has_f64_arm: bool = True,
) -> Path:
    """Write explicit decomposition-floor basis evidence artifact."""
    st = store if isinstance(store, ParityStore) else ParityStore(store)
    p = st.root / "basis_evidence" / f"{run_id}.json"
    atomic_write_json(
        p,
        {
            "run_id": run_id,
            "data_tier": data_tier,
            "shapes": dict(shapes),
            "dtypes": dict(dtypes),
            "floor_atol": float(floor_atol),
            "floor_rtol": float(floor_rtol),
            "has_f64_arm": bool(has_f64_arm),
        },
    )
    return p


def _strip_arm_prefix(key: str) -> str:
    if "/" in key:
        case_prefix, leaf = key.split("/", 1)
    else:
        case_prefix, leaf = "", key
    for prefix in ("f32_", "f64_", "f16_", "bf16_", "float32_", "float64_"):
        if leaf.startswith(prefix):
            return f"{case_prefix}/{leaf[len(prefix) :]}" if case_prefix else leaf[len(prefix) :]
    return key


def _sealed_dump_has_f64_arm(manifest: Mapping[str, Any], arrays: Mapping[str, Any]) -> bool:
    arms = manifest.get("arms")
    if isinstance(arms, Mapping) and ("f64" in arms or "float64" in arms):
        return True
    for k, arr in arrays.items():
        if (
            not isinstance(arr, StringArray)
            and np.asarray(arr).dtype == np.float64
            and "_x" not in k
        ):
            return True
    return False


def _without_arrays(measured: Mapping[str, Any]) -> dict[str, Any]:
    """What the floor cache keeps: a decoded dump per cell filled the memory (debt 4777)."""
    return {key: value for key, value in measured.items() if key != "arrays"}


def _measure_ref_arm_floor_from_dump(
    store: ParityStore,
    *,
    dump_sha256: str,
    case: str | None = None,
    lower_key: str | None = None,
    higher_key: str | None = None,
) -> dict[str, Any]:
    """Measure precision floor strictly from reference arms inside sealed_dump (never ours)."""
    manifest = load_sealed_dump_manifest(store, dump_sha256)
    arrays = load_sealed_dump_arrays(store, dump_sha256)
    dtypes_map = {k: str(np.asarray(v).dtype) for k, v in arrays.items()}
    has_f64 = _sealed_dump_has_f64_arm(manifest, arrays)
    if not has_f64:
        return {
            "has_f64_arm": False,
            "floor_atol": None,
            "floor_rtol": None,
            "manifest": manifest,
            "arrays": arrays,
            "dtypes": dtypes_map,
        }

    iq_raw = manifest.get("input_quantization")
    iq_pairs = iq_raw.get("pairs") if isinstance(iq_raw, Mapping) else None
    input_pairs = manifest.get("input_pairs") or iq_pairs or []
    is_v1_schema = (manifest.get("schema_version") or manifest.get("schema")) == "sealed_dump.v1"

    # Always enforce input_quantization proof via compute_sealed_dump_floor when sealed_dump.v1
    # or explicit input_pairs exist — NEVER swallow SealedDumpError (input_quantization_confounded).
    if is_v1_schema or input_pairs:
        floor_res = compute_sealed_dump_floor(store, dump_sha256, case=case)
        return {
            "has_f64_arm": True,
            "floor_atol": float(floor_res.get("floor_atol", 0.0)),
            "floor_rtol": float(floor_res.get("floor_rtol", 0.0)),
            "manifest": manifest,
            "arrays": arrays,
            "dtypes": dtypes_map,
            "per_tensor": dict(floor_res.get("per_tensor") or {}),
        }

    if lower_key and higher_key and lower_key in arrays and higher_key in arrays:
        lo_arr = np.asarray(arrays[lower_key], dtype=np.float64)
        hi_arr = np.asarray(arrays[higher_key], dtype=np.float64)
        diff = np.abs(lo_arr - hi_arr)
        floor_atol = float(np.max(diff))
        denom = np.maximum(np.abs(hi_arr), 1e-30)
        floor_rtol = float(np.max(diff / denom))
        return {
            "has_f64_arm": True,
            "floor_atol": floor_atol,
            "floor_rtol": floor_rtol,
            "manifest": manifest,
            "arrays": arrays,
            "dtypes": dtypes_map,
        }

    # Legacy non-v1 fallback without input_pairs: match f32_* / f64_* output pairs in the case.
    prefix = f"{case}/" if case else ""
    max_atol = 0.0
    max_rtol = 0.0
    found_pair = False
    for k in arrays:
        if prefix and not k.startswith(prefix):
            continue
        leaf = k.split("/", 1)[-1]
        if leaf.startswith("f32_") and not leaf.endswith("_x"):
            partner = k[: -len(leaf)] + "f64_" + leaf[len("f32_") :]
            if partner in arrays:
                found_pair = True
                lo_arr = np.asarray(arrays[k], dtype=np.float64)
                hi_arr = np.asarray(arrays[partner], dtype=np.float64)
                diff = np.abs(lo_arr - hi_arr)
                max_atol = max(max_atol, float(np.max(diff)))
                max_rtol = max(max_rtol, float(np.max(diff / np.maximum(np.abs(hi_arr), 1e-30))))
    if not found_pair:
        return {
            "has_f64_arm": False,
            "floor_atol": None,
            "floor_rtol": None,
            "manifest": manifest,
            "arrays": arrays,
            "dtypes": dtypes_map,
        }
    return {
        "has_f64_arm": True,
        "floor_atol": max_atol,
        "floor_rtol": max_rtol,
        "manifest": manifest,
        "arrays": arrays,
        "dtypes": dtypes_map,
    }


def _shapes_cover(basis_shapes: Any, actual_arrays: Mapping[str, Any]) -> bool:
    if isinstance(basis_shapes, Sequence) and not isinstance(basis_shapes, (str, bytes)):
        if not basis_shapes or len(actual_arrays) != 1:
            return False
        try:
            exp = [int(x) for x in basis_shapes]
        except (TypeError, ValueError):
            return False
        got = [int(x) for x in np.asarray(next(iter(actual_arrays.values()))).shape]
        return exp == got
    if not isinstance(basis_shapes, Mapping) or not basis_shapes:
        return False
    for k, arr in actual_arrays.items():
        if k in basis_shapes:
            try:
                exp = [int(x) for x in basis_shapes[k]]
            except (TypeError, ValueError):
                return False
            got = [int(x) for x in np.asarray(arr).shape]
            if exp != got:
                return False
        elif len(basis_shapes) == 1 and len(actual_arrays) == 1:
            try:
                exp = [int(x) for x in next(iter(basis_shapes.values()))]
            except (TypeError, ValueError):
                return False
            got = [int(x) for x in np.asarray(arr).shape]
            if exp != got:
                return False
        else:
            return False
    return True


def _dtypes_cover(
    basis_dtypes: Any,
    norm_dt: str | None,
    actual_arrays: Mapping[str, Any],
    *,
    actual_dtypes: Mapping[str, str] | None = None,
    array_key: str | None = None,
) -> bool:
    if not norm_dt:
        return False

    def _arr_dt(k: str, arr: Any) -> str | None:
        if actual_dtypes is not None and k in actual_dtypes:
            return _normalize_friendly_dtype(str(actual_dtypes[k]).strip().lower())
        return _normalize_friendly_dtype(str(np.asarray(arr).dtype).lower())

    if isinstance(basis_dtypes, Sequence) and not isinstance(basis_dtypes, (str, bytes)):
        if not basis_dtypes:
            return False
        norm_set = {_normalize_friendly_dtype(str(v).strip().lower()) for v in basis_dtypes}
        if array_key is not None:
            if array_key in actual_arrays and not isinstance(actual_arrays[array_key], StringArray):
                return (
                    norm_dt in norm_set and _arr_dt(array_key, actual_arrays[array_key]) == norm_dt
                )
            return norm_dt in norm_set
        actual_dt_set = {
            _arr_dt(k, a) for k, a in actual_arrays.items() if not isinstance(a, StringArray)
        }
        if len(actual_dt_set) > 1:
            return norm_dt in norm_set and actual_dt_set <= norm_set
        return norm_dt in norm_set and len(norm_set) == 1
    if not isinstance(basis_dtypes, Mapping) or not basis_dtypes:
        return False
    if array_key is not None:
        if array_key in basis_dtypes:
            exp_dt = _normalize_friendly_dtype(str(basis_dtypes[array_key]).strip().lower())
        elif len(basis_dtypes) == 1 and len(actual_arrays) == 1:
            exp_dt = _normalize_friendly_dtype(
                str(next(iter(basis_dtypes.values()))).strip().lower()
            )
        else:
            return False
        if exp_dt != norm_dt:
            return False
        if (
            array_key in actual_arrays
            and not isinstance(actual_arrays[array_key], StringArray)
            and _arr_dt(array_key, actual_arrays[array_key]) != norm_dt
        ):
            return False
        for k, arr in actual_arrays.items():
            if isinstance(arr, StringArray):
                continue
            arr_dt = _arr_dt(k, arr)
            if k in basis_dtypes:
                if _normalize_friendly_dtype(str(basis_dtypes[k]).strip().lower()) != arr_dt:
                    return False
            elif len(basis_dtypes) != 1 and len(actual_arrays) > 1 and arr_dt in _FLOAT_EPS:
                return False
        return True
    for k, v in basis_dtypes.items():
        if _normalize_friendly_dtype(str(v).strip().lower()) != norm_dt:
            return False
        if k in actual_arrays and not isinstance(actual_arrays[k], StringArray):
            arr_dt = _arr_dt(k, actual_arrays[k])
            if arr_dt != norm_dt:
                return False
    for k, arr in actual_arrays.items():
        if k not in basis_dtypes and len(basis_dtypes) != 1 and len(actual_arrays) > 1:
            return False
        if not isinstance(arr, StringArray):
            arr_dt = _arr_dt(k, arr)
            if arr_dt != norm_dt:
                return False
    return True


def _basis_run_order_ok(
    run_id: str,
    *,
    runs_by_id: Mapping[str, Any] | None,
    catalog_dir: Path | None,
    cell_earliest_ts: str | None,
) -> bool:
    if not run_id:
        return False
    run_obj = runs_by_id.get(run_id) if isinstance(runs_by_id, Mapping) else None
    if run_obj is None and catalog_dir is not None and catalog_dir.exists():
        try:
            from bathos.query import get_run

            run_obj = get_run(
                run_id, catalog_dir=catalog_dir, allow_cool_fallback=True, include_superseded=True
            )
        except Exception:
            run_obj = None
    if run_obj is None:
        return runs_by_id is None and catalog_dir is None
    status = getattr(run_obj, "status", None)
    if status != "completed":
        return False
    if not cell_earliest_ts:
        return True
    first = basis_started_first(run_obj)
    if first is not None:
        return first
    basis_ts = getattr(run_obj, "timestamp", None)
    return not (basis_ts and str(basis_ts) > str(cell_earliest_ts))


def _is_non_bool_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def evaluate_g11_cell_tolerances(
    store: ParityStore,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any],
    cell: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    floor_cache: dict[str, dict[str, Any]] | None = None,
    runs_by_id: Mapping[str, Any] | None = None,
    catalog_dir: Path | None = None,
    cell_earliest_ts: str | None = None,
    actual_dtypes: Mapping[str, str] | None = None,
    array_key: str | None = None,
) -> dict[str, Any]:
    """Enforce G11 tolerance basis verification, reference-only floor, and floor_multiple."""
    basis = str(tol.get("basis", "")).strip()
    tol_id = str(tol.get("id", "<unknown>"))
    if basis == "static_error_bound":
        raise ParityValidationError(
            _issue(
                "G11_NOT_SUPPORTED",
                f"tolerance[{tol_id}].basis",
                "static_error_bound is not_supported",
            )
        )
    if basis == "published_precision":
        be = tol.get("basis_evidence")
        if not isinstance(be, Mapping):
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        has_source = any(
            isinstance(be.get(k), str) and bool(be[k].strip()) for k in ("citation", "source")
        )
        has_artifact = any(
            isinstance(be.get(k), str) and bool(be[k].strip()) for k in ("run_id", "dump_sha256")
        )
        has_bound = any(k in be for k in ("unit", "max_atol", "max_rtol", "decimal_places"))
        if not ((has_source and has_bound) or has_artifact):
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

        cell_tier = str(cell.get("data_tier", "")).strip()
        basis_tier = str(be.get("data_tier", "")).strip()
        if (
            basis_tier
            and cell_tier
            and DATA_TIER_RANK.get(basis_tier, -1) < DATA_TIER_RANK.get(cell_tier, 999)
        ):
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

        atol = float(tol.get("atol", 0.0))
        rtol = float(tol.get("rtol", 0.0))

        # Validate unit / decimal_places / max_atol / max_rtol bounds
        bound_atol: float | None = None
        bound_rtol: float | None = None
        if "max_atol" in be:
            if not _is_non_bool_finite_number(be["max_atol"]) or float(be["max_atol"]) < 0.0:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            bound_atol = float(be["max_atol"])
        if "max_rtol" in be:
            if not _is_non_bool_finite_number(be["max_rtol"]) or float(be["max_rtol"]) < 0.0:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            bound_rtol = float(be["max_rtol"])
        if "unit" in be:
            u = be["unit"]
            if isinstance(u, str):
                if not u.strip():
                    return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            elif _is_non_bool_finite_number(u) and float(u) > 0.0:
                if bound_atol is None:
                    bound_atol = float(u)
            else:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        if "decimal_places" in be:
            dp = be["decimal_places"]
            if isinstance(dp, bool) or not isinstance(dp, int) or dp < 0:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            dp_unit = 10.0 ** (-int(dp))
            if bound_atol is None:
                bound_atol = dp_unit

        run_id = str(be.get("run_id") or "").strip()
        if run_id:
            try:
                safe_rid = validate_safe_store_segment(run_id, "basis_evidence.run_id")
            except ValueError:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            basis_json = store.root / "basis_evidence" / f"{safe_rid}.json"
            if basis_json.exists():
                try:
                    b_data = json.loads(basis_json.read_text(encoding="utf-8"))
                except (ValueError, UnicodeDecodeError, OSError):
                    return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
                if not isinstance(b_data, Mapping) or str(b_data.get("run_id") or "") != run_id:
                    return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
                if not _basis_run_order_ok(
                    run_id,
                    runs_by_id=runs_by_id,
                    catalog_dir=catalog_dir,
                    cell_earliest_ts=cell_earliest_ts,
                ):
                    return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
                for bk in ("max_atol", "floor_atol", "unit"):
                    if (
                        bk in b_data
                        and _is_non_bool_finite_number(b_data[bk])
                        and float(b_data[bk]) >= 0.0
                        and bound_atol is None
                    ):
                        bound_atol = float(b_data[bk])
                for bk in ("max_rtol", "floor_rtol"):
                    if (
                        bk in b_data
                        and _is_non_bool_finite_number(b_data[bk])
                        and float(b_data[bk]) >= 0.0
                        and bound_rtol is None
                    ):
                        bound_rtol = float(b_data[bk])

        if (bound_atol is not None and atol > bound_atol + 1e-18) or (
            bound_rtol is not None and rtol > bound_rtol + 1e-18
        ):
            raise ParityValidationError(
                _issue(
                    "G11_TOLERANCE_EXCEEDS_FLOOR",
                    f"tolerance[{tol_id}]",
                    f"published_precision tolerance (atol={atol}, rtol={rtol}) exceeds declared bound ({bound_atol}, {bound_rtol})",
                )
            )
        return {"verdict": None, "flags": [], "floor": None}

    if basis != "decomposition_floor":
        return {"verdict": None, "flags": [], "floor": None}

    be = tol.get("basis_evidence")
    if not isinstance(be, Mapping):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    # Check basis tier & shape/dtype coverage against citing cell
    cell_tier = str(cell.get("data_tier", "")).strip()
    basis_tier = str(be.get("data_tier", "")).strip()
    if not basis_tier or (
        cell_tier and DATA_TIER_RANK.get(basis_tier, -1) < DATA_TIER_RANK.get(cell_tier, 999)
    ):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    basis_shapes = be.get("shapes")
    if not basis_shapes or (ours_arrays and not _shapes_cover(basis_shapes, ours_arrays)):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    dtype_raw = str(tol.get("dtype", "float32")).strip().lower()
    norm_dt = _normalize_friendly_dtype(dtype_raw)
    be_dtypes = be.get("dtypes")
    if be_dtypes is not None and not _dtypes_cover(
        be_dtypes, norm_dt, ours_arrays, actual_dtypes=actual_dtypes, array_key=array_key
    ):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    # Measure reference-arm floor ONLY from verified basis_evidence/<run_id>.json or sealed_dump.v1
    dump_sha = str(be.get("dump_sha256") or "").strip()
    run_id = str(be.get("run_id") or "").strip()
    case = str(be.get("case") or "").strip() or None
    if not run_id and not dump_sha:
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    basis_json: Path | None = None
    if run_id:
        try:
            safe_rid = validate_safe_store_segment(run_id, "basis_evidence.run_id")
        except ValueError:
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        basis_json = store.root / "basis_evidence" / f"{safe_rid}.json"

    cache_key = f"{dump_sha}:{case or ''}:{run_id}"
    measured: dict[str, Any] | None = (
        floor_cache.get(cache_key) if floor_cache is not None else None
    )
    if measured is None:
        if basis_json is not None and basis_json.exists():
            try:
                loaded_b = json.loads(basis_json.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError, OSError):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            if not isinstance(loaded_b, Mapping):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            if (
                str(loaded_b.get("run_id") or "") != run_id
                or loaded_b.get("has_f64_arm") is not True
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            b_tier = str(loaded_b.get("data_tier") or "").strip()
            if not b_tier or (
                cell_tier and DATA_TIER_RANK.get(b_tier, -1) < DATA_TIER_RANK.get(cell_tier, 999)
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            b_shapes = loaded_b.get("shapes")
            if not b_shapes or (ours_arrays and not _shapes_cover(b_shapes, ours_arrays)):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            b_dtypes = loaded_b.get("dtypes")
            if b_dtypes is None or not _dtypes_cover(
                b_dtypes, norm_dt, ours_arrays, actual_dtypes=actual_dtypes, array_key=array_key
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            if (
                not _is_non_bool_finite_number(loaded_b.get("floor_atol"))
                or float(loaded_b["floor_atol"]) < 0.0
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            if (
                not _is_non_bool_finite_number(loaded_b.get("floor_rtol"))
                or float(loaded_b["floor_rtol"]) < 0.0
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            if not _basis_run_order_ok(
                run_id,
                runs_by_id=runs_by_id,
                catalog_dir=catalog_dir,
                cell_earliest_ts=cell_earliest_ts,
            ):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            measured = dict(loaded_b)
        elif dump_sha:
            try:
                measured = _measure_ref_arm_floor_from_dump(store, dump_sha256=dump_sha, case=case)
            except SealedDumpError as exc:
                err_s = str(exc)
                flags_fail = ["basis_insufficient"]
                if "legacy_npz_unverified_input_quantization" in err_s:
                    flags_fail.append("legacy_npz_unverified_input_quantization")
                elif "input_quantization_confounded" in err_s:
                    flags_fail.append("input_quantization_confounded")
                return {"verdict": "fail", "flags": sorted(set(flags_fail)), "floor": None}
            man_raw = measured.get("manifest")
            man = man_raw if isinstance(man_raw, Mapping) else {}
            man_schema = man.get("schema_version") or man.get("schema")
            if man_schema != "sealed_dump.v1" or not measured.get("has_f64_arm"):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        else:
            # Neither basis_evidence/<run_id>.json nor sealed_dump.v1 exists -> fail closed!
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        if floor_cache is not None:
            floor_cache[cache_key] = _without_arrays(measured)

    if not measured.get("has_f64_arm"):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    if not _is_non_bool_finite_number(measured.get("floor_atol")) or not _is_non_bool_finite_number(
        measured.get("floor_rtol")
    ):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
    floor_atol = float(measured["floor_atol"])
    floor_rtol = float(measured["floor_rtol"])
    eps_dtype = float(_FLOAT_EPS.get(norm_dt, 2.0**-23))

    mult_raw = (
        use.get("floor_multiple")
        if use.get("floor_multiple") is not None
        else tol.get("floor_multiple")
    )
    floor_multiple = float(mult_raw) if mult_raw is not None else _DEFAULT_FLOOR_MULTIPLE
    max_atol = floor_multiple * max(floor_atol, eps_dtype)
    max_rtol = floor_multiple * max(floor_rtol, eps_dtype)

    atol = float(tol.get("atol", 0.0))
    rtol = float(tol.get("rtol", 0.0))
    if atol > max_atol + 1e-18 or rtol > max_rtol + 1e-18:
        raise ParityValidationError(
            _issue(
                "G11_TOLERANCE_EXCEEDS_FLOOR",
                f"tolerance[{tol_id}]",
                f"declared tolerance (atol={atol}, rtol={rtol}) exceeds {floor_multiple}x max(ref_floor=({floor_atol}, {floor_rtol}), eps={eps_dtype}) = ({max_atol}, {max_rtol})",
            )
        )

    return {
        "verdict": None,
        "flags": [],
        "floor": {
            "floor_atol": floor_atol,
            "floor_rtol": floor_rtol,
            "eps": eps_dtype,
            "floor_multiple": floor_multiple,
        },
    }


def resolve_precision_amplification(
    store: ParityStore,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None,
    manifests: Sequence[Mapping[str, Any]],
    floor_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check whether reference-arm float precision floor triggers precision_amplification fallback_use."""
    pa = use.get("precision_amplification")
    if str(use.get("parity_kind", "")) != "within_tolerance" or not isinstance(pa, Mapping):
        return {
            "triggered": False,
            "unused_fallback": False,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
            "confounded": False,
            "confound_flag": None,
        }

    # Find sealed dump sha from basis_evidence or cell manifest
    dump_sha = ""
    case: str | None = None
    if isinstance(tol, Mapping) and isinstance(tol.get("basis_evidence"), Mapping):
        be = tol["basis_evidence"]
        dump_sha = str(be.get("dump_sha256") or "")
        case = str(be.get("case") or "") or None
    if not dump_sha:
        for m in manifests:
            if m.get("reference_dump_sha256"):
                dump_sha = str(m["reference_dump_sha256"])
                break

    if not dump_sha:
        return {
            "triggered": False,
            "unused_fallback": True,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
            "confounded": False,
            "confound_flag": None,
            "reason": "no_sealed_dump",
        }

    cache_key = f"pa:{dump_sha}:{case or ''}"
    measured = floor_cache.get(cache_key) if floor_cache is not None else None
    if measured is None:
        try:
            measured = _measure_ref_arm_floor_from_dump(store, dump_sha256=dump_sha, case=case)
        except SealedDumpError as exc:
            err_s = str(exc)
            cflag = (
                "legacy_npz_unverified_input_quantization"
                if "legacy_npz_unverified_input_quantization" in err_s
                else "input_quantization_confounded"
            )
            return {
                "triggered": False,
                "unused_fallback": False,
                "effective_use": use,
                "fallback_from": None,
                "incompatibility_class": None,
                "confounded": True,
                "confound_flag": cflag,
                "error": err_s,
            }
        if floor_cache is not None:
            floor_cache[cache_key] = _without_arrays(measured)

    if not measured.get("has_f64_arm"):
        return {
            "triggered": False,
            "unused_fallback": True,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
            "confounded": False,
            "confound_flag": None,
            "no_f64_arm": True,
        }

    dtype_raw = (
        str(tol.get("dtype", "float32") if isinstance(tol, Mapping) else "float32").strip().lower()
    )
    norm_dt = _normalize_friendly_dtype(dtype_raw)
    eps_dtype = float(_FLOAT_EPS.get(norm_dt, 2.0**-23))
    max_ut_map = pa.get("max_useful_tolerance") or {}
    ut_spec = (
        max_ut_map.get(dtype_raw) or max_ut_map.get(norm_dt) or next(iter(max_ut_map.values()), {})
    )
    max_atol = float(ut_spec.get("atol", math.inf))
    max_rtol = float(ut_spec.get("rtol", math.inf))
    floor_atol = float(measured["floor_atol"] or 0.0)
    floor_rtol = float(measured["floor_rtol"] or 0.0)

    if max(floor_atol, eps_dtype) > max_atol or max(floor_rtol, eps_dtype) > max_rtol:
        fb = pa.get("fallback_use")
        if isinstance(fb, Mapping):
            return {
                "triggered": True,
                "unused_fallback": False,
                "effective_use": dict(fb),
                "fallback_from": "within_tolerance",
                "incompatibility_class": "precision_amplification",
                "confounded": False,
                "confound_flag": None,
                "floor_atol": floor_atol,
                "floor_rtol": floor_rtol,
            }

    return {
        "triggered": False,
        "unused_fallback": True,
        "effective_use": use,
        "fallback_from": None,
        "incompatibility_class": None,
        "confounded": False,
        "confound_flag": None,
        "floor_atol": floor_atol,
        "floor_rtol": floor_rtol,
    }


# ---------------------------------------------------------------------------
# G12: Plugin Subprocess Runner & Stored Metric Recomputation Check
# ---------------------------------------------------------------------------


def validate_metric_source_ast(
    source_text: str,
    *,
    requires_scipy: bool = False,
    field: str = "use.metric.impl",
) -> None:
    """Enforce closed import allowlist and hardened AST dunder/frame/format blocklist."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        raise ParityValidationError(
            _issue("G12_PLUGIN_UNSAFE_AST", field, f"metric syntax error: {exc}")
        ) from exc
    allowed_roots = _METRIC_ALLOWED_STDLIB | {"numpy"} | ({"scipy"} if requires_scipy else set())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in allowed_roots:
                    raise ParityValidationError(
                        _issue(
                            "G12_PLUGIN_DISALLOWED_IMPORT",
                            field,
                            f"disallowed import {alias.name!r}",
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module:
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_DISALLOWED_IMPORT",
                        field,
                        "relative imports are forbidden in metrics",
                    )
                )
            root = node.module.split(".", 1)[0]
            if root not in allowed_roots:
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_DISALLOWED_IMPORT",
                        field,
                        f"disallowed import from {node.module!r}",
                    )
                )
        elif isinstance(node, ast.Attribute):
            if (
                (node.attr.startswith("__") and node.attr.endswith("__"))
                or node.attr.startswith(_METRIC_BANNED_ATTR_PREFIXES)
                or node.attr in _METRIC_BANNED_ATTR_EXACT
            ):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_UNSAFE_AST",
                        field,
                        f"disallowed attribute access '.{node.attr}'",
                    )
                )
        elif isinstance(node, ast.Name):
            if node.id in _METRIC_BANNED_NAMES or (
                node.id.startswith("__") and node.id.endswith("__")
            ):
                raise ParityValidationError(
                    _issue("G12_PLUGIN_UNSAFE_AST", field, f"disallowed identifier {node.id!r}")
                )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__") and node.name.endswith("__"):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_UNSAFE_AST",
                        field,
                        f"disallowed dunder definition {node.name!r}",
                    )
                )
        elif isinstance(node, ast.arg):
            if node.arg.startswith("__") and node.arg.endswith("__"):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_UNSAFE_AST", field, f"disallowed dunder argument {node.arg!r}"
                    )
                )
        elif isinstance(node, ast.JoinedStr):
            for fv in node.values:
                if isinstance(fv, ast.FormattedValue) and fv.format_spec is not None:
                    for sub in ast.walk(fv.format_spec):
                        if isinstance(sub, (ast.Attribute, ast.Subscript)):
                            raise ParityValidationError(
                                _issue(
                                    "G12_PLUGIN_UNSAFE_AST",
                                    field,
                                    "attribute/subscript in f-string format_spec is forbidden",
                                )
                            )


def _git_toplevel_and_remotes(path: Path) -> tuple[Path | None, set[str]]:
    top: Path | None = None
    remotes: set[str] = set()
    probe = path if path.is_dir() else path.parent
    if not probe.exists():
        return None, remotes
    try:
        res = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            top = Path(res.stdout.strip()).resolve()
    except OSError:
        return None, remotes
    if top is not None:
        try:
            r2 = subprocess.run(
                ["git", "-C", str(top), "remote", "-v"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if r2.returncode == 0:
                for line in r2.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        norm = normalize_repo_url(parts[1])
                        if norm:
                            remotes.add(norm)
        except OSError:
            pass
    return top, remotes


def _is_stdlib_or_site_path(p: Path) -> bool:
    s = str(p)
    return (
        "site-packages" in s
        or "dist-packages" in s
        or s.startswith(sys.prefix)
        or s.startswith(sys.base_prefix)
    )


def collect_forbidden_metric_roots(
    *,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> tuple[set[Path], set[Path], set[tuple[int, int]], set[str], set[str]]:
    """Collect forbidden (dirs, files, inodes, sha256s, git_remotes) for file_pinned metric isolation."""
    forbidden_dirs: set[Path] = set()
    forbidden_files: set[Path] = set()
    forbidden_inodes: set[tuple[int, int]] = set()
    forbidden_shas: set[str] = {
        str(s).strip().lower() for s in evidence_script_shas if str(s).strip()
    }
    forbidden_remotes: set[str] = set()

    def _add_file(fp: Path) -> None:
        try:
            res = fp.resolve(strict=True)
        except OSError:
            return
        forbidden_files.add(res)
        try:
            st = res.stat()
            forbidden_inodes.add((st.st_dev, st.st_ino))
        except OSError:
            pass
        if res.is_file():
            with contextlib.suppress(OSError):
                forbidden_shas.add(hashlib.sha256(res.read_bytes()).hexdigest())

    for raw_ep in evidence_script_paths:
        ep = Path(raw_ep)
        _add_file(ep)
        try:
            cur = ep.resolve().parent
        except OSError:
            cur = ep.parent
        forbidden_dirs.add(cur)
        while (cur / "__init__.py").is_file():
            forbidden_dirs.add(cur)
            if cur.parent == cur:
                break
            cur = cur.parent

    def _add_repo_spec(raw: str | Path) -> None:
        s = str(raw).strip()
        if not s:
            return
        if s.startswith("file://"):
            s = s[len("file://") :]
        cand = Path(s)
        if cand.exists():
            res = cand.resolve()
            if res.is_file():
                _add_file(res)
                res = res.parent
            forbidden_dirs.add(res)
            top, rems = _git_toplevel_and_remotes(res)
            if top is not None:
                forbidden_dirs.add(top)
            forbidden_remotes.update(rems)
        else:
            norm = normalize_repo_url(s)
            if norm:
                forbidden_remotes.add(norm)

    ws_env = os.environ.get("BTH_WORKSPACE_ROOT", "").strip()
    if ws_env:
        _add_repo_spec(ws_env)
    for item in target_repo_roots:
        _add_repo_spec(item)
    for item in reference_repo_roots:
        _add_repo_spec(item)

    lf_list: list[Mapping[str, Any]] = []
    if isinstance(loaded_files, Mapping):
        lf_list = [loaded_files]
    elif isinstance(loaded_files, Sequence):
        lf_list = [x for x in loaded_files if isinstance(x, Mapping)]
    for lf in lf_list:
        for mod_row in lf.get("modules") or ():
            if not isinstance(mod_row, Mapping):
                continue
            raw_p = mod_row.get("path")
            if isinstance(raw_p, str) and raw_p.strip():
                mp = Path(raw_p.strip()).expanduser()
                if mp.is_file() and not _is_stdlib_or_site_path(mp):
                    _add_file(mp)
                    m_sha = mod_row.get("sha256")
                    if isinstance(m_sha, str) and is_sha256_hex(m_sha.strip().lower()):
                        forbidden_shas.add(m_sha.strip().lower())

    return forbidden_dirs, forbidden_files, forbidden_inodes, forbidden_shas, forbidden_remotes


def _check_path_not_in_forbidden_roots(
    metric_path: Path,
    metric_bytes: bytes,
    *,
    forbidden: tuple[set[Path], set[Path], set[tuple[int, int]], set[str], set[str]],
    evidence_script_paths: Sequence[Path] = (),
) -> None:
    f_dirs, f_files, f_inodes, f_shas, f_remotes = forbidden
    resolved = metric_path.resolve(strict=True)
    root = next((d for d in (resolved, *resolved.parents) if d in f_dirs), None)
    if resolved in f_files or root is not None:
        where = f"is {resolved}, a file" if resolved in f_files else f"lies under {root}, a folder"
        named = [p for p in (Path(e).resolve() for e in evidence_script_paths) if root in p.parents]
        cause = ""
        if named and resolved not in f_files:
            cause = (
                f" That folder counts because it holds {named[0]}. A file named on the run's command "
                "line is the usual cause: each one makes its folder count, also a declaration or a "
                "data file. Keep the metric in a folder that holds none of them, or do not name the "
                "file there, and run again."
            )
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_BOUNDARY_VIOLATION",
                "use.metric.impl",
                f"file_pinned metric {resolved.name} {where} that belongs to the run's evidence, the "
                f"port or the reference.{cause}",
            )
        )
    st = resolved.stat()
    if (st.st_dev, st.st_ino) in f_inodes:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_BOUNDARY_VIOLATION",
                "use.metric.impl",
                f"file_pinned metric {resolved} shares inode with forbidden file",
            )
        )
    digest = hashlib.sha256(metric_bytes).hexdigest()
    if digest in f_shas:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_BOUNDARY_VIOLATION",
                "use.metric.impl",
                f"file_pinned metric {resolved} sha256 matches forbidden evidence/target/reference file",
            )
        )
    if f_remotes:
        _top, metric_remotes = _git_toplevel_and_remotes(resolved.parent)
        overlap = metric_remotes & f_remotes
        if overlap:
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_BOUNDARY_VIOLATION",
                    "use.metric.impl",
                    f"file_pinned metric {resolved} git remote {sorted(overlap)} matches target/reference checkout",
                )
            )


def resolve_file_pinned_metric_bytes(
    *,
    rel_file: str,
    expected_sha256: str,
    requires_scipy: bool = False,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> bytes:
    """Resolve, boundary-check, sha-verify, and AST-check a ``file_pinned`` metric."""
    exp_sha = expected_sha256.strip().lower()
    if not is_sha256_hex(exp_sha):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_INVALID_IMPL",
                "use.metric.impl",
                f"invalid sha256 pin {expected_sha256!r}",
            )
        )

    rel_parts = PurePosixPath(rel_file).parts
    if (
        not rel_file
        or rel_file.startswith("/")
        or "\\" in rel_file
        or not rel_file.endswith(".py")
        or any(p in ("", ".", "..") for p in rel_parts)
    ):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_INVALID_IMPL",
                "use.metric.impl",
                f"unsafe file_pinned path {rel_file!r}",
            )
        )

    metric_bytes: bytes
    if prefer_cas_metrics:
        if store is None or not store.has(exp_sha):
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_REFUSED",
                    "use.metric.impl",
                    f"file_pinned metric CAS blob {exp_sha} not found in store",
                )
            )
        metric_bytes = store.get_bytes(exp_sha)
    elif record_root is not None:
        root_res = record_root.resolve()
        cur = root_res
        for seg in rel_parts:
            cur = cur / seg
            try:
                st = cur.lstat()
            except OSError as exc:
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_REFUSED",
                        "use.metric.impl",
                        f"file_pinned metric missing: {cur} ({exc})",
                    )
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_BOUNDARY_VIOLATION",
                        "use.metric.impl",
                        f"file_pinned metric path contains symlink: {cur}",
                    )
                )
        resolved = cur.resolve(strict=True)
        if root_res not in resolved.parents:
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_INVALID_IMPL",
                    "use.metric.impl",
                    f"file_pinned path escapes record_root: {resolved}",
                )
            )
        metric_bytes = resolved.read_bytes()
        forbidden = collect_forbidden_metric_roots(
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            loaded_files=loaded_files,
        )
        _check_path_not_in_forbidden_roots(
            resolved, metric_bytes, forbidden=forbidden, evidence_script_paths=evidence_script_paths
        )
    elif store is not None and store.has(exp_sha):
        metric_bytes = store.get_bytes(exp_sha)
    else:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                f"cannot resolve file_pinned metric {rel_file!r}",
            )
        )

    actual_sha = hashlib.sha256(metric_bytes).hexdigest()
    if actual_sha != exp_sha:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                f"file_pinned metric sha256 mismatch: expected {exp_sha}, got {actual_sha}",
            )
        )
    try:
        src_text = metric_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_UNSAFE_AST",
                "use.metric.impl",
                f"file_pinned metric is not UTF-8: {exc}",
            )
        ) from exc
    validate_metric_source_ast(src_text, requires_scipy=requires_scipy)
    return metric_bytes


def derive_metric_seed(
    *,
    record_id: str,
    cell_id: str,
    metric_sha256: str,
    kwargs_sha256: str,
) -> int:
    """Derive deterministic 128-bit integer seed for stochastic declared metrics."""
    token = f"{record_id}:{cell_id}:{metric_sha256}:{kwargs_sha256}".encode()
    return int.from_bytes(hashlib.sha256(token).digest()[:16], "big")


def pool_arrays_for_use(
    raw_pairs: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
    *,
    pooling_layout: str = "concat_axis0",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Uniformly pool raw array maps across >= 1 runs preserving ND tensor axes."""
    if not raw_pairs:
        return {}, {}
    common_keys = sorted(set.intersection(*(set(o.keys()) & set(r.keys()) for o, r in raw_pairs)))
    if not common_keys:
        raise ValueError("no common array keys across pooled runs")
    pooled_ours: dict[str, Any] = {}
    pooled_ref: dict[str, Any] = {}
    for k in common_keys:
        o_parts = [o[k] for o, _r in raw_pairs]
        r_parts = [r[k] for _o, r in raw_pairs]
        for side_name, parts, out_map in (
            ("ours", o_parts, pooled_ours),
            ("ref", r_parts, pooled_ref),
        ):
            if all(isinstance(p, StringArray) for p in parts):
                out_map[k] = StringArray.from_sequence([s for p in parts for s in p.to_list()])
            elif any(isinstance(p, StringArray) for p in parts):
                raise ValueError(f"mixed StringArray and numeric arrays for {side_name}.{k}")
            else:
                arrs = [np.asarray(p) for p in parts]
                if pooling_layout == "stack_axis0":
                    ref_shape = arrs[0].shape
                    if any(a.shape != ref_shape for a in arrs[1:]):
                        raise ValueError(f"stack_axis0 shape mismatch for {side_name}.{k}")
                    out_map[k] = np.stack(arrs, axis=0)
                else:
                    if any(a.ndim < 1 for a in arrs):
                        raise ValueError(f"concat_axis0 requires ndim >= 1 for {side_name}.{k}")
                    tail_shape = arrs[0].shape[1:]
                    if any(a.ndim != arrs[0].ndim or a.shape[1:] != tail_shape for a in arrs[1:]):
                        raise ValueError(
                            f"concat_axis0 trailing shape mismatch for {side_name}.{k}"
                        )
                    out_map[k] = np.concatenate(arrs, axis=0)
    return pooled_ours, pooled_ref


def _compute_ref_scale(
    ref_arrays: Mapping[str, Any],
    *,
    mask_keys: Collection[str] = (),
) -> float:
    mask_set = set(mask_keys)
    scales: list[float] = []
    for k in sorted(ref_arrays):
        if k in mask_set:
            continue
        arr = np.asarray(ref_arrays[k])
        if arr.dtype.kind == "b" or not np.issubdtype(arr.dtype, np.number):
            continue
        if np.issubdtype(arr.dtype, np.complexfloating):
            f = np.abs(arr).astype(np.float64, copy=False)
        else:
            f = arr.astype(np.float64, copy=False)
        if f.size == 0 or not np.all(np.isfinite(f)):
            continue
        scales.append(float(np.sqrt(np.mean(f * f))))
    return max(scales) if scales else 0.0


def run_plugin_metric_subprocess(
    *,
    impl: str,
    metric_id: str,
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    kwargs: Mapping[str, Any] | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    metric_spec: Mapping[str, Any] | None = None,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    record_id: str = "",
    cell_id: str = "",
    parity_mode: str = "confirmatory",
    require_ci: bool = True,
    require_p_value: bool = False,
) -> dict[str, Any]:
    """Execute a declared entry_point or file_pinned metric in a two-phase hardened Python subprocess."""
    spec_dict: dict[str, Any] = dict(metric_spec or {})
    spec_dict.setdefault("id", metric_id)
    spec_dict.setdefault("impl", impl)
    issues: list[ValidationIssue] = []
    parsed = parse_use_metric_spec(
        spec_dict, parity_mode=parity_mode, prefix="use.metric", issues=issues
    )
    if issues:
        raise ParityValidationError(issues)

    source_kind = str(parsed["source"])
    requires_scipy = bool(parsed["requires_scipy"])
    stochastic = bool(parsed["stochastic"])
    declared_kwargs = dict(parsed["kwargs"])
    kwargs_sha = str(parsed["kwargs_sha256"])
    effective_kwargs = {**dict(kwargs or {}), **declared_kwargs}

    metric_bytes: bytes | None = None
    if source_kind == "file_pinned":
        metric_bytes = resolve_file_pinned_metric_bytes(
            rel_file=str(parsed["file"]),
            expected_sha256=str(parsed["sha256"]),
            requires_scipy=requires_scipy,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            loaded_files=loaded_files,
        )
        metric_sha = str(parsed["sha256"])
    else:
        metric_sha = str(parsed["sha256"])

    seed_val: int | None = None
    if stochastic:
        seed_val = derive_metric_seed(
            record_id=record_id,
            cell_id=cell_id,
            metric_sha256=metric_sha,
            kwargs_sha256=kwargs_sha,
        )

    sanitized_env = {k: os.environ[k] for k in _PLUGIN_ENV_ALLOWLIST if k in os.environ}
    sanitized_env["OMP_NUM_THREADS"] = "1"
    sanitized_env["OPENBLAS_NUM_THREADS"] = "1"
    sanitized_env["MKL_NUM_THREADS"] = "1"
    sanitized_env["NUMEXPR_NUM_THREADS"] = "1"
    sanitized_env["PYTHONHASHSEED"] = "0"

    with tempfile.TemporaryDirectory(prefix="bth_plugin_") as tmp_dir:
        tmp = Path(tmp_dir)
        ours_p = tmp / "ours.npz"
        ref_p = tmp / "ref.npz"
        cfg_p = tmp / "req.json"
        ours_p.write_bytes(encode_npz(dict(ours_arrays)))
        ref_p.write_bytes(encode_npz(dict(ref_arrays)))
        staged_metric_p: Path | None = None
        if metric_bytes is not None:
            staged_metric_p = tmp / "staged_metric.py"
            staged_metric_p.write_bytes(metric_bytes)

        req_payload: dict[str, Any] = {
            "source_kind": source_kind,
            "module_name": str(parsed["module"]),
            "attr_name": str(parsed["attr"]),
            "metric_id": metric_id,
            "expected_sha256": metric_sha,
            "package": str(parsed["package_raw"] or parsed["package"]),
            "version": str(parsed["version"]),
            "entry_point": str(parsed["entry_point"]),
            "wheel_sha256": str(parsed["wheel_sha256"]),
            "requires_scipy": requires_scipy,
            "stochastic": stochastic,
            "parity_mode": parity_mode,
            "ours_npz": str(ours_p),
            "ref_npz": str(ref_p),
            "kwargs": effective_kwargs,
        }
        if staged_metric_p is not None:
            req_payload["metric_file_path"] = str(staged_metric_p)
        if seed_val is not None:
            req_payload["seed"] = seed_val

        cfg_p.write_text(json.dumps(req_payload), encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-E", "-s", "-P", "-c", _PLUGIN_CHILD_CODE, str(cfg_p)],
                capture_output=True,
                text=True,
                env=sanitized_env,
                cwd=str(tmp),
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_REFUSED",
                    "use.metric.impl",
                    f"plugin metric {impl!r} timed out after 30s",
                )
            ) from exc

    if proc.returncode != 0:
        err_code = "G12_PLUGIN_REFUSED"
        err_msg = (
            proc.stdout.strip()
            or proc.stderr.strip()
            or f"plugin subprocess failed with code {proc.returncode}"
        )
        try:
            err_obj = json.loads(proc.stdout)
            if isinstance(err_obj, Mapping) and err_obj.get("error"):
                err_msg = str(err_obj["error"])
                if isinstance(err_obj.get("error_code"), str) and err_obj["error_code"].strip():
                    err_code = str(err_obj["error_code"]).strip()
        except ValueError:
            pass
        raise ParityValidationError(_issue(err_code, "use.metric.impl", err_msg))

    try:
        out = json.loads(proc.stdout)
    except ValueError as exc:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                f"plugin metric produced invalid JSON: {exc}",
            )
        ) from exc
    if not isinstance(out, Mapping) or not isinstance(out.get("result"), Mapping):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                "plugin metric output missing 'result' dict",
            )
        )
    res = dict(out["result"])
    if res.get("undefined") is True:
        reason = res.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_REFUSED",
                    "use.metric.impl",
                    "plugin metric returned undefined=true without non-empty reason",
                )
            )
        res.setdefault("plugin_metric", True)
        res.setdefault("metric_id", metric_id)
        return res

    if "value" not in res or not _is_non_bool_finite_number(res["value"]):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                "plugin metric result missing finite 'value'",
            )
        )
    if require_ci:
        for req_key in ("ci_low", "ci_high"):
            if req_key not in res or not _is_non_bool_finite_number(res[req_key]):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_REFUSED",
                        "use.metric.impl",
                        f"plugin metric result missing finite {req_key!r}",
                    )
                )
    elif ("ci_low" in res and res["ci_low"] is not None) or (
        "ci_high" in res and res["ci_high"] is not None
    ):
        for req_key in ("ci_low", "ci_high"):
            if req_key not in res or not _is_non_bool_finite_number(res[req_key]):
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_REFUSED",
                        "use.metric.impl",
                        f"plugin metric partial interval missing finite {req_key!r}",
                    )
                )
    if (
        res.get("ci_low") is not None
        and res.get("ci_high") is not None
        and float(res["ci_low"]) > float(res["ci_high"])
    ):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED", "use.metric.impl", "plugin metric returned ci_low > ci_high"
            )
        )
    if require_p_value and (
        res.get("p_value") is None or not _is_non_bool_finite_number(res["p_value"])
    ):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric.impl",
                "plugin metric missing finite p_value required for holm",
            )
        )
    if (
        "p_value" in res
        and res["p_value"] is not None
        and (
            not _is_non_bool_finite_number(res["p_value"])
            or not (0.0 <= float(res["p_value"]) <= 1.0)
        )
    ):
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED", "use.metric.impl", "plugin metric returned invalid p_value"
            )
        )
    res.setdefault("plugin_metric", True)
    res.setdefault("metric_id", metric_id)
    return res


def check_stored_metric_mismatch(
    witnesses: Mapping[str, Any] | None,
    recomputed: Mapping[str, Any],
) -> bool:
    """Return True if stored witness metric_values disagree with grader-recomputed metric values."""
    if not isinstance(witnesses, Mapping):
        return False
    stored = witnesses.get("metric_values")
    if not isinstance(stored, Mapping):
        return False
    for k, s_val in stored.items():
        if k not in recomputed:
            continue
        r_val = recomputed[k]
        if (
            isinstance(s_val, (int, float))
            and not isinstance(s_val, bool)
            and isinstance(r_val, (int, float))
            and not isinstance(r_val, bool)
        ):
            if math.isfinite(float(s_val)) and math.isfinite(float(r_val)):
                if not math.isclose(float(s_val), float(r_val), rel_tol=1e-6, abs_tol=1e-9):
                    return True
            elif float(s_val) != float(r_val):
                return True
    return False


# ---------------------------------------------------------------------------
# G10 Non-Exact Evaluation (Association, Distributional) & Holm Multiplicity
# ---------------------------------------------------------------------------


def _flatten_pair(
    ours_arrays: Mapping[str, Any], ref_arrays: Mapping[str, Any]
) -> tuple[np.ndarray, np.ndarray]:
    keys = sorted(set(ours_arrays) & set(ref_arrays))
    if not keys:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)
    o_parts = [np.asarray(ours_arrays[k]).ravel() for k in keys]
    r_parts = [np.asarray(ref_arrays[k]).ravel() for k in keys]
    return np.concatenate(o_parts), np.concatenate(r_parts)


def _eval_builtin_metric_result(
    *,
    parity_kind: str,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    alpha: float,
) -> AssociationComparisonResult | DistributionalComparisonResult:
    o_flat, r_flat = _flatten_pair(ours_arrays, ref_arrays)
    metric_id, impl = _metric_id_and_impl(use)
    fn_name = impl.split("@", 1)[0].split(":")[-1].strip().lower()

    if parity_kind == "association":
        thr = float(_threshold_scalar(use) or 0.0)
        method = "spearman"
        if "pearson" in fn_name or "pearson" in metric_id:
            method = "pearson"
        elif "kendall" in fn_name or "kendall" in metric_id:
            method = "kendall"
        ci_method = str(use.get("interval") or "").strip().lower() or None
        if ci_method in {"plugin", "none", ""}:
            ci_method = None
        if fn_name == "compare_pearson":
            return compare_pearson(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        if fn_name == "compare_spearman":
            return compare_spearman(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        if fn_name == "compare_kendall":
            return compare_kendall(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        return compare_association(
            o_flat, r_flat, method=method, alpha=alpha, threshold=thr, ci_method=ci_method
        )

    if parity_kind == "distributional":
        delta = float(use["delta"])
        proc = str(use.get("procedure") or "ci_within_margin").strip().lower()
        if fn_name == "compare_tost" or proc == "tost":
            return compare_tost(o_flat, r_flat, delta=delta, alpha=alpha)
        if fn_name == "compare_ci_within_margin" or proc == "ci_within_margin":
            return compare_ci_within_margin(o_flat, r_flat, delta=delta, alpha=alpha)
        return compare_distributional(o_flat, r_flat, procedure=proc, delta=delta, alpha=alpha)

    raise ParityValidationError(
        _issue(
            "G10_UNSUPPORTED_KIND", "use.parity_kind", f"unsupported non-exact kind {parity_kind!r}"
        )
    )


def verify_entry_point_metric_installed(
    metric_spec: Mapping[str, Any],
    *,
    parity_mode: str = "confirmatory",
) -> None:
    """Verify an ``entry_point`` metric distribution, origin, RECORD, and editable policy."""
    import importlib.metadata
    import importlib.util

    from packaging.utils import canonicalize_name
    from packaging.version import Version

    parsed = parse_use_metric_spec(metric_spec, parity_mode=parity_mode, prefix="use.metric")
    if parsed["source"] != "entry_point":
        return
    pkg_decl = str(parsed["package_raw"] or parsed["package"] or "").partition("[")[0].strip()
    ver_decl = str(parsed["version"] or "").strip()
    ep_decl = str(parsed["entry_point"] or parsed["id"] or "").strip()
    mod_name = str(parsed["module"] or "").strip()
    attr_name = str(parsed["attr"] or "").strip()
    expected_sha = str(parsed["sha256"] or "").strip().lower()
    wheel_sha_decl = str(parsed["wheel_sha256"] or "").strip().lower()

    matches = []
    for ep in importlib.metadata.entry_points(group="bathos.parity_metrics"):
        if ep.dist is None:
            continue
        ep_mod, _, ep_attr = str(getattr(ep, "value", "")).partition(":")
        ep_attr = ep_attr.split()[0] if ep_attr else ""
        if pkg_decl:
            dist_name = canonicalize_name(str(ep.dist.metadata.get("Name") or ""))
            if dist_name != canonicalize_name(pkg_decl):
                continue
        if ver_decl:
            try:
                if Version(str(ep.dist.version)) != Version(ver_decl):
                    continue
            except Exception:
                continue
        if ep_decl and (pkg_decl or metric_spec.get("entry_point")) and ep.name != ep_decl:
            continue
        if mod_name and ep_mod.strip() != mod_name:
            continue
        if attr_name and ep_attr.strip() != attr_name:
            continue
        matches.append(ep)
    if len(matches) != 1:
        raise ParityValidationError(
            _issue(
                "METRIC_PLUGIN_UNAVAILABLE",
                "use.metric",
                f"entry_point {ep_decl!r} ({pkg_decl}=={ver_decl}) unavailable or ambiguous (matches={len(matches)})",
            )
        )
    ep = matches[0]
    dist = ep.dist
    if dist is None:
        raise ParityValidationError(
            _issue(
                "METRIC_PLUGIN_UNAVAILABLE",
                "use.metric",
                f"entry_point {ep_decl!r} has no distribution",
            )
        )
    ep_mod_name = str(ep.value).partition(":")[0].strip()
    spec = importlib.util.find_spec(ep_mod_name)
    if spec is None or spec.origin is None:
        raise ParityValidationError(
            _issue(
                "METRIC_PLUGIN_UNAVAILABLE",
                "use.metric",
                f"entry_point module {ep_mod_name!r} has no origin",
            )
        )
    origin = Path(spec.origin).resolve(strict=True)
    dist_root = Path(str(dist.locate_file(""))).resolve(strict=True)
    dist_files = {(dist_root / str(f)).resolve() for f in (dist.files or ())}
    if origin not in dist_files:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric",
                f"entry_point origin {origin} is not owned by {dist.metadata['Name']}",
            )
        )
    origin_bytes = origin.read_bytes()
    origin_sha = hashlib.sha256(origin_bytes).hexdigest()
    if expected_sha and origin_sha != expected_sha:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric",
                f"entry_point sha256 mismatch: expected {expected_sha}, got {origin_sha}",
            )
        )
    rec_txt = dist.read_text("RECORD")
    rec_map: dict[Path, str] = {}
    if rec_txt:
        for row in csv.reader(io.StringIO(rec_txt)):
            if len(row) >= 2 and row[1].startswith("sha256="):
                try:
                    rec_map[(dist_root / row[0]).resolve()] = row[1][len("sha256=") :].rstrip("=")
                except OSError:
                    continue
    exp_b64 = (
        base64.urlsafe_b64encode(hashlib.sha256(origin_bytes).digest()).rstrip(b"=").decode("ascii")
    )
    if origin not in rec_map or rec_map[origin] != exp_b64:
        raise ParityValidationError(
            _issue(
                "G12_PLUGIN_REFUSED",
                "use.metric",
                f"entry_point origin {origin.name} failed .dist-info/RECORD verification",
            )
        )
    du_raw = dist.read_text("direct_url.json")
    if du_raw:
        du = json.loads(du_raw)
        is_editable = bool((du.get("dir_info") or {}).get("editable")) or (
            str(du.get("url", "")).startswith("file://") and "dir_info" in du
        )
        if is_editable and parity_mode == "confirmatory":
            raise ParityValidationError(
                _issue(
                    "G12_PLUGIN_EDITABLE_FORBIDDEN",
                    "use.metric",
                    f"editable entry_point package {dist.metadata['Name']!r} is forbidden in confirmatory mode",
                )
            )
        if wheel_sha_decl:
            arch_sha = (
                str(((du.get("archive_info") or {}).get("hashes") or {}).get("sha256") or "")
                .strip()
                .lower()
            )
            if arch_sha and arch_sha != wheel_sha_decl:
                raise ParityValidationError(
                    _issue(
                        "G12_PLUGIN_REFUSED",
                        "use.metric",
                        f"entry_point wheel_sha256 mismatch: expected {wheel_sha_decl}, got {arch_sha}",
                    )
                )


def _mask_keys_from_use(use: Mapping[str, Any]) -> tuple[str, ...]:
    metric = use.get("metric")
    if not isinstance(metric, Mapping):
        return ()
    kwargs = metric.get("kwargs")
    if not isinstance(kwargs, Mapping):
        return ()
    mk = kwargs.get("mask_key")
    return (str(mk),) if isinstance(mk, str) and mk.strip() else ()


def _is_custom_metric_use(use: Mapping[str, Any]) -> bool:
    _mid, impl = _metric_id_and_impl(use)
    return bool(impl and not impl.startswith("bathos.parity.metrics:"))


def _check_min_n_violation(use: Mapping[str, Any], plugin_res: Mapping[str, Any]) -> str | None:
    raw_min_n = use.get("min_n")
    raw_n = plugin_res.get("n")
    if raw_min_n is None or raw_n is None or isinstance(raw_n, bool):
        return None
    try:
        n_val = int(raw_n)
        min_val = int(raw_min_n)
    except (TypeError, ValueError):
        return None
    if n_val < min_val:
        return f"sample size n={n_val} < declared min_n={min_val}"
    return None


def evaluate_approximate_kind(
    *,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    tol: Mapping[str, Any] | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    allow_all_nonfinite_matching_masks: bool = False,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    record_id: str = "",
    cell_id: str = "",
    parity_mode: str = "confirmatory",
) -> dict[str, Any]:
    """Grade ``approximate`` trade-off parity cells against tolerance / quality_budget."""
    mask_keys = _mask_keys_from_use(use)
    agreement_mode = is_agreement_approximate_use(use)
    validate_arrays_for_kind(
        "approximate",
        [ours_arrays, ref_arrays],
        allow_mask_keys=mask_keys,
        allow_complex=_is_custom_metric_use(use),
        allow_categorical=agreement_mode,
    )
    if agreement_mode:
        return _evaluate_agreement_approximate(
            use=use, ours_arrays=ours_arrays, ref_arrays=ref_arrays
        )
    qb = use.get("quality_budget")
    qb_map = qb if isinstance(qb, Mapping) else {}

    def _pick_num(*vals: Any) -> float | None:
        for v in vals:
            if _is_non_bool_finite_number(v) and float(v) >= 0.0:
                return float(v)
        return None

    atol = _pick_num(
        tol.get("atol") if isinstance(tol, Mapping) else None,
        use.get("atol"),
        qb_map.get("atol"),
        qb_map.get("max_abs_diff"),
        use.get("margin"),
        qb_map.get("margin"),
        qb if not isinstance(qb, Mapping) else None,
    )
    if atol is None:
        atol = 0.0
    rtol = _pick_num(
        tol.get("rtol") if isinstance(tol, Mapping) else None,
        use.get("rtol"),
        qb_map.get("rtol"),
    )
    if rtol is None:
        rtol = 0.0

    metric_id, impl = _metric_id_and_impl(use)
    metric_tbl = use.get("metric") if isinstance(use.get("metric"), Mapping) else None
    if impl and not impl.startswith("bathos.parity.metrics:"):
        nf_reason = check_nonfinite_arrays(
            ours_arrays,
            ref_arrays,
            allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
        )
        if nf_reason is not None:
            return {
                "verdict": "inconclusive",
                "flags": ["degenerate_capture"],
                "metric_values": {"metric_id": metric_id or "approximate", "reason": nf_reason},
                "p_value": 1.0,
            }
        try:
            plugin_res = run_plugin_metric_subprocess(
                impl=impl,
                metric_id=metric_id or str(use.get("quality_metric") or "approximate"),
                ours_arrays=ours_arrays,
                ref_arrays=ref_arrays,
                kwargs={
                    "atol": atol,
                    "rtol": rtol,
                    "quality_budget": qb if not isinstance(qb, Mapping) else dict(qb_map),
                },
                evidence_script_paths=evidence_script_paths,
                evidence_script_shas=evidence_script_shas,
                metric_spec=metric_tbl,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
                target_repo_roots=target_repo_roots,
                reference_repo_roots=reference_repo_roots,
                loaded_files=loaded_files,
                record_id=record_id,
                cell_id=cell_id,
                parity_mode=parity_mode,
                require_ci=False,
                require_p_value=False,
            )
        except ParityMetricError as exc:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {"metric_id": metric_id or "approximate", "error": str(exc)},
                "p_value": 1.0,
            }
        if plugin_res.get("undefined") is True:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": plugin_res,
                "p_value": 1.0,
            }
        min_n_err = _check_min_n_violation(use, plugin_res)
        if min_n_err is not None:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {**plugin_res, "reason": min_n_err},
                "p_value": 1.0,
            }

        if rtol == 0.0:
            bound = atol
        else:
            ref_scale = _compute_ref_scale(ref_arrays, mask_keys=mask_keys)
            bound = atol + rtol * ref_scale
        ci_lo = plugin_res.get("ci_low")
        ci_hi = plugin_res.get("ci_high")
        val = plugin_res.get("value")
        if ci_lo is not None and ci_hi is not None:
            if float(ci_hi) <= bound:
                verdict = "pass"
                flags: list[str] = []
            elif float(ci_lo) > bound:
                verdict = "fail"
                flags = ["kind_shortfall"]
            else:
                verdict = "inconclusive"
                flags = []
        elif val is not None and float(val) <= bound:
            verdict = "pass"
            flags = []
        else:
            verdict = "fail"
            flags = ["kind_shortfall"]
        return {
            "verdict": verdict,
            "flags": flags,
            "metric_values": plugin_res,
            "p_value": plugin_res.get("p_value"),
        }

    common = sorted(set(ours_arrays) & set(ref_arrays))
    if not common:
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {
                "quality_metric": use.get("quality_metric"),
                "gained_quantity": use.get("gained_quantity"),
                "gained_measurement": use.get("gained_measurement"),
                "atol": atol,
                "rtol": rtol,
            },
            "p_value": 1.0,
        }

    max_abs = 0.0
    max_rel = 0.0
    all_ok = True
    degenerate_reasons: list[str] = []
    for k in common:
        try:
            ew = compare_within_tolerance(
                ours_arrays[k],
                ref_arrays[k],
                atol=atol,
                rtol=rtol,
                allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
            )
        except ParityMetricError:
            all_ok = False
            continue
        if ew.degenerate:
            degenerate_reasons.append(f"{k}: {ew.reason}")
        if not ew.within_tolerance:
            all_ok = False
        if ew.max_abs_diff is not None and math.isfinite(ew.max_abs_diff):
            max_abs = max(max_abs, float(ew.max_abs_diff))
        if ew.max_rel_diff is not None and math.isfinite(ew.max_rel_diff):
            max_rel = max(max_rel, float(ew.max_rel_diff))

    flags_out: list[str] = []
    if degenerate_reasons:
        verdict = "fail"
        flags_out.append("degenerate_values")
    elif all_ok:
        verdict = "pass"
    else:
        verdict = "fail"
        flags_out.append("kind_shortfall")

    mv: dict[str, Any] = {
        "metric_id": metric_id or str(use.get("quality_metric") or "approximate"),
        "quality_metric": use.get("quality_metric"),
        "gained_quantity": use.get("gained_quantity"),
        "gained_measurement": use.get("gained_measurement"),
        "quality_budget": qb,
        "max_abs_diff": max_abs,
        "max_rel_diff": max_rel,
        "atol": atol,
        "rtol": rtol,
    }
    if degenerate_reasons:
        mv["degenerate_reasons"] = degenerate_reasons
    return {"verdict": verdict, "flags": flags_out, "metric_values": mv, "p_value": None}


def _invalid_agreement_label(val: Any) -> bool:
    if isinstance(val, (bool, np.bool_)):
        return False
    if isinstance(val, (float, np.floating)):
        return not math.isfinite(float(val))
    return False


def _label_sequence(arr: Any) -> tuple[list[Any], tuple[int, ...]]:
    if isinstance(arr, StringArray) or getattr(arr, "dtype", None) == STRING_DTYPE:
        values = list(arr.values) if hasattr(arr, "values") else list(arr)
        shape = tuple(getattr(arr, "shape", (len(values),)))
        return values, shape
    np_arr = np.asarray(arr)
    return np_arr.reshape(-1).tolist(), tuple(int(x) for x in np_arr.shape)


def _evaluate_agreement_approximate(
    *,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
) -> dict[str, Any]:
    threshold = agreement_threshold_from_use(use)
    metric_id, _impl = _metric_id_and_impl(use)
    quality_metric = str(use.get("quality_metric") or metric_id or "exact_match_rate")
    base_mv: dict[str, Any] = {
        "metric_id": metric_id or quality_metric,
        "quality_metric": use.get("quality_metric"),
        "quality_budget": use.get("quality_budget"),
        "threshold": threshold,
        "gained_quantity": use.get("gained_quantity"),
        "gained_measurement": use.get("gained_measurement"),
    }
    if threshold is None or not (0.0 < threshold <= 1.0):
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {**base_mv, "reason": "agreement threshold must be in (0, 1]"},
            "p_value": 1.0,
        }
    common = sorted(set(ours_arrays) & set(ref_arrays))
    if not common:
        return {
            "verdict": "fail",
            "flags": ["kind_shortfall"],
            "metric_values": {**base_mv, "reason": "no common arrays", "agreement": 0.0, "n": 0},
            "p_value": None,
        }
    matches = 0
    total = 0
    for key in common:
        ours_vals, ours_shape = _label_sequence(ours_arrays[key])
        ref_vals, ref_shape = _label_sequence(ref_arrays[key])
        if ours_shape != ref_shape or len(ours_vals) != len(ref_vals):
            return {
                "verdict": "fail",
                "flags": ["kind_shortfall"],
                "metric_values": {
                    **base_mv,
                    "reason": f"shape mismatch for {key!r}",
                    "agreement": 0.0,
                    "n": 0,
                },
                "p_value": None,
            }
        if not ours_vals:
            return {
                "verdict": "fail",
                "flags": ["kind_shortfall"],
                "metric_values": {
                    **base_mv,
                    "reason": f"empty array {key!r}",
                    "agreement": 0.0,
                    "n": 0,
                },
                "p_value": None,
            }
        for left, right in zip(ours_vals, ref_vals, strict=True):
            if _invalid_agreement_label(left) or _invalid_agreement_label(right):
                return {
                    "verdict": "fail",
                    "flags": ["kind_shortfall"],
                    "metric_values": {
                        **base_mv,
                        "reason": f"non-finite categorical label in {key!r}",
                        "agreement": 0.0,
                        "n": 0,
                    },
                    "p_value": None,
                }
            total += 1
            if left == right:
                matches += 1
    agreement = matches / total if total else 0.0
    passed = agreement >= threshold
    mv = {**base_mv, "agreement": agreement, "n": total, "matches": matches}
    return {
        "verdict": "pass" if passed else "fail",
        "flags": [] if passed else ["kind_shortfall"],
        "metric_values": mv,
        "p_value": None,
    }


def evaluate_non_exact_kind(
    *,
    parity_kind: str,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    alpha: float | None = None,
    tol: Mapping[str, Any] | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    allow_all_nonfinite_matching_masks: bool = False,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    record_id: str = "",
    cell_id: str = "",
    parity_mode: str = "confirmatory",
) -> dict[str, Any]:
    """Grade association, distributional, or approximate evidence (built-in or isolated plugin)."""
    if parity_kind == "approximate":
        return evaluate_approximate_kind(
            use=use,
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            tol=tol,
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            loaded_files=loaded_files,
            record_id=record_id,
            cell_id=cell_id,
            parity_mode=parity_mode,
        )
    mask_keys = _mask_keys_from_use(use)
    validate_arrays_for_kind(
        parity_kind,
        [ours_arrays, ref_arrays],
        allow_mask_keys=mask_keys,
        allow_complex=_is_custom_metric_use(use),
    )
    eff_alpha = float(alpha if alpha is not None else use.get("alpha", 0.05))
    masks = stored_mask_keys(parity_kind, use, [ours_arrays, ref_arrays])
    if masks:
        return {
            "verdict": "inconclusive",
            "flags": [STORED_MASK_FLAG],
            "metric_values": {
                "alpha_adjusted": eff_alpha,
                "reason": f"`{cell_id}` {stored_mask_text(masks)}",
            },
            "p_value": 1.0,
        }
    metric_id, impl = _metric_id_and_impl(use)
    metric_tbl = use.get("metric") if isinstance(use.get("metric"), Mapping) else None

    if impl and not impl.startswith("bathos.parity.metrics:"):
        nf_reason = check_nonfinite_arrays(
            ours_arrays,
            ref_arrays,
            allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
        )
        if nf_reason is not None:
            return {
                "verdict": "inconclusive",
                "flags": ["degenerate_capture"],
                "metric_values": {
                    "metric_id": metric_id or "plugin",
                    "alpha_adjusted": eff_alpha,
                    "reason": nf_reason,
                },
                "p_value": 1.0,
            }
        require_p = str(use.get("multiplicity", "")).strip() == "holm"
        try:
            plugin_res = run_plugin_metric_subprocess(
                impl=impl,
                metric_id=metric_id or "plugin",
                ours_arrays=ours_arrays,
                ref_arrays=ref_arrays,
                kwargs={
                    "alpha": eff_alpha,
                    "threshold": _threshold_scalar(use),
                    "delta": use.get("delta"),
                },
                evidence_script_paths=evidence_script_paths,
                evidence_script_shas=evidence_script_shas,
                metric_spec=metric_tbl,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
                target_repo_roots=target_repo_roots,
                reference_repo_roots=reference_repo_roots,
                loaded_files=loaded_files,
                record_id=record_id,
                cell_id=cell_id,
                parity_mode=parity_mode,
                require_ci=(parity_kind in {"association", "distributional"}),
                require_p_value=require_p,
            )
        except ParityMetricError as exc:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {
                    "metric_id": metric_id or "plugin",
                    "error": str(exc),
                    "alpha_adjusted": eff_alpha,
                },
                "p_value": 1.0,
            }
        if plugin_res.get("undefined") is True:
            plugin_res.setdefault("alpha_adjusted", eff_alpha)
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": plugin_res,
                "p_value": 1.0,
            }
        min_n_err = _check_min_n_violation(use, plugin_res)
        if min_n_err is not None:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {**plugin_res, "alpha_adjusted": eff_alpha, "reason": min_n_err},
                "p_value": 1.0,
            }
        val = plugin_res.get("value")
        ci_lo = plugin_res.get("ci_low")
        ci_hi = plugin_res.get("ci_high")
        verdict = "inconclusive"
        flags: list[str] = []
        if parity_kind == "association":
            thr = float(_threshold_scalar(use) or 0.0)
            if ci_lo is not None and float(ci_lo) >= thr:
                verdict = "pass"
            elif ci_hi is not None and float(ci_hi) < thr:
                verdict = "fail"
                flags.append("kind_shortfall")
        elif parity_kind == "distributional":
            delta = float(use["delta"])
            if ci_lo is not None and ci_hi is not None:
                if float(ci_lo) >= -delta and float(ci_hi) <= delta:
                    verdict = "pass"
                elif float(ci_lo) > delta or float(ci_hi) < -delta:
                    verdict = "fail"
                    flags.append("kind_shortfall")
        plugin_res["alpha_adjusted"] = eff_alpha
        if val is not None:
            plugin_res["value"] = float(val)
        return {
            "verdict": verdict,
            "flags": flags,
            "metric_values": plugin_res,
            "p_value": plugin_res.get("p_value"),
        }

    try:
        mres = _eval_builtin_metric_result(
            parity_kind=parity_kind,
            use=use,
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            alpha=eff_alpha,
        )
    except ParityMetricError as exc:
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {"error": str(exc), "alpha_adjusted": eff_alpha},
            "p_value": 1.0,
        }

    flags_out: list[str] = []
    if isinstance(mres, AssociationComparisonResult):
        if mres.undefined:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {
                    "metric_id": mres.method,
                    "value": mres.value,
                    "alpha": mres.alpha,
                    "alpha_adjusted": eff_alpha,
                    "n": mres.n,
                    "reason": mres.reason,
                },
                "p_value": 1.0,
            }
        thr = float(_threshold_scalar(use) or 0.0)
        if mres.ci_low is not None and mres.ci_low >= thr:
            verdict = "pass"
        elif mres.ci_high is not None and mres.ci_high < thr:
            verdict = "fail"
            flags_out.append("kind_shortfall")
        else:
            verdict = "inconclusive"

        p_for_holm = 1.0
        if mres.value is not None and mres.n >= 4:
            r_clip = min(0.9999999, max(-0.9999999, float(mres.value)))
            t_clip = min(0.9999999, max(-0.9999999, thr))
            se = 1.0 / math.sqrt(max(1, mres.n - 3))
            z = (math.atanh(r_clip) - math.atanh(t_clip)) / se
            p_one = 0.5 * math.erfc(z / math.sqrt(2.0))
            p_for_holm = min(1.0, 2.0 * p_one)

        mv: dict[str, Any] = {
            "metric_id": mres.method,
            "value": mres.value,
            "ci_low": mres.ci_low,
            "ci_high": mres.ci_high,
            "alpha": mres.alpha,
            "alpha_adjusted": eff_alpha,
            "threshold": thr,
            "p_value": p_for_holm,
            "n": mres.n,
        }
        return {"verdict": verdict, "flags": flags_out, "metric_values": mv, "p_value": p_for_holm}

    # DistributionalComparisonResult
    if mres.undefined:
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {
                "metric_id": mres.procedure,
                "alpha": mres.alpha,
                "alpha_adjusted": eff_alpha,
                "n_ours": mres.n_ours,
                "n_ref": mres.n_ref,
                "reason": mres.reason,
            },
            "p_value": 1.0,
        }
    delta = float(use["delta"])
    if mres.equivalent or (
        mres.ci_low is not None
        and mres.ci_high is not None
        and mres.ci_low >= -delta
        and mres.ci_high <= delta
    ):
        verdict = "pass"
    elif (
        mres.ci_low is not None
        and mres.ci_high is not None
        and (mres.ci_low > delta or mres.ci_high < -delta)
    ):
        verdict = "fail"
        flags_out.append("kind_shortfall")
    else:
        verdict = "inconclusive"

    mde_val = (
        0.5 * float(mres.ci_high - mres.ci_low)
        if mres.ci_low is not None and mres.ci_high is not None
        else None
    )
    mv = {
        "metric_id": mres.procedure,
        "value": mres.mean_diff,
        "ci_low": mres.ci_low,
        "ci_high": mres.ci_high,
        "delta": delta,
        "mde": mde_val,
        "alpha": mres.alpha,
        "alpha_adjusted": eff_alpha,
        "p_value": mres.p_value,
        "n_ours": mres.n_ours,
        "n_ref": mres.n_ref,
    }
    return {"verdict": verdict, "flags": flags_out, "metric_values": mv, "p_value": mres.p_value}


def _recompute_cell_at_alpha(
    cell: dict[str, Any],
    use: Mapping[str, Any],
    alpha_adj: float,
    raw_pair: tuple[dict[str, Any], dict[str, Any]] | None,
    *,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    record_id: str = "",
    parity_mode: str = "confirmatory",
) -> dict[str, Any]:
    if str(cell.get("verdict", "")) not in {"pass", "inconclusive"}:
        return {}
    kind = str(cell.get("declared_kind", ""))
    if kind == "behavioural":
        counts = cell.get("input_counts") or {}
        n_total = int(counts.get("total", 0))
        n_agree = int(counts.get("agreeing", 0))
        if n_total < 1 or n_agree < 0 or n_agree > n_total:
            return {}
        thr = float(_threshold_scalar(use) or 1.0)
        ci_lo, ci_hi = clopper_pearson_ci(n_agree, n_total, alpha=alpha_adj)
        if ci_lo >= thr:
            verdict = "pass"
            flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
            achieved = sorted(
                set(cell.get("achieved_kinds") or []) | {"behavioural"},
                key=PARITY_KINDS_ORDER.index,
            )
        elif ci_hi < thr:
            verdict = "fail"
            flags = sorted(set(cell.get("flags", [])) | {"kind_shortfall"})
            achieved = [k for k in (cell.get("achieved_kinds") or []) if k != "behavioural"]
        else:
            verdict = "inconclusive"
            flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
            achieved = [k for k in (cell.get("achieved_kinds") or []) if k != "behavioural"]
        mv = dict(cell.get("metric_values") or {})
        mv.update({"ci_low": ci_lo, "ci_high": ci_hi, "alpha_adjusted": alpha_adj})
        return {"verdict": verdict, "flags": flags, "achieved_kinds": achieved, "metric_values": mv}

    if raw_pair is None or not raw_pair[0] or not raw_pair[1]:
        return {}
    ev = evaluate_non_exact_kind(
        parity_kind=kind,
        use=use,
        ours_arrays=raw_pair[0],
        ref_arrays=raw_pair[1],
        alpha=alpha_adj,
        evidence_script_paths=evidence_script_paths,
        evidence_script_shas=evidence_script_shas,
        record_root=record_root,
        store=store,
        prefer_cas_metrics=prefer_cas_metrics,
        target_repo_roots=target_repo_roots,
        reference_repo_roots=reference_repo_roots,
        loaded_files=loaded_files,
        record_id=record_id,
        cell_id=str(cell.get("cell_id", "")),
        parity_mode=parity_mode,
    )
    achieved = [kind] if ev["verdict"] == "pass" else []
    non_ks_flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
    return {
        "verdict": ev["verdict"],
        "flags": sorted(set(non_ks_flags) | set(ev["flags"])),
        "achieved_kinds": achieved,
        "metric_values": {**dict(cell.get("metric_values") or {}), **ev["metric_values"]},
    }


#: Cells that nobody measured, or that a person took out: no test, so not in the family.
_HOLM_NOT_TESTED = frozenset({"not_run", "not_covered", "waived"})


def _holm_fixed(cell: Mapping[str, Any]) -> bool:
    """Whether *cell* counts in the family but no level can make it pass.

    A flag holds a cell back, and never makes the level of the others easier (owner, 2026-12-31).
    """
    verdict = str(cell.get("verdict", ""))
    counts = cell.get("input_counts") or {}
    if verdict == "pass":
        return False
    if verdict != "inconclusive" or int(counts.get("crashed", 0)) or int(counts.get("missing", 0)):
        return True
    return not set(cell.get("flags") or ()) <= {"kind_shortfall"}


_HOLM_REASON = 'the level that multiplicity = "holm" gives it'


def held_back_by_holm(
    cells: Sequence[Mapping[str, Any]],
) -> list[tuple[Mapping[str, Any], str]]:
    """Each cell that passes alone but not at its Holm level, with the reason."""
    return [
        (cell, reason)
        for cell in cells
        if cell.get("verdict") == "inconclusive"
        and _HOLM_REASON in (reason := str((cell.get("metric_values") or {}).get("reason")))
    ]


def _stored_holm_levels(
    group: Sequence[Mapping[str, Any]], stored: Mapping[str, Any], base_alpha: float
) -> dict[str, float]:
    """The stored level per cell of *group*, for a family in which evidence was withheld.

    The order cannot be worked out again without that evidence. A level that the correction cannot
    give is replaced by the strictest one: the second level needs a cell at the first, and so on.
    """
    m = len(group)
    steps: dict[str, int] = {}
    for c in group:
        level = stored.get(str(c.get("cell_id", "")))
        if isinstance(level, (int, float)) and not isinstance(level, bool) and level > 0:
            step = m - round(base_alpha / level)
            if 0 <= step < m and math.isclose(level, base_alpha / (m - step)):
                steps[str(c.get("cell_id", ""))] = step
    used = set(steps.values())
    return {
        cid: base_alpha / (m - step)
        for cid, step in steps.items()
        if all(earlier in used for earlier in range(step))
    }


def apply_holm_multiplicity_to_cells(
    cells: list[dict[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    raw_pairs_by_cell_id: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
    *,
    p_values_by_cell_id: Mapping[str, float] | None = None,
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]] | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    loaded_files: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    record_id: str = "",
    parity_mode: str = "confirmatory",
    stored_levels: Mapping[str, Any] | None = None,
    kept_cell_ids: Collection[str] = (),
) -> None:
    """Apply step-down Holm adjustment in-place per use_id where multiplicity == 'holm'.

    Every graded cell of the use counts, whatever its flags. *kept_cell_ids* are cells whose
    evidence was withheld: they keep their stored row, and the other cells of their family are
    judged at their level in *stored_levels*.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    group_uses: dict[str, Mapping[str, Any]] = {}
    for cell in cells:
        if str(cell.get("verdict", "")) in _HOLM_NOT_TESTED:
            continue
        cid = str(cell.get("cell_id", ""))
        uid = str(cell.get("use_id", ""))
        use = (effective_uses_by_cell_id or {}).get(cid) or uses_by_id.get(uid)
        if not isinstance(use, Mapping) or str(use.get("multiplicity", "")) != "holm":
            continue
        kind = str(cell.get("declared_kind", ""))
        if kind not in {"behavioural", "association", "distributional"}:
            continue
        if kind == "behavioural" and (_threshold_scalar(use) or 1.0) >= 1.0:
            continue  # every input must agree: no level is involved
        eff_uid = str(use.get("id") or uid)
        group_uses[eff_uid] = use
        groups.setdefault(eff_uid, []).append(cell)

    for uid, group in groups.items():
        use = group_uses[uid]
        base_alpha = float(use.get("alpha", 0.05))
        m = len(group)
        if m <= 1:
            continue

        def _sort_key(c: dict[str, Any]) -> float:
            if _holm_fixed(c):
                return math.inf
            cid = str(c["cell_id"])
            if p_values_by_cell_id and cid in p_values_by_cell_id:
                return float(p_values_by_cell_id[cid])
            if c.get("declared_kind") == "behavioural":
                cnt = c.get("input_counts") or {}
                if int(cnt.get("total", 0)) < 1:
                    return 1.0
                thr = float(_threshold_scalar(use) or 1.0)
                return (
                    clopper_pearson_p_value(
                        int(cnt.get("agreeing", 0)),
                        int(cnt.get("total", 1)),
                        thr,
                        alternative="greater",
                    )
                    * 2.0
                )
            mv = c.get("metric_values") or {}
            p_raw = mv.get("p_value")
            return float(p_raw) if p_raw is not None else 1.0

        def _at_level(c: dict[str, Any], alpha: float) -> bool:
            """Judge *c* at *alpha* in place; whether it passes."""
            upd = _recompute_cell_at_alpha(
                c,
                use,
                alpha,
                raw_pairs_by_cell_id.get(str(c["cell_id"])),
                evidence_script_paths=evidence_script_paths,
                evidence_script_shas=evidence_script_shas,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
                target_repo_roots=target_repo_roots,
                reference_repo_roots=reference_repo_roots,
                loaded_files=loaded_files,
                record_id=record_id,
                parity_mode=parity_mode,
            )
            held_back = c.get("verdict") == "pass"
            if not upd and held_back:
                # A pass at the unadjusted level that cannot be judged at the adjusted one.
                upd = {
                    "verdict": "inconclusive",
                    "flags": sorted({*(c.get("flags") or ()), "statistic_undefined"}),
                    "achieved_kinds": [],
                }
            c.update(upd)
            if held_back and c.get("verdict") != "pass":
                c["metric_values"] = {
                    **(c.get("metric_values") or {}),
                    "reason": (
                        f"its metric passes at alpha {base_alpha:.3g} alone, but not at {alpha:.3g}, "
                        f"{_HOLM_REASON} among the {m} graded cells of use {uid}"
                    ),
                }
            return c.get("verdict") == "pass"

        if any(str(c.get("cell_id", "")) in kept_cell_ids for c in group):
            levels = _stored_holm_levels(group, stored_levels or {}, base_alpha)
            cap = base_alpha
            strictest = base_alpha / float(m)
            for c in sorted(group, key=lambda c: levels.get(str(c.get("cell_id", "")), strictest)):
                cid = str(c.get("cell_id", ""))
                if cid in kept_cell_ids or _holm_fixed(c):
                    continue
                level = min(cap, levels.get(cid, strictest))
                # After a cell that does not pass, the level stays, whatever the result claims.
                if not _at_level(c, level):
                    cap = level
            continue

        ordered = sorted(group, key=_sort_key)
        alpha = base_alpha / float(m)
        stopped = False
        for i, c in enumerate(ordered):
            if not stopped:
                alpha = base_alpha / float(m - i)
            passed = not _holm_fixed(c) and _at_level(c, alpha)
            # After the first cell that does not pass, the level stays.
            stopped = stopped or not passed


# ---------------------------------------------------------------------------
# G23: Negative Control Writing & Use-Discrimination Gate
# ---------------------------------------------------------------------------


def _nc_path(
    store: ParityStore,
    record_id: str,
    use_id: str,
    nc_id: str | None = None,
    nc_run_id: str | None = None,
) -> tuple[Path, Path]:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    safe_uid = validate_safe_store_segment(use_id.replace("/", "_"), "use_id")
    nc_root = (store.root / "negative_controls").resolve()
    d = (nc_root / safe_rid).resolve()
    if d != nc_root / safe_rid or nc_root not in d.parents:
        raise ValueError(f"Unsafe negative_controls directory for record_id={record_id!r}")
    if nc_id is not None:
        raw_nc = str(nc_id).strip()
        if "__" in raw_nc:
            raise ValueError(f"Unsafe nc_id {nc_id!r}: '__' is forbidden")
        safe_ncid = validate_safe_store_segment(raw_nc.replace("/", "_"), "nc_id")
        stem = f"{safe_uid}__{safe_ncid}"
    else:
        stem = safe_uid
    if nc_run_id is not None:
        safe_ncrid = validate_safe_store_segment(str(nc_run_id).strip(), "nc_run_id")
        stem = f"{stem}.{safe_ncrid}"
    return d / f"{stem}.json", d / f"{stem}.arrays.npz"


def _is_nc_snapshot_path(path: Path, payload: Mapping[str, Any]) -> bool:
    nc_rid = str(payload.get("nc_run_id") or "").strip()
    if not nc_rid or not path.name.endswith(".json"):
        return False
    stem = path.name[:-5]
    return stem.endswith(f".{nc_rid}")


def _pack_nc_cell_arrays(
    packed: dict[str, Any],
    cell_arrays: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    keys_by_cell: dict[str, dict[str, Any]] = {}
    for cid, sides in cell_arrays.items():
        cid_s = str(cid).strip()
        if not cid_s or not isinstance(sides, Mapping):
            continue
        cell_keys: dict[str, Any] = {}
        for side_in, prefix in (("ours", "ours"), ("ref", "ref"), ("reference", "ref")):
            if side_in not in sides or sides[side_in] is None:
                continue
            val = sides[side_in]
            out_side = "ours" if prefix == "ours" else "ref"
            if isinstance(val, Mapping):
                sub_keys: dict[str, str] = {}
                for k, arr in val.items():
                    npz_k = f"{prefix}__{cid_s}__{k}"
                    packed[npz_k] = arr
                    sub_keys[str(k)] = npz_k
                cell_keys[out_side] = sub_keys
            else:
                npz_k = f"{prefix}__{cid_s}"
                packed[npz_k] = val
                cell_keys[out_side] = npz_k
        keys_by_cell[cid_s] = cell_keys
    return keys_by_cell


def write_negative_control_evidence(
    *,
    store: Path | ParityStore,
    record_id: str,
    use_id: str,
    run_id: str,
    actor: Mapping[str, Any],
    ours_arrays: Mapping[str, Any] | None = None,
    reference_arrays: Mapping[str, Any] | None = None,
    per_input: Mapping[str, Any] | None = None,
    compared_calls: Sequence[Mapping[str, Any]] = (),
    n_crashed: int = 0,
    defect_location: str = "implementation",
    nc_id: str | None = None,
    nc_run_id: str | None = None,
    tested_cell_ids: Sequence[str] | None = None,
    cell_specs: Sequence[Mapping[str, Any]] | None = None,
    cell_arrays: Mapping[str, Mapping[str, Any]] | None = None,
) -> Path:
    """Persist negative-control run evidence and immutable snapshot for G23 verification."""
    st = store if isinstance(store, ParityStore) else ParityStore(store)
    eff_nc_run_id = str(nc_run_id or run_id).strip()
    validate_safe_store_segment(eff_nc_run_id, "nc_run_id")

    json_p, npz_p = _nc_path(st, record_id, use_id, nc_id=nc_id)
    snap_json_p, snap_npz_p = _nc_path(st, record_id, use_id, nc_id=nc_id, nc_run_id=eff_nc_run_id)

    packed: dict[str, Any] = {}
    if ours_arrays:
        for k, v in ours_arrays.items():
            packed[f"ours__{k}"] = v
    if reference_arrays:
        for k, v in reference_arrays.items():
            packed[f"ref__{k}"] = v

    array_keys_by_cell: dict[str, dict[str, Any]] = {}
    if cell_arrays:
        array_keys_by_cell = _pack_nc_cell_arrays(packed, cell_arrays)

    norm_specs: list[dict[str, Any]] | None = None
    if cell_specs is not None:
        norm_specs = []
        for cs in cell_specs:
            if not isinstance(cs, Mapping):
                continue
            item = dict(cs)
            cid_s = str(item.get("cell_id") or "").strip()
            if cid_s and "array_keys" not in item and cid_s in array_keys_by_cell:
                item["array_keys"] = array_keys_by_cell[cid_s]
            norm_specs.append(item)
    elif array_keys_by_cell:
        calls_by_cid: dict[str, list[dict[str, Any]]] = {}
        for cc in compared_calls:
            if isinstance(cc, Mapping) and cc.get("cell_id"):
                calls_by_cid.setdefault(str(cc["cell_id"]), []).append(dict(cc))
        norm_specs = []
        for cid_s in sorted(array_keys_by_cell):
            spec_item: dict[str, Any] = {
                "cell_id": cid_s,
                "array_keys": array_keys_by_cell[cid_s],
            }
            if cid_s in calls_by_cid:
                spec_item["compared_calls"] = calls_by_cid[cid_s]
            norm_specs.append(spec_item)

    norm_tested: list[str] | None = None
    if tested_cell_ids is not None:
        norm_tested = sorted({str(c).strip() for c in tested_cell_ids if str(c).strip()})
    elif norm_specs is not None:
        norm_tested = sorted(
            {
                str(cs.get("cell_id") or "").strip()
                for cs in norm_specs
                if str(cs.get("cell_id") or "").strip()
            }
        )

    string_shapes = {
        k: list(v.shape) for k, v in packed.items() if isinstance(v, StringArray)
    }
    npz_bytes = encode_npz(packed) if packed else None
    if npz_bytes is not None:
        if snap_npz_p.exists() and snap_npz_p.read_bytes() != npz_bytes:
            raise ValueError(
                f"Immutable NC archive snapshot already exists with different arrays: {snap_npz_p}. "
                "A recorded control is never rewritten: record it again from a new finished run"
            )
        atomic_write_bytes(snap_npz_p, npz_bytes)
        atomic_write_bytes(npz_p, npz_bytes)

    payload: dict[str, Any] = {
        "schema": "bathos.parity.negative_control.v1",
        "record_id": record_id,
        "use_id": use_id,
        **({"nc_id": nc_id} if nc_id is not None else {}),
        "run_id": run_id,
        "nc_run_id": eff_nc_run_id,
        "actor": dict(actor),
        "n_crashed": int(n_crashed),
        "defect_location": str(defect_location),
        "compared_calls": [dict(c) for c in compared_calls],
        "has_npz": bool(packed),
        **({"string_shapes": string_shapes} if string_shapes else {}),
        "per_input": dict(per_input) if per_input is not None else None,
        **({"tested_cell_ids": norm_tested} if norm_tested is not None else {}),
        **({"cell_specs": norm_specs} if norm_specs is not None else {}),
    }
    json_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if snap_json_p.exists() and snap_json_p.read_bytes() != json_bytes:
        raise ValueError(
            f"Immutable NC archive snapshot already exists with different payload: {snap_json_p}. "
                "A recorded control is never rewritten: record it again from a new finished run"
        )
    atomic_write_bytes(snap_json_p, json_bytes)
    atomic_write_bytes(json_p, json_bytes)
    if npz_bytes is None:
        _drop_replaced_nc_arrays(npz_p)
    return json_p


def _drop_replaced_nc_arrays(npz_p: Path) -> None:
    """Remove the active arrays of a control that one without arrays has replaced.

    Only when a snapshot keeps the same bytes: a store from before snapshots has no other copy.
    """
    if not npz_p.is_file():
        return
    data = npz_p.read_bytes()
    stem = npz_p.name.removesuffix(".arrays.npz")
    if any(p.read_bytes() == data for p in npz_p.parent.glob(f"{stem}.*.arrays.npz")):
        npz_p.unlink()


def _choose_metric_actor_for_use(
    store: ParityStore,
    use: Mapping[str, Any],
    *,
    judgement_mark: str | None = None,
    enforce_judgement_mark: bool = False,
) -> JudgementActor | None:
    jid = str(use.get("judgement_id") or "")
    if not jid:
        return None
    if enforce_judgement_mark and judgement_mark is None:
        return None
    try:
        if enforce_judgement_mark:
            return load_judgement(store.root, jid, up_to=judgement_mark).actor
        return load_judgement(store.root, jid).actor
    except (JudgementError, OSError):
        return None


def _per_input_fails_use_rule(
    per_input: Mapping[str, Any],
    *,
    use: Mapping[str, Any],
) -> bool:
    total = len(per_input)
    agree = sum(
        1
        for entry in per_input.values()
        if isinstance(entry, Mapping) and entry.get("agreed") is True
    )
    kind = str(use.get("parity_kind", ""))
    if kind == "behavioural":
        thr = float(_threshold_scalar(use) or 1.0)
        if thr >= 1.0:
            return agree < total
        _, ci_hi = clopper_pearson_ci(agree, max(1, total), alpha=float(use.get("alpha", 0.05)))
        return ci_hi < thr
    return agree < total


def _verify_behavioural_decision_fn_resolvable(
    use: Mapping[str, Any],
    *,
    record_root: Path | None,
    store: ParityStore | None,
    prefer_cas_metrics: bool,
) -> None:
    """Fail closed when a behavioural use declares an unresolvable decision_function."""
    if use.get("parity_kind") != "behavioural" or use.get("decision_function") is None:
        return
    fn_spec = use["decision_function"]
    if (
        resolve_decision_fn(
            fn_spec,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
        )
        is None
    ):
        raise DecisionFunctionResolutionError(f"decision_function {fn_spec!r} is unresolvable")


def _decode_nc_npz(npz_path: Path) -> dict[str, Any] | None:
    if not npz_path.exists():
        return None
    try:
        decoded_npz = decode_npz(npz_path.read_bytes())
    except (ValueError, zipfile.BadZipFile, EOFError, OSError):
        return None
    return {
        k: (
            np.frombuffer(v.data, dtype=np.dtype(v.dtype).newbyteorder("<")).reshape(v.shape)
            if isinstance(v, RawArray)
            else v
        )
        for k, v in decoded_npz.items()
    }


def _join_string_arrays(
    arrays: Mapping[str, Any], nc_payload: Mapping[str, Any], prefix: str = ""
) -> dict[str, Any]:
    """Rebuild each string array a control stored as ``<key>.offsets`` and ``<key>.utf8`` members.

    A compared call records the digest of the string array, so the two parts alone never match it.
    """
    shapes = nc_payload.get("string_shapes")
    out = dict(arrays)
    for off_key in [k for k in out if k.endswith(".offsets")]:
        base = off_key[: -len(".offsets")]
        utf_key = f"{base}.utf8"
        if utf_key not in out:
            continue
        shape = shapes.get(f"{prefix}{base}") if isinstance(shapes, Mapping) else None
        try:
            out[base] = StringArray.from_parts(out[off_key], out[utf_key], shape=shape)
        except ValueError:
            continue
        del out[off_key], out[utf_key]
    return out


def _arrays_fail_use_rule(
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None,
    loaded_files: Mapping[str, Any] | None = None,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    record_id: str = "",
    parity_mode: str = "confirmatory",
) -> bool:
    if not ours_arrays or not ref_arrays:
        return False
    # Stored bfloat16 decodes as two-byte void, which no metric can compare.
    ours_arrays, ref_arrays = (
        {
            k: (np.asarray(v).view(np.uint16).astype(np.uint32) << 16).view(np.float32)
            if getattr(getattr(v, "dtype", None), "kind", "") == "V" and v.dtype.itemsize == 2
            else v
            for k, v in arrays.items()
        }
        for arrays in (ours_arrays, ref_arrays)
    )
    is_custom = _is_custom_metric_use(use)
    kind = str(use.get("parity_kind", ""))
    if kind == "bitwise":
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            if not compare_bitwise(ours_arrays[k], ref_arrays[k]).equal:
                return True
        return False
    if kind == "within_tolerance":
        atol = float(tol.get("atol", 1e-5)) if isinstance(tol, Mapping) else 1e-5
        rtol = float(tol.get("rtol", 1e-5)) if isinstance(tol, Mapping) else 1e-5
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            try:
                if not compare_within_tolerance(
                    ours_arrays[k], ref_arrays[k], atol=atol, rtol=rtol
                ).within_tolerance:
                    return True
            except ParityMetricError:
                return True
        return False
    if kind == "behavioural":
        fn_spec = use.get("decision_function")
        if fn_spec is not None:
            dec = resolve_decision_fn(
                fn_spec,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
            )
            if dec is None:
                raise DecisionFunctionResolutionError(
                    f"decision_function {fn_spec!r} is unresolvable"
                )
            common = sorted(set(ours_arrays) & set(ref_arrays))
            if not common:
                return True
            o_val = (
                ours_arrays[common[0]] if len(common) == 1 else {k: ours_arrays[k] for k in common}
            )
            r_val = (
                ref_arrays[common[0]] if len(common) == 1 else {k: ref_arrays[k] for k in common}
            )
            try:
                dec_o = dec(o_val)
                dec_r = dec(r_val)
            except Exception as exc:
                raise DecisionFunctionResolutionError(
                    f"decision_function {fn_spec!r} raised during evaluation"
                ) from exc
            return not decisions_equal(dec_o, dec_r)
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            if not compare_bitwise(ours_arrays[k], ref_arrays[k]).equal:
                return True
        return False
    eval_ours = ours_arrays
    eval_ref = ref_arrays
    if is_custom:
        metric_tbl = use.get("metric")
        layout = (
            str(metric_tbl.get("pooling_layout") or "concat_axis0")
            if isinstance(metric_tbl, Mapping)
            else "concat_axis0"
        )
        try:
            eval_ours, eval_ref = pool_arrays_for_use(
                [(ours_arrays, ref_arrays)], pooling_layout=layout
            )
        except ValueError:
            return False
    try:
        ev = evaluate_non_exact_kind(
            parity_kind=kind,
            use=use,
            ours_arrays=eval_ours,
            ref_arrays=eval_ref,
            tol=tol,
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            loaded_files=loaded_files,
            record_id=record_id,
            parity_mode=parity_mode,
        )
    except (ParityValidationError, ParityMetricError):
        return False
    return ev["verdict"] == "fail"


def _per_input_allowed(
    use: Mapping[str, Any], use_cells: Sequence[Mapping[str, Any]] = ()
) -> bool:
    """Per-input statuses decide a behavioural use or a per-input corpus cell, never an array use."""
    return str(use.get("parity_kind", "")) == "behavioural" or any(
        c.get("per_input_results") or str(c.get("pooling_rule", "")) == "per_input"
        for c in use_cells
    )


def _control_run_ids(nc_payload: Mapping[str, Any]) -> set[str]:
    return {
        str(nc_payload[k]).strip() for k in ("run_id", "nc_run_id") if nc_payload.get(k)
    }


def control_call_problem(
    nc_payload: Mapping[str, Any],
    npz_path: Path,
    *,
    use: Mapping[str, Any],
    sealed: SealedReference | None,
    loaded_files: Mapping[str, Any] | None = None,
    per_input_allowed: bool = False,
) -> dict[str, str] | None:
    """Why the recorded calls of a control without per-cell specs do not count, or ``None``."""
    calls = nc_payload.get("compared_calls")
    per_input = nc_payload.get("per_input")
    other = stamp_problem(calls, _control_run_ids(nc_payload))
    if other:
        return other
    raw = _decode_nc_npz(npz_path) or {}
    ours_arrays = {k[len("ours__") :]: v for k, v in raw.items() if k.startswith("ours__")}
    ref_arrays = {k[len("ref__") :]: v for k, v in raw.items() if k.startswith("ref__")}
    ours_arrays = _join_string_arrays(ours_arrays, nc_payload, "ours__")
    ref_arrays = _join_string_arrays(ref_arrays, nc_payload, "ref__")
    if not _is_custom_metric_use(use) and isinstance(per_input, Mapping) and per_input:
        if not (per_input_allowed or _per_input_allowed(use)):
            return problem(
                PER_INPUT_REFUSED,
                "the use compares arrays; store them (--ours-npz, --reference-npz)",
            )
        found = per_input_calls_problem(calls, sealed=sealed is not None, use=use)
        if found or not (ours_arrays and ref_arrays):
            return found
    if not calls:
        return problem(NO_CALLS, record_hint(sealed is not None))
    missing = [
        flag
        for flag, arrays in (("--ours-npz", ours_arrays), ("--reference-npz", ref_arrays))
        if not arrays
    ]
    if missing:
        return problem(
            DID_NOT_FAIL, f"there is nothing to compare: no arrays were stored by {missing}"
        )
    return calls_problem(
        calls,
        ours_arrays=ours_arrays,
        ref_arrays=ref_arrays,
        use=use,
        sealed=sealed,
        loaded_files=loaded_files,
        input_sha256=nc_payload.get("input_sha256"),
    )


def stored_control_problem(
    nc_payload: Mapping[str, Any],
    npz_path: Path,
    *,
    use: Mapping[str, Any],
    use_cells: Sequence[Mapping[str, Any]],
    sealed: SealedReference | None,
    loaded_files: Mapping[str, Any] | None = None,
) -> dict[str, str] | None:
    """The call check of one control, cell by cell where the use declares ``expect_cells``."""
    allowed = _per_input_allowed(use, use_cells)
    specs = {
        str(cs["cell_id"]): cs
        for cs in (nc_payload.get("cell_specs") or ())
        if isinstance(cs, Mapping) and cs.get("cell_id")
    }
    if not (specs or _use_declares_expect_cells(use)):
        return control_call_problem(
            nc_payload,
            npz_path,
            use=use,
            sealed=sealed,
            loaded_files=loaded_files,
            per_input_allowed=allowed,
        )
    raw = _join_string_arrays(_decode_nc_npz(npz_path) or {}, nc_payload)
    cids = dict.fromkeys(
        [*specs]
        + [str(c) for c in (nc_payload.get("tested_cell_ids") or ())]
        + [str(c.get("cell_id", "")) for c in use_cells]
    )
    checked = 0
    for cid in cids:
        cs = specs.get(cid)
        cell_ours, cell_ref = _extract_cell_nc_arrays(cid, cs, raw)
        if not (cell_ours or cell_ref or (cs or {}).get("per_input")):
            continue
        checked += 1
        found = _nc_cell_call_problem(
            cid=cid,
            nc_payload=nc_payload,
            cell_spec=cs,
            cell_ours=cell_ours,
            cell_ref=cell_ref,
            raw_npz=raw,
            use=use,
            sealed=sealed,
            loaded_files=loaded_files,
            per_input_allowed=allowed,
        )
        if found:
            return found
    if not checked:
        return control_call_problem(
            nc_payload,
            npz_path,
            use=use,
            sealed=sealed,
            loaded_files=loaded_files,
            per_input_allowed=allowed,
        )
    return None


def _nc_failed_gating_metric(
    nc_payload: Mapping[str, Any],
    npz_path: Path,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None,
    loaded_files: Mapping[str, Any] | None = None,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    record_id: str = "",
    parity_mode: str = "confirmatory",
    sealed_reference: SealedReference | None = None,
    per_input_allowed: bool = False,
    calls_checked: bool = False,
) -> bool:
    """Whether a control with recorded calls fails the use's metric. A control without them never does."""
    if not calls_checked and control_call_problem(
        nc_payload,
        npz_path,
        use=use,
        sealed=sealed_reference,
        loaded_files=loaded_files,
        per_input_allowed=per_input_allowed,
    ):
        return False
    is_custom = _is_custom_metric_use(use)
    per_input = nc_payload.get("per_input")
    if not is_custom and isinstance(per_input, Mapping) and per_input:
        _verify_behavioural_decision_fn_resolvable(
            use,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
        )
        return _per_input_fails_use_rule(per_input, use=use)

    raw = _decode_nc_npz(npz_path)
    if raw is None:
        return False
    ours_arrays = {k[len("ours__") :]: v for k, v in raw.items() if k.startswith("ours__")}
    ref_arrays = {k[len("ref__") :]: v for k, v in raw.items() if k.startswith("ref__")}
    if not ours_arrays or not ref_arrays:
        return False

    try:
        return _arrays_fail_use_rule(
            ours_arrays,
            ref_arrays,
            use=use,
            tol=tol,
            loaded_files=loaded_files,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            record_id=record_id,
            parity_mode=parity_mode,
        )
    except DecisionFunctionResolutionError:
        return False


def _iter_active_nc_payloads(
    store: ParityStore, record_id: str
) -> list[tuple[Path, Mapping[str, Any]]]:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    nc_dir = store.root / "negative_controls" / safe_rid
    if not nc_dir.is_dir():
        return []
    out: list[tuple[Path, Mapping[str, Any]]] = []
    for p in sorted(nc_dir.glob("*.json")):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError, OSError):
            continue
        if not isinstance(payload, Mapping) or _is_nc_snapshot_path(p, payload):
            continue
        out.append((p, payload))
    return out


def collect_nc_run_ids(store: ParityStore, record_id: str) -> list[str]:
    """Return every active negative-control run_id recorded under *record_id*."""
    rids: list[str] = []
    for _p, payload in _iter_active_nc_payloads(store, record_id):
        for key in ("run_id", "nc_run_id"):
            rid = str(payload.get(key) or "").strip()
            if rid and rid not in rids:
                rids.append(rid)
    return rids


def collect_nc_run_ids_by_use(
    store: ParityStore, record_id: str, instead: Mapping[str, str] | None = None
) -> dict[str, list[str]]:
    """Return active negative-control run_ids keyed by ``use_id``.

    *instead* names, by file stem, the run whose control counts in place of the active one.
    """
    by_use: dict[str, list[str]] = {}
    for _p, payload in _iter_active_nc_payloads(store, record_id):
        uid = str(payload.get("use_id") or "").strip()
        rid = str(payload.get("nc_run_id") or payload.get("run_id") or "").strip()
        rid = (instead or {}).get(_p.stem) or rid
        if uid and rid:
            bucket = by_use.setdefault(uid, [])
            if rid not in bucket:
                bucket.append(rid)
    return by_use


def _apply_slice_spec(arr: Any, slice_spec: Any) -> Any:
    if not isinstance(slice_spec, Mapping):
        return arr
    if isinstance(arr, StringArray):
        cut = _apply_slice_spec(np.array(arr.values, dtype=object).reshape(arr.shape), slice_spec)
        return StringArray(shape=cut.shape, values=tuple(cut.ravel().tolist()))
    np_arr = np.asarray(arr)
    axis = int(slice_spec.get("axis", 0))
    if "indices" in slice_spec and isinstance(slice_spec["indices"], Sequence):
        idx = list(slice_spec["indices"])
        return np.take(np_arr, idx, axis=axis)
    if "start" in slice_spec or "stop" in slice_spec:
        start = slice_spec.get("start")
        stop = slice_spec.get("stop")
        sl = slice(
            int(start) if start is not None else None, int(stop) if stop is not None else None
        )
        slicer: list[Any] = [slice(None)] * np_arr.ndim
        if np_arr.ndim > 0:
            slicer[axis] = sl
            return np_arr[tuple(slicer)]
    return np_arr


def _extract_cell_nc_arrays(
    cid: str,
    cell_spec: Mapping[str, Any] | None,
    raw_npz: Mapping[str, Any] | None,
    *,
    whole: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One cell's arrays per side. *whole* returns them before ``cell_slice_spec`` is applied."""
    if not raw_npz:
        return {}, {}
    slice_spec = cell_spec.get("cell_slice_spec") if isinstance(cell_spec, Mapping) else None
    key_spec = slice_spec
    if whole and isinstance(slice_spec, Mapping):
        slice_spec = None

    def _pick_side(side_key: str, npz_prefix: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        # A side reads only its own arrays: a spec cannot take the reference from the port's.
        own = {k: v for k, v in raw_npz.items() if k.startswith(f"{npz_prefix}__")}
        ak = cell_spec.get("array_keys") if isinstance(cell_spec, Mapping) else None
        if isinstance(ak, Mapping) and side_key in ak:
            named = ak[side_key]
            names = (
                [named]
                if isinstance(named, str)
                else list(named.values())
                if isinstance(named, Mapping)
                else list(named)
                if isinstance(named, Sequence)
                else []
            )
            if any(str(n) in (raw_npz or {}) and str(n) not in own for n in names):
                return {}
            spec_val = ak[side_key]
            if isinstance(spec_val, str) and spec_val in own:
                out["value"] = _apply_slice_spec(own[spec_val], slice_spec)
                return out
            if isinstance(spec_val, Mapping):
                for local_k, npz_k in spec_val.items():
                    if str(npz_k) in own:
                        out[str(local_k)] = _apply_slice_spec(own[str(npz_k)], slice_spec)
                if out:
                    return out
            if isinstance(spec_val, Sequence) and not isinstance(spec_val, (str, bytes)):
                for npz_k in spec_val:
                    if str(npz_k) in own:
                        out[str(npz_k)] = _apply_slice_spec(own[str(npz_k)], slice_spec)
                if out:
                    return out

        direct_k = f"{npz_prefix}__{cid}"
        if direct_k in own:
            out["value"] = _apply_slice_spec(own[direct_k], slice_spec)
            return out
        sub_prefix = f"{npz_prefix}__{cid}__"
        for k, v in own.items():
            if k.startswith(sub_prefix):
                out[k[len(sub_prefix) :]] = _apply_slice_spec(v, slice_spec)
        if out:
            return out

        if isinstance(key_spec, Mapping):
            s_key = key_spec.get(f"{side_key}_key") or key_spec.get("key")
            if isinstance(s_key, str):
                cand_k = s_key if s_key in (raw_npz or {}) else f"{npz_prefix}__{s_key}"
                if cand_k in own:
                    out[s_key] = _apply_slice_spec(own[cand_k], slice_spec)
                    return out
        return out

    return _pick_side("ours", "ours"), _pick_side("ref", "ref")


def _nc_cell_call_problem(
    *,
    cid: str,
    nc_payload: Mapping[str, Any],
    cell_spec: Mapping[str, Any] | None,
    cell_ours: Mapping[str, Any],
    cell_ref: Mapping[str, Any],
    raw_npz: Mapping[str, Any] | None,
    use: Mapping[str, Any],
    sealed: SealedReference | None,
    loaded_files: Mapping[str, Any] | None,
    per_input_allowed: bool = False,
) -> dict[str, str] | None:
    """Why the recorded calls for one expect_cells cell do not count, or ``None``.

    The calls are the cell spec's, else the top-level ones naming this cell, else all top-level ones.
    """
    cs_calls = cell_spec.get("compared_calls") if isinstance(cell_spec, Mapping) else None
    top_calls = nc_payload.get("compared_calls")
    top = (
        [c for c in top_calls if isinstance(c, Mapping)]
        if isinstance(top_calls, Sequence) and not isinstance(top_calls, (str, bytes))
        else []
    )
    cid_top_calls = [c for c in top if str(c.get("cell_id", "")) == cid]
    ours, ref = cell_ours, cell_ref
    stored_ref = _extract_cell_nc_arrays(cid, cell_spec, raw_npz, whole=True)[1]
    input_sha = nc_payload.get("input_sha256")
    if isinstance(cs_calls, Sequence) and not isinstance(cs_calls, (str, bytes)) and cs_calls:
        calls: Sequence[Any] = cs_calls
        input_sha = (cell_spec or {}).get("input_sha256") or input_sha
    elif cid_top_calls:
        calls = cid_top_calls
    else:
        calls = top
        ours = {k[len("ours__") :]: v for k, v in (raw_npz or {}).items() if k.startswith("ours__")}
        ref = {k[len("ref__") :]: v for k, v in (raw_npz or {}).items() if k.startswith("ref__")}
        ours = _join_string_arrays(ours, nc_payload, "ours__")
        ref = _join_string_arrays(ref, nc_payload, "ref__")
        stored_ref = ref
    other = stamp_problem(calls, _control_run_ids(nc_payload))
    if other:
        return other
    per_input = cell_spec.get("per_input") if isinstance(cell_spec, Mapping) else None
    if per_input and not _is_custom_metric_use(use) and not per_input_allowed:
        return problem(PER_INPUT_REFUSED, f"cell {cid}: the use compares arrays; store them")
    if not cell_ours or not cell_ref:
        return per_input_calls_problem(calls, sealed=sealed is not None, use=use)
    found = calls_problem(
        calls,
        ours_arrays=ours,
        ref_arrays=ref,
        use=use,
        sealed=sealed,
        loaded_files=loaded_files,
        input_sha256=input_sha,
        stored_ref_arrays=stored_ref,
        cell_id=cid,
    )
    if found:
        return found

    slice_spec = cell_spec.get("cell_slice_spec") if isinstance(cell_spec, Mapping) else None
    if isinstance(slice_spec, Mapping):
        mismatch = problem(CALLS_MISMATCH, f"cell {cid}: cell_slice_spec digest does not match")
        for digest_k, arrs in (("ours_digest", cell_ours), ("ref_digest", cell_ref)):
            exp_d = slice_spec.get(digest_k)
            if (
                isinstance(exp_d, str)
                and exp_d.strip()
                and exp_d.strip() not in expected_output_digests(arrs)
            ):
                return mismatch
        if isinstance(slice_spec.get("digest"), str) and slice_spec["digest"].strip():
            d_val = slice_spec["digest"].strip()
            if d_val not in (
                expected_output_digests(cell_ours) | expected_output_digests(cell_ref)
            ):
                return mismatch
    return None


def _use_declares_expect_cells(use_obj: Mapping[str, Any]) -> bool:
    neg = use_obj.get("negative_control")
    if isinstance(neg, Mapping) and neg.get("expect_cells") is not None:
        return True
    negs = use_obj.get("negative_controls")
    if isinstance(negs, Sequence) and not isinstance(negs, (str, bytes)):
        return any(
            isinstance(item, Mapping) and item.get("expect_cells") is not None for item in negs
        )
    return False


def _evaluate_expect_cells_for_nc(
    *,
    nc_payload: Mapping[str, Any] | None,
    npz_path: Path | None,
    nc_spec: Mapping[str, Any],
    eff_use: Mapping[str, Any],
    use_cells: Sequence[Mapping[str, Any]],
    tols_by_id: Mapping[str, Mapping[str, Any]],
    nc_valid_header: bool,
    loaded_files: Mapping[str, Any] | None,
    record_root: Path | None,
    store: ParityStore,
    prefer_cas_metrics: bool,
    target_repo_roots: Sequence[str | Path],
    reference_repo_roots: Sequence[str | Path],
    evidence_script_paths: Sequence[Path],
    evidence_script_shas: Sequence[str],
    record_id: str,
    parity_mode: str,
    sealed_reference: SealedReference | None = None,
    passing: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]] | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    from bathos.parity.selectors import (
        SelectorEmptyMatchError,
        SelectorSchemaError,
        resolve_cell_selector,
    )

    raw_expect = nc_spec.get("expect_cells")
    if raw_expect is None:
        return False, ["nc_expect_cells_mismatch"], {"error": "expect_cells missing"}
    expect_mode = str(nc_spec.get("expect_cells_mode") or "exact").strip()
    domain_scope = str(nc_spec.get("domain_scope") or "").strip()
    if not domain_scope and isinstance(raw_expect, Sequence):
        for item in raw_expect:
            if isinstance(item, Mapping) and isinstance(item.get("domain_scope"), str):
                domain_scope = str(item["domain_scope"]).strip()
                break
    if not domain_scope:
        domain_scope = "agreeing_only"

    fail_flags: list[str] = []
    try:
        resolved_expect = set(resolve_cell_selector(raw_expect, use_cells, allow_domain_scope=True))
    except (SelectorSchemaError, SelectorEmptyMatchError) as exc:
        return False, ["nc_expect_cells_mismatch"], {"error": str(exc)}

    if domain_scope == "agreeing_only":
        domain_ids = {str(c["cell_id"]) for c in use_cells if str(c.get("verdict", "")) == "pass"}
    else:
        domain_ids = {
            str(c["cell_id"])
            for c in use_cells
            if str(c.get("verdict", "")) not in {"waived", "not_covered", "not_run"}
        }

    if resolved_expect and not domain_ids:
        fail_flags.append("nc_empty_domain")
    if domain_scope == "agreeing_only" and (resolved_expect - domain_ids):
        fail_flags.append("nc_expect_includes_baseline_fail")
    if fail_flags:
        return (
            False,
            fail_flags,
            {
                "expected_cells": sorted(resolved_expect),
                "domain_cells": sorted(domain_ids),
                "domain_scope": domain_scope,
            },
        )

    if not nc_valid_header or not isinstance(nc_payload, Mapping):
        return (
            False,
            ["use_not_discriminated"],
            {
                "expected_cells": sorted(resolved_expect),
                "domain_cells": sorted(domain_ids),
            },
        )

    cell_specs_list = [
        cs
        for cs in (nc_payload.get("cell_specs") or ())
        if isinstance(cs, Mapping) and cs.get("cell_id")
    ]
    cell_specs_by_id = {str(cs["cell_id"]): cs for cs in cell_specs_list}
    raw_tested = nc_payload.get("tested_cell_ids")
    if isinstance(raw_tested, Sequence) and not isinstance(raw_tested, (str, bytes)):
        tested_ids = {str(x).strip() for x in raw_tested if str(x).strip()}
    else:
        tested_ids = set(cell_specs_by_id)

    missing_domain = sorted(domain_ids - tested_ids)
    if missing_domain:
        return (
            False,
            ["nc_incomplete_domain"],
            {
                "expected_cells": sorted(resolved_expect),
                "domain_cells": sorted(domain_ids),
                "missing_domain": missing_domain,
            },
        )

    raw_npz = _decode_nc_npz(npz_path) if npz_path is not None else None
    if raw_npz is not None:
        raw_npz = _join_string_arrays(raw_npz, nc_payload)
    cell_by_id = {str(c["cell_id"]): c for c in use_cells}
    observed_failed: set[str] = set()
    is_custom = _is_custom_metric_use(eff_use)

    for cid in sorted(domain_ids):
        cs = cell_specs_by_id.get(cid)
        cell_row = cell_by_id[cid]
        tid = cell_row.get("tolerance_ref") or cell_row.get("tolerance_id")
        cell_tol = tols_by_id.get(str(tid)) if tid else None
        cell_ours, cell_ref = _extract_cell_nc_arrays(cid, cs, raw_npz)
        cs_per_input = cs.get("per_input") if isinstance(cs, Mapping) else None

        call_problem = _nc_cell_call_problem(
            cid=cid,
            nc_payload=nc_payload,
            cell_spec=cs,
            cell_ours=cell_ours,
            cell_ref=cell_ref,
            raw_npz=raw_npz,
            use=eff_use,
            sealed=sealed_reference,
            loaded_files=loaded_files,
            per_input_allowed=_per_input_allowed(eff_use, use_cells),
        )
        # A cell with no evidence at all is reported as incomplete below, not as a missing call.
        if call_problem and (cell_ours or cell_ref or cs_per_input):
            return (
                False,
                ["use_not_discriminated"],
                {
                    "expected_cells": sorted(resolved_expect),
                    "domain_cells": sorted(domain_ids),
                    "g25_failed_cell": cid,
                    "call_problem": call_problem,
                },
            )

        if cell_ours and cell_ref:
            try:
                failed = _arrays_fail_use_rule(
                    cell_ours,
                    cell_ref,
                    use=eff_use,
                    tol=cell_tol,
                    loaded_files=loaded_files,
                    record_root=record_root,
                    store=store,
                    prefer_cas_metrics=prefer_cas_metrics,
                    target_repo_roots=target_repo_roots,
                    reference_repo_roots=reference_repo_roots,
                    evidence_script_paths=evidence_script_paths,
                    evidence_script_shas=evidence_script_shas,
                    record_id=record_id,
                    parity_mode=parity_mode,
                )
            except DecisionFunctionResolutionError as exc:
                return (
                    False,
                    ["use_not_discriminated"],
                    {
                        "expected_cells": sorted(resolved_expect),
                        "domain_cells": sorted(domain_ids),
                        "decision_function_unresolved": str(exc),
                        "unresolved_cell": cid,
                    },
                )
        elif not is_custom and isinstance(cs_per_input, Mapping) and cs_per_input:
            try:
                _verify_behavioural_decision_fn_resolvable(
                    eff_use,
                    record_root=record_root,
                    store=store,
                    prefer_cas_metrics=prefer_cas_metrics,
                )
                failed = _per_input_fails_use_rule(cs_per_input, use=eff_use)
            except DecisionFunctionResolutionError as exc:
                return (
                    False,
                    ["use_not_discriminated"],
                    {
                        "expected_cells": sorted(resolved_expect),
                        "domain_cells": sorted(domain_ids),
                        "decision_function_unresolved": str(exc),
                        "unresolved_cell": cid,
                    },
                )
        else:
            return (
                False,
                ["nc_incomplete_domain"],
                {
                    "expected_cells": sorted(resolved_expect),
                    "domain_cells": sorted(domain_ids),
                    "missing_evidence_cell": cid,
                },
            )

        if failed:
            unbroken = unbroken_problem(
                cell_ours, cell_ref, [passing[cid]] if passing and cid in passing else []
            )
            if unbroken:
                return (
                    False,
                    ["use_not_discriminated"],
                    {
                        "expected_cells": sorted(resolved_expect),
                        "domain_cells": sorted(domain_ids),
                        "g25_failed_cell": cid,
                        "call_problem": unbroken,
                    },
                )
            observed_failed.add(cid)

    obs_in_domain = observed_failed & domain_ids
    missing_cells = sorted(resolved_expect - obs_in_domain)
    extra_cells = sorted(obs_in_domain - resolved_expect)
    ok = not missing_cells if expect_mode == "subset" else not missing_cells and not extra_cells
    diag = {
        "expected_cells": sorted(resolved_expect),
        "domain_cells": sorted(domain_ids),
        "observed_failed_cells": sorted(obs_in_domain),
        "missing_cells": missing_cells,
        "extra_cells": extra_cells,
        "expect_cells_mode": expect_mode,
        "domain_scope": domain_scope,
    }
    if not ok:
        return False, ["nc_expect_cells_mismatch"], diag
    return True, [], diag


def _nc_header_problem(
    nc_obj: Mapping[str, Any],
    *,
    terminal_run_ids: set[str] | None,
    metric_actor: JudgementActor | None,
) -> dict[str, str] | None:
    """Why a stored control is refused before its metric is read, or ``None``."""
    run_id = str(nc_obj.get("run_id") or "").strip()
    nc_run_id = str(nc_obj.get("nc_run_id") or run_id).strip()
    for rid in dict.fromkeys((run_id, nc_run_id)):
        if not rid or terminal_run_ids is None or rid not in terminal_run_ids:
            return problem(
                RUN_NOT_FINISHED, f"run id {rid!r} is not a completed, unarchived run of this project in the catalog "
                "(give the full run id)"
            )
    try:
        crashed = int(nc_obj.get("n_crashed", 0)) != 0
    except (TypeError, ValueError):
        crashed = True
    if crashed:
        return problem(CRASHED, f"n_crashed={nc_obj.get('n_crashed')!r}")
    location = str(nc_obj.get("defect_location", "implementation"))
    if location in {"evidence_script_output", "script_output_only", "evidence_only"}:
        return problem(DEFECT_OUTSIDE, f"defect_location={location!r}")
    if metric_actor is None:
        return problem(ACTOR_NOT_INDEPENDENT, "the use has no metric judgement to compare with")
    try:
        same = independence_problem(parse_actor(nc_obj.get("actor")), metric_actor)
    except JudgementError as exc:
        same = f"the control's actor cannot be identified ({exc})"
    if same:
        return problem(ACTOR_NOT_INDEPENDENT, same)
    return None


def _pinned_rid_for(
    store: ParityStore,
    record_id: str,
    use_id: str,
    nc_id: str | None,
    pinned: Sequence[str],
    choice: Mapping[str, str] | None = None,
) -> str | None:
    """The run id of one control: what *choice* names for it (by file stem), if it names one.

    Without that, by its snapshot, never by the order of the list.
    """
    if chosen := (choice or {}).get(control_stem(use_id, nc_id)):
        return chosen
    if not pinned:
        return None
    try:
        json_p, _ = _nc_path(store, record_id, use_id, nc_id=nc_id)
        if json_p.exists():
            obj = json.loads(json_p.read_text(encoding="utf-8"))
            current = str(obj.get("nc_run_id") or obj.get("run_id") or "").strip()
            if current in pinned:
                return current
        for rid in pinned:
            if _nc_path(store, record_id, use_id, nc_id=nc_id, nc_run_id=rid)[0].exists():
                return rid
    except (ValueError, UnicodeDecodeError, OSError):
        pass
    return pinned[0]


def check_g23_use_discrimination(
    store: ParityStore,
    *,
    record_id: str,
    cells: list[dict[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    tols_by_id: Mapping[str, Mapping[str, Any]],
    terminal_run_ids: set[str] | None = None,
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]] | None = None,
    nc_loaded_files_by_run_id: Mapping[str, Mapping[str, Any]] | None = None,
    judgement_mark: str | None = None,
    enforce_judgement_mark: bool = False,
    record_root: Path | None = None,
    prefer_cas_metrics: bool = False,
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
    parity_mode: str = "confirmatory",
    pinned_nc_run_ids_by_use: Mapping[str, Sequence[str]] | None = None,
    nc_run_ids_by_control: Mapping[str, str] | None = None,
    g23_diagnostics_out: dict[str, Any] | None = None,
    sealed_references: Any = None,
    problems_out: list[dict[str, str]] | None = None,
    port_arrays_by_cell: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]] | None = None,
    untied_out: list[dict[str, str]] | None = None,
) -> None:
    """Verify every cell's active use has a discriminating, terminal, independent negative control.

    *sealed_references* is set, per use id, when the authoritative reference is a sealed dump. Each
    control that does not count adds one entry to *problems_out* saying why.
    """
    use_tol_map: dict[str, Mapping[str, Any] | None] = {}
    cells_by_use: dict[str, list[dict[str, Any]]] = {}
    for c in cells:
        uid_row = str(c.get("use_id", ""))
        cells_by_use.setdefault(uid_row, []).append(c)
        tid = c.get("tolerance_ref") or c.get("tolerance_id")
        if tid and str(tid) in tols_by_id:
            use_tol_map.setdefault(uid_row, tols_by_id[str(tid)])

    checked: dict[str, bool] = {}
    failure_flags_by_use: dict[str, list[str]] = {}
    has_expect_by_use: dict[str, bool] = {}

    # Taken before any verdict is lowered below.
    passing = {
        str(c["cell_id"]): (port_arrays_by_cell or {})[str(c["cell_id"])]
        for c in cells
        if c.get("verdict") == "pass" and str(c.get("cell_id")) in (port_arrays_by_cell or {})
    }

    for c in cells:
        verdict = str(c.get("verdict", ""))
        cid = str(c["cell_id"])
        eff_use = (effective_uses_by_cell_id or {}).get(cid) or uses_by_id.get(
            str(c.get("use_id", ""))
        )
        if not isinstance(eff_use, Mapping):
            continue
        uid = str(eff_use.get("id") or c.get("use_id", ""))
        has_expect = _use_declares_expect_cells(eff_use)
        has_expect_by_use[uid] = has_expect

        if not has_expect and verdict not in {"pass", "inconclusive", "not_run"}:
            continue
        if has_expect and verdict in {"waived", "not_covered"}:
            continue

        if uid not in checked:
            neg_list = eff_use.get("negative_controls")
            if isinstance(neg_list, Sequence) and not isinstance(neg_list, (str, bytes)):
                nc_specs: list[tuple[str | None, Mapping[str, Any]]] = []
                invalid_list = False
                for item in neg_list:
                    if (
                        isinstance(item, Mapping)
                        and isinstance(item.get("id"), str)
                        and item["id"].strip()
                    ):
                        nc_specs.append((str(item["id"]).strip(), item))
                    else:
                        invalid_list = True
                if not nc_specs:
                    invalid_list = True
            else:
                neg_single = eff_use.get("negative_control")
                nc_specs = [(None, neg_single if isinstance(neg_single, Mapping) else {})]
                invalid_list = False

            ok = not invalid_list
            if invalid_list and problems_out is not None:
                why_list = problem(
                    UNREADABLE, "negative_controls must be a non-empty list of tables with an id"
                )
                problems_out.append({"use_id": uid, **why_list})
            use_fail_flags: list[str] = []
            cm_actor = _choose_metric_actor_for_use(
                store,
                eff_use,
                judgement_mark=judgement_mark,
                enforce_judgement_mark=enforce_judgement_mark,
            )
            pinned_rids = list((pinned_nc_run_ids_by_use or {}).get(uid) or ())
            if ok:
                for nc_id, nc_spec in nc_specs:
                    pinned_rid = _pinned_rid_for(
                        store, record_id, uid, nc_id, pinned_rids, nc_run_ids_by_control
                    )
                    one_ok = False
                    why: dict[str, str] | None = None
                    try:
                        json_p, npz_p = _nc_path(
                            store, record_id, uid, nc_id=nc_id, nc_run_id=pinned_rid
                        )
                        if pinned_rid is not None and not json_p.exists():
                            # Legacy fallback if snapshot predated write_negative_control_evidence snapshot emission
                            alt_json, alt_npz = _nc_path(store, record_id, uid, nc_id=nc_id)
                            if alt_json.exists():
                                try:
                                    alt_obj = json.loads(alt_json.read_text(encoding="utf-8"))
                                except (ValueError, UnicodeDecodeError, OSError):
                                    alt_obj = None
                                if (
                                    isinstance(alt_obj, Mapping)
                                    and str(
                                        alt_obj.get("nc_run_id") or alt_obj.get("run_id") or ""
                                    ).strip()
                                    == pinned_rid
                                ):
                                    json_p, npz_p = alt_json, alt_npz
                    except ValueError:
                        json_p, npz_p = None, None

                    nc_obj: Mapping[str, Any] | None = None
                    header_ok = False
                    nc_lf: Mapping[str, Any] | None = None
                    if json_p is not None and npz_p is not None and json_p.exists():
                        try:
                            parsed_nc = json.loads(json_p.read_text(encoding="utf-8"))
                        except (ValueError, UnicodeDecodeError, OSError):
                            parsed_nc = None
                        if isinstance(parsed_nc, Mapping):
                            nc_obj = parsed_nc
                            nc_run_id = str(nc_obj.get("run_id") or "").strip()
                            why = _nc_header_problem(
                                nc_obj,
                                terminal_run_ids=terminal_run_ids,
                                metric_actor=cm_actor,
                            )
                            header_ok = why is None
                            nc_lf = (nc_loaded_files_by_run_id or {}).get(nc_run_id)

                    if nc_obj is None:
                        missing = json_p is None or not json_p.exists()
                        why = problem(NO_CONTROL if missing else UNREADABLE)

                    if nc_spec.get("expect_cells") is not None:
                        use_cells_list = cells_by_use.get(str(c.get("use_id", "")), [])
                        one_ok, item_flags, diag = _evaluate_expect_cells_for_nc(
                            nc_payload=nc_obj,
                            npz_path=npz_p,
                            nc_spec=nc_spec,
                            eff_use=eff_use,
                            use_cells=use_cells_list,
                            tols_by_id=tols_by_id,
                            nc_valid_header=header_ok,
                            loaded_files=nc_lf,
                            record_root=record_root,
                            store=store,
                            prefer_cas_metrics=prefer_cas_metrics,
                            target_repo_roots=target_repo_roots,
                            reference_repo_roots=reference_repo_roots,
                            evidence_script_paths=evidence_script_paths,
                            evidence_script_shas=evidence_script_shas,
                            record_id=record_id,
                            parity_mode=parity_mode,
                            sealed_reference=(sealed_references or {}).get(uid),
                            passing=passing,
                        )
                        if not one_ok and why is None:
                            why = diag.get("call_problem") or problem(
                                DID_NOT_FAIL, ", ".join(item_flags)
                            )
                        if g23_diagnostics_out is not None:
                            g23_diagnostics_out[uid if nc_id is None else f"{uid}::{nc_id}"] = diag
                        for fl in item_flags:
                            if fl not in use_fail_flags:
                                use_fail_flags.append(fl)
                    elif header_ok and nc_obj is not None and npz_p is not None:
                        use_cells = cells_by_use.get(str(c.get("use_id", "")), [])
                        sealed_use = (sealed_references or {}).get(uid)
                        allowed = _per_input_allowed(eff_use, use_cells)
                        why = control_call_problem(
                            nc_obj,
                            npz_p,
                            use=eff_use,
                            sealed=sealed_use,
                            loaded_files=nc_lf,
                            per_input_allowed=allowed,
                        )
                        if why is None:
                            try:
                                one_ok = _nc_failed_gating_metric(
                                    nc_obj,
                                    npz_p,
                                    use=eff_use,
                                    tol=use_tol_map.get(uid)
                                    or use_tol_map.get(str(c.get("use_id", ""))),
                                    loaded_files=nc_lf,
                                    record_root=record_root,
                                    store=store,
                                    prefer_cas_metrics=prefer_cas_metrics,
                                    target_repo_roots=target_repo_roots,
                                    reference_repo_roots=reference_repo_roots,
                                    evidence_script_paths=evidence_script_paths,
                                    evidence_script_shas=evidence_script_shas,
                                    record_id=record_id,
                                    parity_mode=parity_mode,
                                    calls_checked=True,
                                )
                            except DecisionFunctionResolutionError:
                                one_ok = False
                        if one_ok:
                            raw = _decode_nc_npz(npz_p) or {}
                            sides = [
                                _join_string_arrays(
                                    {
                                        k[len(p) :]: v
                                        for k, v in raw.items()
                                        if k.startswith(p)
                                    },
                                    nc_obj,
                                    p,
                                )
                                for p in ("ours__", "ref__")
                            ]
                            why = unbroken_problem(
                                sides[0],
                                sides[1],
                                [
                                    passing[str(x["cell_id"])]
                                    for x in use_cells
                                    if str(x["cell_id"]) in passing
                                ],
                            )
                            if why:
                                why = {**why, "detail": f"{why['detail']}. {EXPECT_CELLS_HINT}"}
                            one_ok = why is None

                    if not one_ok:
                        ok = False
                        if problems_out is not None:
                            if (
                                why is None or why["reason"] == DID_NOT_FAIL
                            ) and npz_p is not None:
                                nc_masks = stored_mask_keys(
                                    str(eff_use.get("parity_kind", "")),
                                    eff_use,
                                    [
                                        {
                                            k.split("__", 1)[-1]: v
                                            for k, v in (_decode_nc_npz(npz_p) or {}).items()
                                        }
                                    ],
                                )
                                if nc_masks:
                                    why = problem(DID_NOT_FAIL, f"it {stored_mask_text(nc_masks)}")
                            entry = {"use_id": uid, **(why or problem(DID_NOT_FAIL))}
                            if nc_id is not None:
                                entry["nc_id"] = nc_id
                            problems_out.append(entry)
                    elif untied_out is not None and nc_obj is not None:
                        records = list(nc_obj.get("compared_calls") or [])
                        for cs in nc_obj.get("cell_specs") or ():
                            records += list((cs or {}).get("compared_calls") or [])
                        if any(not (r or {}).get("bth_run_id") for r in records):
                            item = {"use_id": uid}
                            if nc_id is not None:
                                item["nc_id"] = nc_id
                            untied_out.append(item)
            checked[uid] = ok
            failure_flags_by_use[uid] = use_fail_flags

        if not checked[uid]:
            flags = list(c.get("flags") or [])
            if "use_not_discriminated" not in flags:
                flags.append("use_not_discriminated")
            for fl in failure_flags_by_use.get(uid, ()):
                if fl not in flags:
                    flags.append(fl)
            c["flags"] = sorted(flags)
            if verdict in ("pass", "declared_deviation"):
                c["verdict"] = "inconclusive"
                c["achieved_kinds"] = []
