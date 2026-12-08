"""WP16 supplementary-check extension contract (Spec 261123 §3.9, §12.2 WP16, G15).

Implements:
- ``[[check]]`` registration and validation (:class:`SupplementaryCheckRegistry`,
  :func:`validate_supplementary_check`, :func:`parse_supplementary_checks`)
- Mechanical admissibility runner (:func:`evaluate_check_admissibility`):
  requires positive control pass, planted defect (negative control) fail, and ``n_crashed == 0``
  (no exception, NaN, Inf, shape mismatch, or crash counted as detection)
- Cell evaluation & G15 no-relax invariant (:func:`apply_supplementary_checks`,
  :func:`assert_no_relax_invariant`): admissible failing checks mark ``pass`` cells
  ``contested`` while never altering ``fail``, ``not_run``, ``inconclusive``, ``waived``,
  ``not_covered``, or ``declared_deviation`` cells, and inadmissible checks never alter any verdict
- Clean grader hook integration (:func:`make_supplementary_context_hook`,
  :func:`install_supplementary_context_hook`) compatible with ``grader.ContextCellHook``
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import inspect
import math
from collections.abc import Callable, Collection, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import numpy as np

from bathos.errors import SupplementaryCheckError, SupplementaryNoRelaxError
from bathos.parity.schema import CHECK_KINDS, CHECK_STATUSES, ValidationIssue, compute_cell_id

if TYPE_CHECKING:
    from bathos.parity.grader import ContextCellHook
    from bathos.parity.grader_core import GradeContext

FLAG_SUPPLEMENTARY_FAILED_PREFIX = "supplementary_failed:"
_NONFINITE_KEYS = ("values", "output", "outputs", "arrays", "metrics", "metric_values")
_EVALUATION_CELL_KINDS = frozenset({"evaluation_cell", "eval_cell"})


@dataclass(frozen=True)
class ControlSpec:
    """Positive or negative control specification inside ``[[check]]``."""

    kind: str
    impl: str
    expect: str | None = None


@dataclass(frozen=True)
class SupplementaryCheckSpec:
    """Validated ``[[check]]`` entry from a parity declaration."""

    id: str
    status: str
    kind: str
    impl: str
    targets: tuple[str, ...]
    positive_control: ControlSpec
    negative_control: ControlSpec
    proposed_by: str | None = None


@dataclass(frozen=True)
class ControlOutcome:
    """Structured outcome from executing a check or control run."""

    passed: bool
    n_crashed: int = 0
    reason: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdmissibilityRecord:
    """Result of the WP16 mechanical admissibility check for one ``[[check]]``."""

    check_id: str
    status: str
    kind: str
    admissible: bool
    reason: str
    positive_control_passed: bool
    negative_control_failed: bool
    n_crashed: int
    positive_n_crashed: int = 0
    negative_n_crashed: int = 0
    proposed_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the ``checks_admissibility[]`` entry shape."""
        return {
            "check_id": self.check_id,
            "status": self.status,
            "kind": self.kind,
            "admissible": self.admissible,
            "reason": self.reason,
            "positive_control_passed": self.positive_control_passed,
            "negative_control_failed": self.negative_control_failed,
            "n_crashed": self.n_crashed,
            "positive_n_crashed": self.positive_n_crashed,
            "negative_n_crashed": self.negative_n_crashed,
            "proposed_by": self.proposed_by,
        }


@dataclass(frozen=True)
class SupplementaryCheckHandlers:
    """Optional programmatic callables or pre-recorded control outcomes for a check."""

    check_fn: Callable[..., Any] | None = None
    positive_control_fn: Callable[..., Any] | None = None
    negative_control_fn: Callable[..., Any] | None = None
    positive_outcome: ControlOutcome | None = None
    negative_outcome: ControlOutcome | None = None


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _extract_cell_id_token(raw: str) -> str:
    s = raw.strip()
    if s.startswith("cell:"):
        return s.split(":", 1)[1].strip()
    return s


def validate_supplementary_check(
    check: Mapping[str, Any],
    *,
    index: int | None = None,
    evaluation_cell_ids: Collection[str] = (),
) -> list[ValidationIssue]:
    """Validate one ``[[check]]`` table against §3.9 and WP16 registration rules."""
    prefix = f"check[{index}]" if index is not None else "check"
    issues: list[ValidationIssue] = []
    if not isinstance(check, Mapping):
        issues.append(ValidationIssue(prefix, "CHECK_TYPE", "check entry must be a table"))
        return issues

    for req in ("id", "status", "kind", "impl", "targets", "positive_control", "negative_control"):
        if req not in check or check[req] is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.{req}", "CHECK_MISSING_FIELD", f"missing required field '{req}'"
                )
            )
    for sfield in ("id", "status", "kind", "impl"):
        val = check.get(sfield)
        if val is not None and not _is_nonempty_str(val):
            issues.append(
                ValidationIssue(
                    f"{prefix}.{sfield}", "CHECK_VALUE", f"{sfield} must be a non-empty string"
                )
            )

    st = check.get("status")
    if st is not None and st not in CHECK_STATUSES:
        issues.append(
            ValidationIssue(f"{prefix}.status", "CHECK_ENUM", f"invalid check status {st!r}")
        )
    kd = check.get("kind")
    if kd is not None and kd not in CHECK_KINDS:
        issues.append(ValidationIssue(f"{prefix}.kind", "CHECK_ENUM", f"invalid check kind {kd!r}"))

    targets = check.get("targets")
    if targets is not None and (
        not isinstance(targets, (list, tuple))
        or not targets
        or any(not _is_nonempty_str(t) for t in targets)
    ):
        issues.append(
            ValidationIssue(
                f"{prefix}.targets", "CHECK_VALUE", "targets must be a non-empty list of strings"
            )
        )

    eval_ids_norm = {str(cid).strip() for cid in evaluation_cell_ids if str(cid).strip()}
    pos = check.get("positive_control")
    if pos is not None:
        if not isinstance(pos, Mapping):
            issues.append(
                ValidationIssue(
                    f"{prefix}.positive_control", "CHECK_TYPE", "positive_control must be a table"
                )
            )
        else:
            for req in ("kind", "impl"):
                if not _is_nonempty_str(pos.get(req)):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.positive_control.{req}",
                            "CHECK_VALUE",
                            f"positive_control.{req} must be a non-empty string",
                        )
                    )
            pos_kind = str(pos.get("kind", "")).strip()
            if pos_kind in _EVALUATION_CELL_KINDS:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.positive_control.kind",
                        "CHECK_POSITIVE_CONTROL",
                        "positive_control may never be an evaluation cell (§3.9)",
                    )
                )
            pos_impl = str(pos.get("impl", "")).strip()
            if eval_ids_norm and _extract_cell_id_token(pos_impl) in eval_ids_norm:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.positive_control.impl",
                        "CHECK_POSITIVE_CONTROL",
                        f"positive_control.impl {pos_impl!r} references an evaluation cell (§3.9)",
                    )
                )

    neg = check.get("negative_control")
    if neg is not None:
        if not isinstance(neg, Mapping):
            issues.append(
                ValidationIssue(
                    f"{prefix}.negative_control", "CHECK_TYPE", "negative_control must be a table"
                )
            )
        else:
            for req in ("kind", "impl", "expect"):
                if not _is_nonempty_str(neg.get(req)):
                    issues.append(
                        ValidationIssue(
                            f"{prefix}.negative_control.{req}",
                            "CHECK_VALUE",
                            f"negative_control.{req} must be a non-empty string",
                        )
                    )
            neg_expect = neg.get("expect")
            if _is_nonempty_str(neg_expect) and str(neg_expect).strip() != "fail":
                issues.append(
                    ValidationIssue(
                        f"{prefix}.negative_control.expect",
                        "CHECK_NEGATIVE_CONTROL",
                        f"negative_control.expect must be 'fail', got {neg_expect!r}",
                    )
                )

    if (
        "proposed_by" in check
        and check["proposed_by"] is not None
        and not _is_nonempty_str(check["proposed_by"])
    ):
        issues.append(
            ValidationIssue(
                f"{prefix}.proposed_by", "CHECK_VALUE", "proposed_by must be a non-empty string"
            )
        )

    return issues


def _coerce_check_spec(
    check: Mapping[str, Any] | SupplementaryCheckSpec,
    *,
    index: int | None = None,
    evaluation_cell_ids: Collection[str] = (),
) -> SupplementaryCheckSpec:
    if isinstance(check, SupplementaryCheckSpec):
        raw: dict[str, Any] = {
            "id": check.id,
            "status": check.status,
            "kind": check.kind,
            "impl": check.impl,
            "targets": list(check.targets),
            "positive_control": {
                "kind": check.positive_control.kind,
                "impl": check.positive_control.impl,
            },
            "negative_control": {
                "kind": check.negative_control.kind,
                "impl": check.negative_control.impl,
                "expect": check.negative_control.expect,
            },
            "proposed_by": check.proposed_by,
        }
    else:
        raw = dict(check)
    issues = validate_supplementary_check(raw, index=index, evaluation_cell_ids=evaluation_cell_ids)
    if issues:
        raise SupplementaryCheckError("; ".join(f"{i.path}: {i.message}" for i in issues))
    pos = raw["positive_control"]
    neg = raw["negative_control"]
    prop = raw.get("proposed_by")
    return SupplementaryCheckSpec(
        id=str(raw["id"]).strip(),
        status=str(raw["status"]).strip(),
        kind=str(raw["kind"]).strip(),
        impl=str(raw["impl"]).strip(),
        targets=tuple(str(t).strip() for t in raw["targets"]),
        positive_control=ControlSpec(kind=str(pos["kind"]).strip(), impl=str(pos["impl"]).strip()),
        negative_control=ControlSpec(
            kind=str(neg["kind"]).strip(),
            impl=str(neg["impl"]).strip(),
            expect=str(neg["expect"]).strip(),
        ),
        proposed_by=str(prop).strip() if isinstance(prop, str) and prop.strip() else None,
    )


def parse_supplementary_checks(
    declaration: Mapping[str, Any],
    *,
    only_supplementary: bool = True,
    evaluation_cell_ids: Collection[str] = (),
) -> list[SupplementaryCheckSpec]:
    """Parse and validate ``[[check]]`` entries from *declaration*."""
    raw_checks = declaration.get("check")
    if raw_checks is None:
        return []
    if not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes)):
        raise SupplementaryCheckError("[[check]] must be an array of tables")
    seen: set[str] = set()
    specs: list[SupplementaryCheckSpec] = []
    for idx, entry in enumerate(raw_checks):
        spec = _coerce_check_spec(entry, index=idx, evaluation_cell_ids=evaluation_cell_ids)
        if spec.id in seen:
            raise SupplementaryCheckError(f"check[{idx}].id: duplicate check id {spec.id!r}")
        seen.add(spec.id)
        if not only_supplementary or spec.status == "supplementary":
            specs.append(spec)
    return specs


class SupplementaryCheckRegistry:
    """In-memory registry for ``[[check]]`` specs and optional local callable handlers."""

    def __init__(self) -> None:
        self._specs: dict[str, SupplementaryCheckSpec] = {}
        self._handlers: dict[str, SupplementaryCheckHandlers] = {}

    def register(
        self,
        check: Mapping[str, Any] | SupplementaryCheckSpec,
        *,
        handlers: SupplementaryCheckHandlers | None = None,
        check_fn: Callable[..., Any] | None = None,
        positive_control_fn: Callable[..., Any] | None = None,
        negative_control_fn: Callable[..., Any] | None = None,
        positive_outcome: ControlOutcome | None = None,
        negative_outcome: ControlOutcome | None = None,
        evaluation_cell_ids: Collection[str] = (),
        replace: bool = False,
    ) -> SupplementaryCheckSpec:
        """Validate and register a ``[[check]]`` specification and optional handlers."""
        spec = _coerce_check_spec(check, evaluation_cell_ids=evaluation_cell_ids)
        if spec.id in self._specs and not replace:
            raise SupplementaryCheckError(f"Check {spec.id!r} is already registered")
        eff_handlers = handlers or SupplementaryCheckHandlers(
            check_fn=check_fn,
            positive_control_fn=positive_control_fn,
            negative_control_fn=negative_control_fn,
            positive_outcome=positive_outcome,
            negative_outcome=negative_outcome,
        )
        self._specs[spec.id] = spec
        self._handlers[spec.id] = eff_handlers
        return spec

    def get(self, check_id: str) -> SupplementaryCheckSpec | None:
        """Return registered check spec for *check_id*, if any."""
        return self._specs.get(check_id)

    def get_handlers(self, check_id: str) -> SupplementaryCheckHandlers | None:
        """Return registered handlers for *check_id*, if any."""
        return self._handlers.get(check_id)

    def list_checks(self) -> list[SupplementaryCheckSpec]:
        """Return all registered check specs in insertion order."""
        return list(self._specs.values())

    def unregister(self, check_id: str) -> bool:
        """Remove *check_id* from the registry if present."""
        existed = check_id in self._specs
        self._specs.pop(check_id, None)
        self._handlers.pop(check_id, None)
        return existed

    def clear(self) -> None:
        """Remove all registered checks."""
        self._specs.clear()
        self._handlers.clear()


_DEFAULT_REGISTRY = SupplementaryCheckRegistry()


def register_supplementary_check(
    check: Mapping[str, Any] | SupplementaryCheckSpec,
    **kwargs: Any,
) -> SupplementaryCheckSpec:
    """Register a supplementary check in the default module-level registry."""
    return _DEFAULT_REGISTRY.register(check, **kwargs)


def get_supplementary_check(check_id: str) -> SupplementaryCheckSpec | None:
    """Look up a check in the default module-level registry."""
    return _DEFAULT_REGISTRY.get(check_id)


def unregister_supplementary_check(check_id: str) -> bool:
    """Unregister a check from the default module-level registry."""
    return _DEFAULT_REGISTRY.unregister(check_id)


def clear_supplementary_checks() -> None:
    """Clear the default module-level supplementary check registry."""
    _DEFAULT_REGISTRY.clear()


def _split_impl_spec(impl_spec: str) -> tuple[str, str, str | None]:
    raw = impl_spec.strip()
    if not raw:
        raise SupplementaryCheckError("Empty impl specification")
    if "::" in raw:
        mod_or_path, _, attr_and_pin = raw.partition("::")
    elif ":" in raw:
        mod_or_path, _, attr_and_pin = raw.rpartition(":")
    else:
        raise SupplementaryCheckError(
            f"impl specification {impl_spec!r} must use '<module_or_path>::<attr>' or '<module>:<attr>'"
        )
    sha_pin: str | None = None
    attr = attr_and_pin.strip()
    if "@" in attr:
        attr_part, _, tag = attr.partition("@")
        attr = attr_part.strip()
        sha_pin = tag.strip()
        if not sha_pin:
            raise SupplementaryCheckError(
                f"Malformed empty @sha pin in impl specification {impl_spec!r}"
            )
    if not mod_or_path.strip() or not attr:
        raise SupplementaryCheckError(f"Malformed impl specification {impl_spec!r}")
    return mod_or_path.strip(), attr, sha_pin


def _validate_sha_pin(sha_pin: str, impl_spec: str) -> str:
    norm_pin = sha_pin.strip().lower()
    if (
        len(norm_pin) < 6
        or len(norm_pin) > 64
        or not all(c in "0123456789abcdef" for c in norm_pin)
    ):
        raise SupplementaryCheckError(
            f"Malformed @sha pin {sha_pin!r} in impl specification {impl_spec!r}: "
            "must be 6..64 hexadecimal characters"
        )
    return norm_pin


def _verify_file_sha_pin(target_path: Path, norm_pin: str, label: str) -> None:
    actual_sha = hashlib.sha256(target_path.read_bytes()).hexdigest()
    if not actual_sha.startswith(norm_pin):
        raise SupplementaryCheckError(
            f"Check impl sha pin mismatch for {label}: expected prefix {norm_pin}, got {actual_sha[:12]}"
        )


def resolve_impl_callable(
    impl_spec: str,
    *,
    base_dir: Path | None = None,
    verify_sha_pin: bool = True,
) -> Callable[..., Any]:
    """Resolve a ``file.py::attr[@sha]`` or ``pkg.mod:attr[@sha]`` callable."""
    mod_or_path, attr_path, sha_pin = _split_impl_spec(impl_spec)
    norm_pin = _validate_sha_pin(sha_pin, impl_spec) if sha_pin is not None else None

    if mod_or_path.endswith(".py") or "/" in mod_or_path or "\\" in mod_or_path:
        p = Path(mod_or_path)
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        p = p.resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Check impl file not found: {p}")
        if verify_sha_pin and norm_pin is not None:
            _verify_file_sha_pin(p, norm_pin, str(p))
        mod_name = f"_bathos_supp_{hashlib.sha256(str(p).encode('utf-8')).hexdigest()[:16]}"
        spec = importlib.util.spec_from_file_location(mod_name, p)
        if spec is None or spec.loader is None:
            raise SupplementaryCheckError(f"Failed to load module spec from {p}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(mod_or_path)
        if verify_sha_pin and norm_pin is not None:
            src_file = inspect.getsourcefile(module) or getattr(module, "__file__", None)
            if not src_file or not Path(src_file).is_file():
                raise SupplementaryCheckError(
                    f"Cannot verify @sha pin for module {mod_or_path!r}: source file not resolvable"
                )
            _verify_file_sha_pin(Path(src_file).resolve(), norm_pin, f"{mod_or_path} ({src_file})")

    target: Any = module
    for part in attr_path.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise SupplementaryCheckError(f"Resolved target {impl_spec!r} is not callable")
    return target


def _contains_nonfinite(value: Any) -> bool:
    if isinstance(value, (bool, str, bytes)) or value is None:
        return False
    if isinstance(value, (int, float)):
        return not math.isfinite(float(value))
    if isinstance(value, np.ndarray):
        if value.dtype.kind in ("f", "c"):
            return not bool(np.all(np.isfinite(value)))
        return False
    if isinstance(value, np.floating):
        return not math.isfinite(float(value))
    if isinstance(value, Mapping):
        return any(_contains_nonfinite(v) for v in value.values())
    if isinstance(value, Sequence):
        return any(_contains_nonfinite(v) for v in value)
    return False


def _outcome_from_raw(raw: Any) -> ControlOutcome:
    if isinstance(raw, ControlOutcome):
        crashed = int(raw.n_crashed)
        reason = raw.reason
        if _contains_nonfinite(raw.details):
            crashed = max(crashed, 1)
            reason = reason or "nonfinite_value"
        return ControlOutcome(
            passed=bool(raw.passed) and crashed == 0,
            n_crashed=crashed,
            reason=reason,
            details=dict(raw.details),
        )
    if isinstance(raw, bool):
        return ControlOutcome(passed=raw, n_crashed=0)
    if isinstance(raw, np.bool_):
        return ControlOutcome(passed=bool(raw), n_crashed=0)
    if isinstance(raw, Mapping):
        crashed = int(raw.get("n_crashed", 0) or 0)
        if raw.get("crashed") is True and crashed == 0:
            crashed = 1
        status = str(raw.get("status", "")).strip().lower()
        if status in ("crash", "crashed", "error"):
            crashed = max(crashed, 1)
        for err_key in ("exception", "shape_mismatch", "crash_reason"):
            if raw.get(err_key):
                crashed = max(crashed, 1)
        for nf_key in _NONFINITE_KEYS:
            if nf_key in raw and _contains_nonfinite(raw[nf_key]):
                crashed = max(crashed, 1)
        reason = str(raw.get("reason", "") or raw.get("message", "") or "")
        if "passed" in raw and isinstance(raw["passed"], (bool, np.bool_)):
            passed = bool(raw["passed"])
        elif "verdict" in raw:
            v = str(raw["verdict"]).strip().lower()
            if v == "pass":
                passed = True
            elif v == "fail":
                passed = False
            else:
                crashed = max(crashed, 1)
                passed = False
                reason = reason or f"unexpected_verdict:{v}"
        else:
            crashed = max(crashed, 1)
            passed = False
            reason = reason or "missing_passed_or_verdict"
        if crashed > 0:
            passed = False
            if not reason:
                reason = "crashed"
        return ControlOutcome(passed=passed, n_crashed=crashed, reason=reason, details=dict(raw))
    if _contains_nonfinite(raw):
        return ControlOutcome(passed=False, n_crashed=1, reason="nonfinite_value")
    return ControlOutcome(
        passed=False, n_crashed=1, reason=f"invalid_return_type:{type(raw).__name__}"
    )


def _invoke_check_on_target(
    check_fn: Callable[..., Any],
    target_payload: Any,
    *,
    declaration: Mapping[str, Any] | None = None,
    context: GradeContext | None = None,
) -> ControlOutcome:
    try:
        sig = inspect.signature(check_fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        if has_varargs or len(params) >= 3:
            raw = check_fn(target_payload, declaration, context)
        elif len(params) == 2:
            raw = check_fn(target_payload, declaration)
        elif len(params) == 1:
            raw = check_fn(target_payload)
        else:
            raw = check_fn()
    except Exception as exc:  # noqa: BLE001 -- WP16: exceptions in check/control runs count as crashes
        return ControlOutcome(
            passed=False, n_crashed=1, reason=f"exception:{type(exc).__name__}:{exc}"
        )
    return _outcome_from_raw(raw)


def _run_control(
    control_fn: Callable[..., Any],
    check_fn: Callable[..., Any],
) -> ControlOutcome:
    try:
        sig = inspect.signature(control_fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        required_pos = [p for p in params if p.default is inspect.Parameter.empty]
        if len(params) == 1 and params[0].name in ("check", "check_fn"):
            raw = control_fn(check_fn)
            return _outcome_from_raw(raw)
        if not required_pos:
            fixture = control_fn()
            if isinstance(fixture, ControlOutcome):
                return _outcome_from_raw(fixture)
            if _contains_nonfinite(fixture):
                return ControlOutcome(passed=False, n_crashed=1, reason="nonfinite_control_output")
            return _invoke_check_on_target(check_fn, fixture)
        # Control callable is a mutant/implementation taking arguments; hand it to check_fn.
        return _invoke_check_on_target(check_fn, control_fn)
    except Exception as exc:  # noqa: BLE001 -- WP16: any control crash counts toward n_crashed
        return ControlOutcome(
            passed=False, n_crashed=1, reason=f"exception:{type(exc).__name__}:{exc}"
        )


def _resolve_handlers_for_check(
    spec: SupplementaryCheckSpec,
    *,
    registry: SupplementaryCheckRegistry | None,
    handlers: SupplementaryCheckHandlers | None,
    base_dir: Path | None,
) -> tuple[
    Callable[..., Any] | None,
    Callable[..., Any] | None,
    Callable[..., Any] | None,
    ControlOutcome | None,
    ControlOutcome | None,
    str | None,
]:
    reg_h = (
        registry.get_handlers(spec.id)
        if registry is not None
        else _DEFAULT_REGISTRY.get_handlers(spec.id)
    )
    eff = handlers or reg_h
    check_fn = eff.check_fn if eff is not None else None
    pos_fn = eff.positive_control_fn if eff is not None else None
    neg_fn = eff.negative_control_fn if eff is not None else None
    pos_out = eff.positive_outcome if eff is not None else None
    neg_out = eff.negative_outcome if eff is not None else None

    try:
        if check_fn is None:
            check_fn = resolve_impl_callable(spec.impl, base_dir=base_dir)
        if pos_out is None and pos_fn is None:
            pos_fn = resolve_impl_callable(spec.positive_control.impl, base_dir=base_dir)
        if neg_out is None and neg_fn is None:
            neg_fn = resolve_impl_callable(spec.negative_control.impl, base_dir=base_dir)
    except Exception as exc:  # noqa: BLE001 -- unresolvable impl marks check inadmissible without crashing grade
        return (
            check_fn,
            pos_fn,
            neg_fn,
            pos_out,
            neg_out,
            f"impl_resolution_failed:{type(exc).__name__}:{exc}",
        )
    return check_fn, pos_fn, neg_fn, pos_out, neg_out, None


def evaluate_check_admissibility(
    check: SupplementaryCheckSpec | Mapping[str, Any],
    *,
    registry: SupplementaryCheckRegistry | None = None,
    handlers: SupplementaryCheckHandlers | None = None,
    base_dir: Path | None = None,
    positive_outcome: ControlOutcome | None = None,
    negative_outcome: ControlOutcome | None = None,
) -> AdmissibilityRecord:
    """Evaluate WP16 admissibility for one ``[[check]]``.

    Admitted iff:
    1. positive control passes with ``n_crashed == 0``;
    2. negative control (planted defect) fails cleanly with ``n_crashed == 0``.
    """
    try:
        spec = _coerce_check_spec(check)
    except SupplementaryCheckError as exc:
        cid = str(check.get("id", "")) if isinstance(check, Mapping) else getattr(check, "id", "")
        return AdmissibilityRecord(
            check_id=cid,
            status=str(check.get("status", "supplementary"))
            if isinstance(check, Mapping)
            else getattr(check, "status", "supplementary"),
            kind=str(check.get("kind", ""))
            if isinstance(check, Mapping)
            else getattr(check, "kind", ""),
            admissible=False,
            reason=f"invalid_check_spec:{exc}",
            positive_control_passed=False,
            negative_control_failed=False,
            n_crashed=0,
        )

    check_fn, pos_fn, neg_fn, h_pos_out, h_neg_out, resolve_err = _resolve_handlers_for_check(
        spec,
        registry=registry,
        handlers=handlers,
        base_dir=base_dir,
    )
    eff_pos_out = positive_outcome if positive_outcome is not None else h_pos_out
    eff_neg_out = negative_outcome if negative_outcome is not None else h_neg_out

    if resolve_err is not None or check_fn is None:
        return AdmissibilityRecord(
            check_id=spec.id,
            status=spec.status,
            kind=spec.kind,
            admissible=False,
            reason=resolve_err or "check_impl_missing",
            positive_control_passed=False,
            negative_control_failed=False,
            n_crashed=1,
            positive_n_crashed=1 if eff_pos_out is None else eff_pos_out.n_crashed,
            negative_n_crashed=0 if eff_neg_out is None else eff_neg_out.n_crashed,
            proposed_by=spec.proposed_by,
        )

    if eff_pos_out is not None:
        pos_res = _outcome_from_raw(eff_pos_out)
    elif pos_fn is not None:
        pos_res = _run_control(pos_fn, check_fn)
    else:
        pos_res = ControlOutcome(passed=False, n_crashed=1, reason="positive_control_impl_missing")

    if eff_neg_out is not None:
        neg_res = _outcome_from_raw(eff_neg_out)
    elif neg_fn is not None:
        neg_res = _run_control(neg_fn, check_fn)
    else:
        neg_res = ControlOutcome(passed=False, n_crashed=1, reason="negative_control_impl_missing")

    pos_passed = pos_res.passed and pos_res.n_crashed == 0
    neg_failed = (not neg_res.passed) and neg_res.n_crashed == 0
    total_crashed = pos_res.n_crashed + neg_res.n_crashed

    if pos_res.n_crashed > 0:
        admissible = False
        reason = f"positive_control_crashed:{pos_res.reason or 'crash'}"
    elif not pos_passed:
        admissible = False
        reason = (
            f"positive_control_failed:{pos_res.reason}"
            if pos_res.reason
            else "positive_control_failed"
        )
    elif neg_res.n_crashed > 0:
        admissible = False
        reason = f"negative_control_crashed:{neg_res.reason or 'crash'}"
    elif not neg_failed:
        admissible = False
        reason = "negative_control_did_not_fail"
    else:
        admissible = True
        reason = "admitted"

    return AdmissibilityRecord(
        check_id=spec.id,
        status=spec.status,
        kind=spec.kind,
        admissible=admissible,
        reason=reason,
        positive_control_passed=pos_passed,
        negative_control_failed=neg_failed,
        n_crashed=total_crashed,
        positive_n_crashed=pos_res.n_crashed,
        negative_n_crashed=neg_res.n_crashed,
        proposed_by=spec.proposed_by,
    )


def cell_matches_target(cell: Mapping[str, Any], target: str) -> bool:
    """Return True if *cell* matches one ``[[check]].targets`` selector."""
    sel = target.strip()
    if sel == "cell:*":
        return True
    if sel.startswith("cell:"):
        return str(cell.get("cell_id", "")) == sel.split(":", 1)[1].strip()
    if sel.startswith("component:"):
        return str(cell.get("component_id", "")) == sel.split(":", 1)[1].strip()
    if sel.startswith("use:"):
        return str(cell.get("use_id", "")) == sel.split(":", 1)[1].strip()
    return str(cell.get("cell_id", "")) == sel


def cell_matches_any_target(cell: Mapping[str, Any], targets: Sequence[str]) -> bool:
    """Return True if *cell* matches any selector in *targets*."""
    return any(cell_matches_target(cell, t) for t in targets)


def assert_no_relax_invariant(
    before_cells: Sequence[Mapping[str, Any]],
    after_cells: Sequence[Mapping[str, Any]],
) -> None:
    """Enforce G15: supplementary evaluation must never relax required verdicts or metrics."""
    if len(before_cells) != len(after_cells):
        raise SupplementaryNoRelaxError(
            f"Supplementary evaluation changed cell count ({len(before_cells)} -> {len(after_cells)})"
        )
    for before, after in zip(before_cells, after_cells, strict=True):
        cid = str(before.get("cell_id", ""))
        if str(after.get("cell_id", "")) != cid:
            raise SupplementaryNoRelaxError("Supplementary evaluation reordered or replaced cells")
        b_verdict = str(before.get("verdict", ""))
        a_verdict = str(after.get("verdict", ""))
        if b_verdict == "pass":
            if a_verdict not in ("pass", "contested"):
                raise SupplementaryNoRelaxError(
                    f"Cell {cid}: supplementary check may only transition 'pass' to 'contested', got {a_verdict!r}"
                )
        elif a_verdict != b_verdict:
            raise SupplementaryNoRelaxError(
                f"Cell {cid}: supplementary check violated no-relax invariant ({b_verdict!r} -> {a_verdict!r})"
            )
        for frozen_key in (
            "metric_values",
            "tolerance_ref",
            "achieved_kinds",
            "declared_kind",
            "n",
            "nondegeneracy",
            "run_verdicts",
            "input_counts",
        ):
            if before.get(frozen_key) != after.get(frozen_key):
                raise SupplementaryNoRelaxError(
                    f"Cell {cid}: supplementary check modified immutable field {frozen_key!r}"
                )
        before_flags = set(before.get("flags") or ())
        after_flags = set(after.get("flags") or ())
        if not before_flags.issubset(after_flags):
            dropped = sorted(before_flags - after_flags)
            raise SupplementaryNoRelaxError(
                f"Cell {cid}: supplementary check dropped pre-existing flags {dropped}"
            )


def _freeze_readonly(value: Any) -> Any:
    """Recursively wrap mappings/sequences/sets into read-only views for untrusted checks."""
    if isinstance(value, MappingProxyType):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_readonly(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_readonly(v) for v in value)
    if isinstance(value, tuple):
        return tuple(_freeze_readonly(v) for v in value)
    if isinstance(value, set):
        return frozenset(_freeze_readonly(v) for v in value)
    return value


class _ReadOnlyContextView:
    """Read-only proxy around ``GradeContext`` passed to untrusted supplementary checks."""

    __slots__ = ("_inner",)

    def __init__(self, inner: Any) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name: str) -> Any:
        return _freeze_readonly(getattr(self._inner, name))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"Read-only context attribute {name!r} cannot be mutated")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Read-only context attribute {name!r} cannot be deleted")

    def __repr__(self) -> str:
        return f"_ReadOnlyContextView({self._inner!r})"


def _readonly_context_view(context: GradeContext | None) -> Any:
    if context is None:
        return None
    if isinstance(context, Mapping):
        return _freeze_readonly(context)
    return _ReadOnlyContextView(context)


def _apply_check_to_cell(
    *,
    spec: SupplementaryCheckSpec,
    adm: AdmissibilityRecord,
    cell: dict[str, Any],
    declaration: Mapping[str, Any],
    check_fn: Callable[..., Any] | None,
    context: GradeContext | None,
) -> tuple[str, dict[str, Any]]:
    """Run one admitted supplementary check on *cell*. Returns ``(status, detail)``."""
    if not adm.admissible or check_fn is None:
        return "not_applied", {"reason": adm.reason}
    verdict = str(cell.get("verdict", ""))
    if verdict in ("not_run", "waived", "not_covered"):
        return "skipped", {"reason": f"verdict_{verdict}"}

    # Pass a deep copy of cell and read-only views of declaration/context so checks cannot mutate state.
    cell_snapshot = copy.deepcopy(cell)
    ro_declaration = _freeze_readonly(declaration)
    ro_context = _readonly_context_view(context)
    outcome = _invoke_check_on_target(
        check_fn, cell_snapshot, declaration=ro_declaration, context=ro_context
    )
    if outcome.n_crashed > 0:
        return "error", {"n_crashed": outcome.n_crashed, "reason": outcome.reason}
    if not outcome.passed:
        if verdict == "pass":
            cell["verdict"] = "contested"
        flags = cell.setdefault("flags", [])
        flag_name = f"{FLAG_SUPPLEMENTARY_FAILED_PREFIX}{spec.id}"
        if isinstance(flags, list) and flag_name not in flags:
            flags.append(flag_name)
        return "fail", {"n_crashed": 0, "reason": outcome.reason or "supplementary_check_failed"}
    return "pass", {"n_crashed": 0, "reason": outcome.reason or "passed"}


def _extract_evaluation_cell_ids(
    declaration: Mapping[str, Any],
    *,
    cells: Sequence[Mapping[str, Any]] = (),
    context: GradeContext | None = None,
) -> list[str]:
    """Collect evaluation cell IDs from *declaration* ``cell_plan``, *cells*, and *context*."""
    ids: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            cid = raw.strip()
            if cid and cid not in seen:
                seen.add(cid)
                ids.append(cid)

    for pc in declaration.get("cell_plan", ()) or ():
        if not isinstance(pc, Mapping):
            continue
        _add(pc.get("cell_id"))
        if all(
            k in pc
            for k in (
                "component_id",
                "use_id",
                "knob_setting",
                "axis_value",
                "data_tier",
                "pairing",
            )
        ):
            _add(
                compute_cell_id(
                    str(pc["component_id"]),
                    str(pc["use_id"]),
                    pc["knob_setting"],
                    pc["axis_value"],
                    str(pc["data_tier"]),
                    str(pc["pairing"]),
                )
            )
    for c in cells:
        if isinstance(c, Mapping):
            _add(c.get("cell_id"))
    if context is not None:
        ctx_ids = getattr(context, "evaluation_cell_ids", None)
        if isinstance(ctx_ids, Sequence) and not isinstance(ctx_ids, (str, bytes)):
            for cid in ctx_ids:
                _add(cid)
    return ids


def record_supplementary_results(
    context: GradeContext | Any | None,
    *,
    checks_admissibility: Sequence[Mapping[str, Any]],
    supplementary: Sequence[Mapping[str, Any]],
    results_out: MutableMapping[str, Any] | None = None,
) -> None:
    """Store structured WP16 ``checks_admissibility`` and ``supplementary`` records on *context* / *results_out*."""
    adm_copy = [dict(entry) for entry in checks_admissibility]
    supp_copy = [copy.deepcopy(dict(entry)) for entry in supplementary]
    if results_out is not None:
        results_out["checks_admissibility"] = copy.deepcopy(adm_copy)
        results_out["supplementary"] = copy.deepcopy(supp_copy)
    if context is None:
        return
    for attr in ("supplementary_results", "results_out"):
        acc = getattr(context, attr, None)
        if isinstance(acc, MutableMapping):
            acc["checks_admissibility"] = copy.deepcopy(adm_copy)
            acc["supplementary"] = copy.deepcopy(supp_copy)
    ctx_adm = getattr(context, "checks_admissibility", None)
    if isinstance(ctx_adm, list):
        ctx_adm[:] = copy.deepcopy(adm_copy)
    ctx_supp = getattr(context, "supplementary", None)
    if isinstance(ctx_supp, list):
        ctx_supp[:] = copy.deepcopy(supp_copy)


def apply_supplementary_checks(
    cells: Sequence[dict[str, Any]],
    declaration: Mapping[str, Any],
    *,
    registry: SupplementaryCheckRegistry | None = None,
    handlers_by_id: Mapping[str, SupplementaryCheckHandlers] | None = None,
    base_dir: Path | None = None,
    context: GradeContext | None = None,
) -> dict[str, Any]:
    """Evaluate all supplementary ``[[check]]`` entries over *cells* with G15 enforcement."""
    before_cells = copy.deepcopy(list(cells))
    specs = parse_supplementary_checks(
        declaration,
        only_supplementary=True,
        evaluation_cell_ids=_extract_evaluation_cell_ids(declaration, cells=cells, context=context),
    )
    admissibility_entries: list[dict[str, Any]] = []
    supplementary_entries: list[dict[str, Any]] = []

    for spec in specs:
        explicit_h = handlers_by_id.get(spec.id) if handlers_by_id is not None else None
        adm = evaluate_check_admissibility(
            spec,
            registry=registry,
            handlers=explicit_h,
            base_dir=base_dir,
        )
        admissibility_entries.append(adm.to_dict())

        check_fn, _, _, _, _, _ = _resolve_handlers_for_check(
            spec,
            registry=registry,
            handlers=explicit_h,
            base_dir=base_dir,
        )
        target_ids: list[str] = []
        failing_ids: list[str] = []
        passing_ids: list[str] = []
        error_ids: list[str] = []
        details_by_cell: dict[str, dict[str, Any]] = {}
        total_crashed = 0

        for cell in cells:
            if not cell_matches_any_target(cell, spec.targets):
                continue
            cid = str(cell.get("cell_id", ""))
            target_ids.append(cid)
            if not adm.admissible:
                continue
            status, detail = _apply_check_to_cell(
                spec=spec,
                adm=adm,
                cell=cell,
                declaration=declaration,
                check_fn=check_fn,
                context=context,
            )
            details_by_cell[cid] = {"status": status, **detail}
            if status == "fail":
                failing_ids.append(cid)
            elif status == "pass":
                passing_ids.append(cid)
            elif status == "error":
                error_ids.append(cid)
                total_crashed += int(detail.get("n_crashed", 1))

        if not adm.admissible:
            agg_verdict = "not_applied"
        elif error_ids:
            agg_verdict = "error"
        elif failing_ids:
            agg_verdict = "fail"
        elif passing_ids:
            agg_verdict = "pass"
        else:
            agg_verdict = "not_applied"

        supplementary_entries.append(
            {
                "check_id": spec.id,
                "kind": spec.kind,
                "status": spec.status,
                "impl": spec.impl,
                "targets": list(spec.targets),
                "admissible": adm.admissible,
                "admissibility_reason": adm.reason,
                "evaluated": bool(adm.admissible and (failing_ids or passing_ids or error_ids)),
                "verdict": agg_verdict,
                "target_cell_ids": target_ids,
                "failing_cell_ids": failing_ids,
                "passing_cell_ids": passing_ids,
                "error_cell_ids": error_ids,
                "n_crashed": total_crashed,
                "details": details_by_cell,
            }
        )

    assert_no_relax_invariant(before_cells, cells)
    return {
        "checks_admissibility": admissibility_entries,
        "supplementary": supplementary_entries,
        "cells": list(cells),
    }


@dataclass
class _HookGradeCache:
    context: GradeContext
    specs: list[SupplementaryCheckSpec]
    adm_by_id: dict[str, AdmissibilityRecord]
    fn_by_id: dict[str, Callable[..., Any] | None]
    supp_by_id: dict[str, dict[str, Any]]
    eval_cell_ids: set[str]


def make_supplementary_context_hook(
    *,
    registry: SupplementaryCheckRegistry | None = None,
    handlers_by_id: Mapping[str, SupplementaryCheckHandlers] | None = None,
    base_dir: Path | None = None,
    results_out: dict[str, Any] | None = None,
) -> ContextCellHook:
    """Create a ``grader.ContextCellHook`` that runs WP16 admissibility and cell checks."""
    # Cache per GradeContext object identity (never across distinct grade runs) so
    # admissibility controls run once per check per grade while keeping --verify pure.
    state_by_context_id: dict[int, _HookGradeCache] = {}

    def supplementary_context_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
        context: GradeContext,
    ) -> list[str]:
        ctx_key = id(context)
        cached = state_by_context_id.get(ctx_key)
        if cached is None or cached.context is not context:
            eval_ids = _extract_evaluation_cell_ids(declaration, cells=(cell,), context=context)
            specs = parse_supplementary_checks(
                declaration,
                only_supplementary=True,
                evaluation_cell_ids=eval_ids,
            )
            adm_by_id: dict[str, AdmissibilityRecord] = {}
            fn_by_id: dict[str, Callable[..., Any] | None] = {}
            supp_by_id: dict[str, dict[str, Any]] = {}
            for spec in specs:
                explicit_h = handlers_by_id.get(spec.id) if handlers_by_id is not None else None
                adm = evaluate_check_admissibility(
                    spec,
                    registry=registry,
                    handlers=explicit_h,
                    base_dir=base_dir,
                )
                adm_by_id[spec.id] = adm
                check_fn, _, _, _, _, _ = _resolve_handlers_for_check(
                    spec,
                    registry=registry,
                    handlers=explicit_h,
                    base_dir=base_dir,
                )
                fn_by_id[spec.id] = check_fn
                supp_by_id[spec.id] = {
                    "check_id": spec.id,
                    "kind": spec.kind,
                    "status": spec.status,
                    "impl": spec.impl,
                    "targets": list(spec.targets),
                    "admissible": adm.admissible,
                    "admissibility_reason": adm.reason,
                    "evaluated": False,
                    "verdict": "not_applied",
                    "target_cell_ids": [],
                    "failing_cell_ids": [],
                    "passing_cell_ids": [],
                    "error_cell_ids": [],
                    "n_crashed": 0,
                    "details": {},
                }
            cached = _HookGradeCache(
                context=context,
                specs=specs,
                adm_by_id=adm_by_id,
                fn_by_id=fn_by_id,
                supp_by_id=supp_by_id,
                eval_cell_ids=set(eval_ids),
            )
            state_by_context_id.clear()
            state_by_context_id[ctx_key] = cached

        cid = str(cell.get("cell_id", "")).strip()
        if cid and cid not in cached.eval_cell_ids:
            cached.eval_cell_ids.add(cid)
            for spec in cached.specs:
                if _extract_cell_id_token(spec.positive_control.impl) == cid:
                    raise SupplementaryCheckError(
                        f"positive_control.impl {spec.positive_control.impl!r} references an evaluation cell (§3.9)"
                    )

        before_snapshot = copy.deepcopy(cell)
        for spec in cached.specs:
            if not cell_matches_any_target(cell, spec.targets):
                continue
            supp = cached.supp_by_id[spec.id]
            if cid not in supp["target_cell_ids"]:
                supp["target_cell_ids"].append(cid)
            adm = cached.adm_by_id[spec.id]
            if not adm.admissible:
                continue
            status, detail = _apply_check_to_cell(
                spec=spec,
                adm=adm,
                cell=cell,
                declaration=declaration,
                check_fn=cached.fn_by_id[spec.id],
                context=context,
            )
            supp["details"][cid] = {"status": status, **detail}
            if status in ("fail", "pass", "error"):
                supp["evaluated"] = True
            if status == "fail" and cid not in supp["failing_cell_ids"]:
                supp["failing_cell_ids"].append(cid)
            elif status == "pass" and cid not in supp["passing_cell_ids"]:
                supp["passing_cell_ids"].append(cid)
            elif status == "error":
                if cid not in supp["error_cell_ids"]:
                    supp["error_cell_ids"].append(cid)
                supp["n_crashed"] += int(detail.get("n_crashed", 1))
            if supp["error_cell_ids"]:
                supp["verdict"] = "error"
            elif supp["failing_cell_ids"]:
                supp["verdict"] = "fail"
            elif supp["passing_cell_ids"]:
                supp["verdict"] = "pass"

        assert_no_relax_invariant([before_snapshot], [cell])
        record_supplementary_results(
            context,
            checks_admissibility=[cached.adm_by_id[s.id].to_dict() for s in cached.specs],
            supplementary=[cached.supp_by_id[s.id] for s in cached.specs],
            results_out=results_out,
        )
        return []

    return supplementary_context_hook


def install_supplementary_context_hook(
    *,
    registry: SupplementaryCheckRegistry | None = None,
    handlers_by_id: Mapping[str, SupplementaryCheckHandlers] | None = None,
    base_dir: Path | None = None,
    results_out: dict[str, Any] | None = None,
) -> ContextCellHook:
    """Create and register the WP16 supplementary context hook with ``grader.register_context_hook``."""
    from bathos.parity.grader import register_context_hook

    hook = make_supplementary_context_hook(
        registry=registry,
        handlers_by_id=handlers_by_id,
        base_dir=base_dir,
        results_out=results_out,
    )
    register_context_hook(hook)
    return hook


def uninstall_supplementary_context_hook(hook: ContextCellHook) -> bool:
    """Remove *hook* from ``grader._REGISTERED_CONTEXT_HOOKS`` if present."""
    import bathos.parity.grader as grader_mod

    if hook in grader_mod._REGISTERED_CONTEXT_HOOKS:
        grader_mod._REGISTERED_CONTEXT_HOOKS.remove(hook)
        return True
    return False
