"""Out-of-range refusal probe and pure-AST silent parameter clamping lint (#7205).

Provides:
- Pure-stdlib zero-import AST detection of silent parameter clamping
  (``min``/``max`` with >=2 args, ``np.clip``, ``jnp.clip``, ``torch.clamp``,
  ``torch.clip``, and ``.clip``/``.clamp``/``.clamp_`` methods) on declared
  parity entrypoints and parameters (e.g. ``BREP_BENCH_PARAMS``).
- Negative-control out-of-range refusal probe & verbatim parameter forwarding
  verification for parameterized parity harnesses.
"""

from __future__ import annotations

import ast
import copy
import inspect
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from bathos.parity.schema import ValidationIssue

logger = logging.getLogger(__name__)

PARITY_SILENT_CLAMPING_CODE = "PARITY_SILENT_CLAMPING"

_ARRAY_MODULE_ROOTS = frozenset({"numpy", "jax", "torch"})
_CLIP_METHOD_NAMES = frozenset(
    {"clip", "clamp", "clamp_", "clamp_min", "clamp_max", "clamp_min_", "clamp_max_"}
)
_BUILTIN_CLAMP_NAMES = frozenset({"min", "max"})
_DEFAULT_REFUSAL_EXCEPTIONS: tuple[type[BaseException], ...] = (
    ValueError,
    TypeError,
    AssertionError,
    RuntimeError,
)


@dataclass(frozen=True, slots=True)
class ClampingFinding:
    """One silent parameter-clamping occurrence flagged by the AST detector."""

    path: str
    lineno: int
    col_offset: int
    function_name: str
    kind: str
    parameter: str
    callee: str
    snippet: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_validation_issue(self) -> ValidationIssue:
        loc = f"{self.path}:{self.lineno}"
        return ValidationIssue(loc, PARITY_SILENT_CLAMPING_CODE, self.message)


@dataclass(frozen=True, slots=True)
class RefusalProbeCase:
    """One negative-control out-of-range parameter case for a parity harness."""

    name: str
    params: Mapping[str, Any]
    expected_exceptions: tuple[type[BaseException], ...] = _DEFAULT_REFUSAL_EXCEPTIONS
    expected_message_pattern: str | None = None


@dataclass(frozen=True, slots=True)
class RefusalProbeCaseResult:
    """Outcome of executing a single :class:`RefusalProbeCase`."""

    name: str
    passed: bool
    refused: bool
    error_type: str | None = None
    error_message: str | None = None
    returned_value_repr: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class RefusalProbeReport:
    """Aggregate report from :func:`run_out_of_range_refusal_probe`."""

    ok: bool
    cases: tuple[RefusalProbeCaseResult, ...]
    baseline_checked: bool
    baseline_ok: bool
    clamping_findings: tuple[ClampingFinding, ...]
    verbatim_forwarding_ok: bool
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "baseline_checked": self.baseline_checked,
            "baseline_ok": self.baseline_ok,
            "verbatim_forwarding_ok": self.verbatim_forwarding_ok,
            "summary": self.summary,
            "cases": [c.to_dict() for c in self.cases],
            "clamping_findings": [f.to_dict() for f in self.clamping_findings],
        }


# --------------------------------------------------------------------------- AST clamping scanner


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _collect_import_aliases(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    """Map imported module aliases (``np -> numpy``) and direct call aliases (``clip -> numpy.clip``)."""
    mod_aliases: dict[str, str] = {}
    fn_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _ARRAY_MODULE_ROOTS:
                    local = alias.asname or alias.name
                    mod_aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root not in _ARRAY_MODULE_ROOTS:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                full = f"{node.module}.{alias.name}"
                if alias.name in _CLIP_METHOD_NAMES:
                    fn_aliases[local] = full
                else:
                    mod_aliases[local] = full
    return mod_aliases, fn_aliases


def _root_identifiers(node: ast.AST) -> set[str]:
    """Return identifier roots referenced by *node* (e.g. ``params`` in ``params['r']``)."""
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
    return names


def _resolve_clamp_call(
    call: ast.Call,
    mod_aliases: Mapping[str, str],
    fn_aliases: Mapping[str, str],
) -> tuple[str, str, list[ast.AST]] | None:
    """Classify *call* as a potential clamp/clip expression.

    Returns ``(kind, callee_label, inspected_value_nodes)`` or ``None``.
    """
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in _BUILTIN_CLAMP_NAMES:
            # Single-argument min(xs)/max(xs) is a reduction, not parameter clamping.
            if len(call.args) < 2:
                return None
            return f"builtin_{func.id}", func.id, list(call.args)
        if func.id in fn_aliases:
            target = fn_aliases[func.id]
            nodes: list[ast.AST] = []
            if call.args:
                nodes.append(call.args[0])
            for kw in call.keywords:
                if kw.arg in {"a", "x", "input", "tensor"}:
                    nodes.append(kw.value)
            return "array_clip", target, nodes
        return None

    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr not in _CLIP_METHOD_NAMES:
            return None
        dotted = _dotted_name(func.value)
        if dotted is not None:
            parts = dotted.split(".")
            resolved_root = mod_aliases.get(parts[0], parts[0])
            resolved_mod = (
                ".".join([resolved_root, *parts[1:]]) if len(parts) > 1 else resolved_root
            )
            if resolved_mod in {"numpy", "jax.numpy", "torch"} or resolved_mod.startswith(
                ("numpy.", "jax.numpy.", "torch.")
            ):
                nodes = []
                if call.args:
                    nodes.append(call.args[0])
                for kw in call.keywords:
                    if kw.arg in {"a", "x", "input", "tensor"}:
                        nodes.append(kw.value)
                return f"array_{attr}", f"{resolved_mod}.{attr}", nodes
        # Method call on an expression/array/tensor: ``x.clip(...)`` or ``t.clamp_(...)``
        return f"method_{attr}", f".{attr}", [func.value]

    return None


def _function_param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = fn.args
    names: set[str] = set()
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        if arg.arg not in {"self", "cls"}:
            names.add(arg.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out.extend(_target_names(elt))
        return out
    return []


def _scan_stmt_block(
    stmts: Sequence[ast.stmt],
    *,
    path_str: str,
    lines: Sequence[str],
    function_name: str,
    tracked: set[str],
    explicit_filter: set[str] | None,
    mod_aliases: Mapping[str, str],
    fn_aliases: Mapping[str, str],
    findings: list[ClampingFinding],
    entrypoint_filter: set[str] | None,
) -> set[str]:
    local_tracked = set(tracked)
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_params = _function_param_names(stmt)
            if entrypoint_filter is not None and stmt.name not in entrypoint_filter:
                continue
            if explicit_filter is not None:
                sub_tracked = (explicit_filter & fn_params) | (local_tracked & explicit_filter)
                # Also keep module-level / global parameter names (e.g. BREP_BENCH_PARAMS)
                sub_tracked |= {p for p in explicit_filter if p in local_tracked or p.isupper()}
            else:
                sub_tracked = set(fn_params) | {p for p in local_tracked if p.isupper()}
            _scan_stmt_block(
                stmt.body,
                path_str=path_str,
                lines=lines,
                function_name=stmt.name,
                tracked=sub_tracked,
                explicit_filter=explicit_filter,
                mod_aliases=mod_aliases,
                fn_aliases=fn_aliases,
                findings=findings,
                entrypoint_filter=None,
            )
            continue

        if isinstance(stmt, ast.ClassDef):
            _scan_stmt_block(
                stmt.body,
                path_str=path_str,
                lines=lines,
                function_name=function_name,
                tracked=local_tracked,
                explicit_filter=explicit_filter,
                mod_aliases=mod_aliases,
                fn_aliases=fn_aliases,
                findings=findings,
                entrypoint_filter=entrypoint_filter,
            )
            continue

        if entrypoint_filter is not None and function_name == "<module>":
            # When caller restricts to specific entrypoints, still record module-level aliases
            # without scanning non-entrypoint module statements for clamping.
            if isinstance(stmt, ast.Assign):
                rhs_names = _root_identifiers(stmt.value)
                if rhs_names & local_tracked:
                    for t in stmt.targets:
                        local_tracked.update(_target_names(t))
            continue

        for sub in ast.walk(stmt):
            if not isinstance(sub, ast.Call):
                continue
            resolved = _resolve_clamp_call(sub, mod_aliases, fn_aliases)
            if resolved is None:
                continue
            kind, callee, val_nodes = resolved
            referenced: set[str] = set()
            for vn in val_nodes:
                referenced.update(_root_identifiers(vn))
            matched = sorted(referenced & local_tracked)
            if not matched:
                continue
            lineno = getattr(sub, "lineno", stmt.lineno)
            col = getattr(sub, "col_offset", 0)
            snippet = lines[lineno - 1].strip() if 1 <= lineno <= len(lines) else ""
            param_desc = ", ".join(matched)
            findings.append(
                ClampingFinding(
                    path=path_str,
                    lineno=lineno,
                    col_offset=col,
                    function_name=function_name,
                    kind=kind,
                    parameter=matched[0],
                    callee=callee,
                    snippet=snippet,
                    message=(
                        f"Silent parameter clamping via {callee} on {param_desc} "
                        f"in {function_name}; forward parameters verbatim and fail closed on out-of-range inputs"
                    ),
                )
            )

        # Propagate parameter taint through local assignments (x = params["r"], r = float(x), etc.)
        if isinstance(stmt, ast.Assign):
            rhs_names = _root_identifiers(stmt.value)
            if rhs_names & local_tracked:
                for t in stmt.targets:
                    local_tracked.update(_target_names(t))
        elif (
            (isinstance(stmt, ast.AnnAssign) and stmt.value is not None)
            or isinstance(stmt, ast.AugAssign)
        ) and stmt.value is not None:
            if _root_identifiers(stmt.value) & local_tracked:
                local_tracked.update(_target_names(stmt.target))

        # Recurse into control-flow bodies and merge post-branch taint aliases back.
        branch_tracked: set[str] = set()
        for child_body_attr in ("body", "orelse", "finalbody"):
            child = getattr(stmt, child_body_attr, None)
            if isinstance(child, list) and child:
                branch_tracked.update(
                    _scan_stmt_block(
                        child,
                        path_str=path_str,
                        lines=lines,
                        function_name=function_name,
                        tracked=local_tracked,
                        explicit_filter=explicit_filter,
                        mod_aliases=mod_aliases,
                        fn_aliases=fn_aliases,
                        findings=findings,
                        entrypoint_filter=entrypoint_filter,
                    )
                )
        handlers = getattr(stmt, "handlers", None)
        if isinstance(handlers, list):
            for h in handlers:
                if isinstance(h, ast.ExceptHandler):
                    branch_tracked.update(
                        _scan_stmt_block(
                            h.body,
                            path_str=path_str,
                            lines=lines,
                            function_name=function_name,
                            tracked=local_tracked,
                            explicit_filter=explicit_filter,
                            mod_aliases=mod_aliases,
                            fn_aliases=fn_aliases,
                            findings=findings,
                            entrypoint_filter=entrypoint_filter,
                        )
                    )
        local_tracked.update(branch_tracked)
    return local_tracked


def detect_silent_clamping_in_source(
    source: str,
    *,
    path: str | Path = "<string>",
    parameter_names: Collection[str] | None = None,
    entrypoint_names: Collection[str] | None = None,
) -> list[ClampingFinding]:
    """Pure-AST detector for silent parameter clamping in Python source (#7205).

    Never imports target modules. Flags ``min``/``max`` (>=2 args), ``np.clip``,
    ``jnp.clip``, ``torch.clamp``, ``torch.clip``, and ``.clip``/``.clamp``/``.clamp_``
    when applied to declared parameters or variables derived from them.
    """
    path_str = str(path)
    lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=path_str)
    except SyntaxError as exc:
        return [
            ClampingFinding(
                path=path_str,
                lineno=exc.lineno or 1,
                col_offset=exc.offset or 0,
                function_name="<module>",
                kind="syntax_error",
                parameter="",
                callee="",
                snippet="",
                message=f"Could not parse {path_str} for clamping lint: {exc.msg}",
            )
        ]

    mod_aliases, fn_aliases = _collect_import_aliases(tree)
    explicit_filter = (
        {str(p).strip() for p in parameter_names if str(p).strip()}
        if parameter_names is not None
        else None
    )
    ep_filter = (
        {str(e).strip() for e in entrypoint_names if str(e).strip()}
        if entrypoint_names is not None
        else None
    )
    initial_tracked = set(explicit_filter) if explicit_filter is not None else set()

    findings: list[ClampingFinding] = []
    _scan_stmt_block(
        tree.body,
        path_str=path_str,
        lines=lines,
        function_name="<module>",
        tracked=initial_tracked,
        explicit_filter=explicit_filter,
        mod_aliases=mod_aliases,
        fn_aliases=fn_aliases,
        findings=findings,
        entrypoint_filter=ep_filter,
    )
    # Deduplicate same (path, lineno, col_offset, callee) from nested body traversal
    seen: set[tuple[str, int, int, str]] = set()
    unique: list[ClampingFinding] = []
    for f in findings:
        key = (f.path, f.lineno, f.col_offset, f.callee)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    unique.sort(key=lambda f: (f.lineno, f.col_offset, f.callee))
    return unique


def scan_file_for_silent_clamping(
    path: str | Path,
    *,
    parameter_names: Collection[str] | None = None,
    entrypoint_names: Collection[str] | None = None,
) -> list[ClampingFinding]:
    """Scan a Python file on disk for silent parameter clamping without importing it."""
    fpath = Path(path)
    try:
        source = fpath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [
            ClampingFinding(
                path=str(fpath),
                lineno=1,
                col_offset=0,
                function_name="<module>",
                kind="unreadable_file",
                parameter="",
                callee="",
                snippet="",
                message=f"Could not read {fpath} for clamping lint: {exc}",
            )
        ]
    return detect_silent_clamping_in_source(
        source,
        path=fpath,
        parameter_names=parameter_names,
        entrypoint_names=entrypoint_names,
    )


def _extract_declaration_seams_and_params(
    declaration: Mapping[str, Any],
    *,
    repo_root: Path,
) -> tuple[list[Path], set[str], list[ValidationIssue]]:
    """Collect candidate Python files, parameter names, and missing-path issues from *declaration*."""
    files: list[Path] = []
    seen_files: set[Path] = set()
    params: set[str] = set()
    missing_issues: list[ValidationIssue] = []

    def _add_path(raw: str, *, field_path: str) -> None:
        clean = raw.strip()
        if not clean:
            return
        if ":" in clean and not Path(clean).is_absolute():
            mod_part, _, _attr_part = clean.partition(":")
            clean = mod_part.strip()
        cand = Path(clean)
        if not cand.is_absolute():
            cand = (repo_root / cand).resolve()
        if not cand.exists():
            missing_issues.append(
                ValidationIssue(
                    field_path,
                    PARITY_SILENT_CLAMPING_CODE,
                    f"Declared implementation path does not exist under {repo_root}: {raw!r}",
                )
            )
            return
        if cand.is_dir():
            for py in sorted(cand.rglob("*.py")):
                rp = py.resolve()
                if rp not in seen_files:
                    seen_files.add(rp)
                    files.append(rp)
        elif cand.is_file() and cand.suffix == ".py":
            rp = cand.resolve()
            if rp not in seen_files:
                seen_files.add(rp)
                files.append(rp)

    impl = declaration.get("implementation")
    if isinstance(impl, Mapping):
        for idx, p in enumerate(impl.get("paths") or ()):
            if isinstance(p, str):
                _add_path(p, field_path=f"implementation.paths[{idx}]")

    for idx, comp in enumerate(declaration.get("component") or ()):
        if not isinstance(comp, Mapping):
            continue
        for key in ("implementation_seam", "entrypoint"):
            val = comp.get(key)
            if isinstance(val, str):
                _add_path(val, field_path=f"component[{idx}].{key}")

    for cell in declaration.get("cell_plan") or ():
        if not isinstance(cell, Mapping):
            continue
        for field_name in ("knob_setting", "axis_value"):
            val = cell.get(field_name)
            if isinstance(val, Mapping):
                for k in val:
                    if isinstance(k, str) and k.strip():
                        params.add(k.strip())

    return files, params, missing_issues


def check_declaration_parameter_clamping(
    declaration: Mapping[str, Any],
    *,
    repo_root: Path | str,
    parameter_names: Collection[str] | None = None,
) -> list[ValidationIssue]:
    """Scan all Python implementation/seam files named by *declaration* for silent clamping.

    Scans every function across declared ``[implementation].paths`` and component seam
    files (not just top-level entrypoint symbols) so helper-module clamping is never skipped.
    """
    root = Path(repo_root).resolve()
    files, decl_params, missing_issues = _extract_declaration_seams_and_params(
        declaration, repo_root=root
    )
    eff_params: set[str] | None
    if parameter_names is not None:
        eff_params = {str(p).strip() for p in parameter_names if str(p).strip()} | decl_params
    else:
        eff_params = None

    issues: list[ValidationIssue] = list(missing_issues)
    for fpath in files:
        findings = scan_file_for_silent_clamping(
            fpath,
            parameter_names=eff_params,
            entrypoint_names=None,
        )
        for finding in findings:
            issues.append(finding.to_validation_issue())
    return issues


# --------------------------------------------------------------------------- refusal probe harness


def _bind_harness_args(
    harness: Callable[..., Any],
    params: Mapping[str, Any],
    *,
    call_mode: Literal["auto", "mapping", "kwargs"],
) -> inspect.BoundArguments:
    copied = copy.deepcopy(dict(params))
    sig = inspect.signature(harness)
    if call_mode == "mapping":
        return sig.bind(copied)
    if call_mode == "kwargs":
        return sig.bind(**copied)

    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    use_mapping = len(positional) == 1 and not has_var_kw and positional[0].name not in copied
    return sig.bind(copied) if use_mapping else sig.bind(**copied)


def verify_verbatim_parameter_forwarding(
    harness: Callable[..., Any],
    params: Mapping[str, Any],
    *,
    spy_reader: Callable[[], Mapping[str, Any]],
    call_mode: Literal["auto", "mapping", "kwargs"] = "auto",
) -> tuple[bool, str]:
    """Verify *harness* forwards *params* verbatim to its inner target without silent clamping."""
    expected = copy.deepcopy(dict(params))
    try:
        bound = _bind_harness_args(harness, expected, call_mode=call_mode)
    except TypeError as exc:
        return False, f"harness signature mismatch: {exc}"
    try:
        harness(*bound.args, **bound.kwargs)
    except Exception as exc:
        # Even if the inner target subsequently refuses out-of-range parameters, the spy
        # records what reached it prior to refusal.
        logger.debug("Forwarding probe target raised after receiving params: %s", exc)
    observed = dict(spy_reader())
    mismatches: list[str] = []
    for key, exp_val in expected.items():
        if key not in observed:
            mismatches.append(f"missing forwarded parameter {key!r}")
        elif observed[key] != exp_val:
            mismatches.append(
                f"parameter {key!r} modified in transit: expected {exp_val!r}, observed {observed[key]!r}"
            )
    if mismatches:
        return False, "; ".join(mismatches)
    return True, "parameters forwarded verbatim"


def run_out_of_range_refusal_probe(
    harness: Callable[..., Any],
    cases: Sequence[RefusalProbeCase],
    *,
    baseline_params: Mapping[str, Any] | None = None,
    call_mode: Literal["auto", "mapping", "kwargs"] = "auto",
    source_files: Sequence[str | Path] = (),
    parameter_names: Collection[str] | None = None,
    entrypoint_names: Collection[str] | None = None,
    spy_reader: Callable[[], Mapping[str, Any]] | None = None,
) -> RefusalProbeReport:
    """Run negative-control out-of-range refusal probes and optional AST clamping scan (#7205).

    Each :class:`RefusalProbeCase` MUST fail closed (raise one of ``expected_exceptions``);
    returning normally indicates silent clamping or silent coercion and fails the probe.
    """
    baseline_checked = baseline_params is not None
    baseline_ok = True
    baseline_mutated = False
    baseline_reason = ""
    if baseline_params is not None:
        snapshot = copy.deepcopy(dict(baseline_params))
        try:
            b_bound = _bind_harness_args(harness, baseline_params, call_mode=call_mode)
            harness(*b_bound.args, **b_bound.kwargs)
        except Exception as exc:
            baseline_ok = False
            baseline_reason = (
                f"Baseline parameters raised unexpectedly: {type(exc).__name__}: {exc}"
            )
        if dict(baseline_params) != snapshot:
            baseline_ok = False
            baseline_mutated = True
            baseline_reason = "Harness mutated baseline parameter mapping in place"

    case_results: list[RefusalProbeCaseResult] = []
    forwarding_mismatches: list[str] = []
    for case in cases:
        try:
            bound = _bind_harness_args(harness, case.params, call_mode=call_mode)
        except TypeError as exc:
            case_results.append(
                RefusalProbeCaseResult(
                    name=case.name,
                    passed=False,
                    refused=False,
                    error_type="TypeError",
                    error_message=str(exc),
                    reason=f"harness signature mismatch: {exc}",
                )
            )
            continue
        try:
            out = harness(*bound.args, **bound.kwargs)
        except BaseException as exc:  # noqa: BLE001 - inspect exact refusal exception class
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            matches_type = isinstance(exc, case.expected_exceptions)
            msg = str(exc)
            matches_msg = (
                re.search(case.expected_message_pattern, msg) is not None
                if case.expected_message_pattern
                else True
            )
            passed = matches_type and matches_msg
            reason = (
                "refused as expected"
                if passed
                else (
                    f"unexpected exception type {type(exc).__name__}"
                    if not matches_type
                    else f"error message {msg!r} did not match {case.expected_message_pattern!r}"
                )
            )
            case_results.append(
                RefusalProbeCaseResult(
                    name=case.name,
                    passed=passed,
                    refused=True,
                    error_type=type(exc).__name__,
                    error_message=msg,
                    reason=reason,
                )
            )
        else:
            case_results.append(
                RefusalProbeCaseResult(
                    name=case.name,
                    passed=False,
                    refused=False,
                    returned_value_repr=repr(out),
                    reason=(
                        f"out-of-range case {case.name!r} returned {out!r} instead of failing closed"
                    ),
                )
            )

        if spy_reader is not None:
            fwd_ok, fwd_msg = verify_verbatim_parameter_forwarding(
                harness, case.params, spy_reader=spy_reader, call_mode=call_mode
            )
            if not fwd_ok:
                forwarding_mismatches.append(f"{case.name}: {fwd_msg}")

    clamping_findings: list[ClampingFinding] = []
    for sf in source_files:
        clamping_findings.extend(
            scan_file_for_silent_clamping(
                sf,
                parameter_names=parameter_names,
                entrypoint_names=entrypoint_names,
            )
        )

    cases_ok = all(c.passed for c in case_results)
    all_refused = all(c.refused for c in case_results)
    verbatim_forwarding_ok = (
        not clamping_findings and not baseline_mutated and all_refused and not forwarding_mismatches
    )
    ok = baseline_ok and cases_ok and not clamping_findings and not forwarding_mismatches
    parts: list[str] = []
    if not baseline_ok:
        parts.append(baseline_reason)
    if not cases_ok:
        failed_names = [c.name for c in case_results if not c.passed]
        parts.append(f"refusal probe failed on {failed_names}")
    if clamping_findings:
        parts.append(f"{len(clamping_findings)} silent clamping finding(s)")
    if forwarding_mismatches:
        parts.append(f"forwarding mismatch: {'; '.join(forwarding_mismatches)}")
    summary = "OK: refusal probe passed" if ok else "; ".join(parts)

    return RefusalProbeReport(
        ok=ok,
        cases=tuple(case_results),
        baseline_checked=baseline_checked,
        baseline_ok=baseline_ok,
        clamping_findings=tuple(clamping_findings),
        verbatim_forwarding_ok=verbatim_forwarding_ok,
        summary=summary,
    )


__all__ = [
    "PARITY_SILENT_CLAMPING_CODE",
    "ClampingFinding",
    "RefusalProbeCase",
    "RefusalProbeCaseResult",
    "RefusalProbeReport",
    "check_declaration_parameter_clamping",
    "detect_silent_clamping_in_source",
    "run_out_of_range_refusal_probe",
    "scan_file_for_silent_clamping",
    "verify_verbatim_parameter_forwarding",
]
