"""U1: Declared-field reachability invariant checker plugin."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, is_dataclass, make_dataclass
from pathlib import Path
from typing import Any

import cisternal

from bathos.invariants.admissibility import (
    STATUS_ADMISSIBLE,
    STATUS_INADMISSIBLE,
    InvariantAdmissibilityResult,
)


def _search_symbol_in_source(src: str, field_name: str, filename: str = "<unknown>") -> list[int]:
    try:
        tree = ast.parse(src, filename=filename)
    except SyntaxError as e:
        raise RuntimeError(f"Failed to parse source file {filename}: {e}") from e
    hits: list[int] = []
    for node in ast.walk(tree):
        if (
            (isinstance(node, ast.Attribute) and node.attr == field_name)
            or (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == field_name
            )
            or (isinstance(node, ast.keyword) and node.arg == field_name)
        ):
            hits.append(node.lineno)
    return sorted(set(hits))


@cisternal.tool(registry="bathos.invariants", name="check_reachability")
def check_reachability(config_class: type, consumer_module_paths: Iterable[Path]) -> dict[str, Any]:
    """Run declared-field reachability against ``config_class``."""
    with cisternal.span(
        "bathos.invariants.check_reachability",
        config_class=config_class.__name__
        if hasattr(config_class, "__name__")
        else str(config_class),
    ):
        if not is_dataclass(config_class):
            raise TypeError(f"Target config {config_class} must be a dataclass")

        src_cache: dict[Path, str] = {}
        for p in consumer_module_paths:
            try:
                src_cache[p] = p.read_text(encoding="utf-8")
            except OSError as e:
                raise RuntimeError(f"Failed to read consumer module {p}: {e}") from e

        verdicts: list[dict[str, Any]] = []
        for f in fields(config_class):
            hits: list[dict[str, Any]] = []
            for p, src in src_cache.items():
                for ln in _search_symbol_in_source(src, f.name, filename=str(p)):
                    hits.append({"module_path": str(p), "line": ln})

            v = "REACHABILITY-HYPOTHESIS-PASS" if hits else "REACHABILITY-HYPOTHESIS-FAIL"
            verdicts.append(
                {
                    "field": f.name,
                    "verdict": v,
                    "hit_count": len(hits),
                    "first_5_hits": hits[:5],
                }
            )

        all_passed = (
            all(v["verdict"] == "REACHABILITY-HYPOTHESIS-PASS" for v in verdicts)
            if verdicts
            else False
        )
        res = {
            "verdict": "REACHABILITY-HYPOTHESIS-PASS"
            if all_passed
            else "REACHABILITY-HYPOTHESIS-FAIL",
            "verdicts": verdicts,
        }
        cisternal.emit_event(
            "bathos.invariants.reachability_evaluated",
            verdict=res["verdict"],
            total_fields=len(verdicts),
        )
        return res


@cisternal.tool(registry="bathos.invariants", name="run_reachability_admissibility")
def run_reachability_admissibility(
    target_dataclass: type,
    consumer_paths: Iterable[Path],
    known_positive_field: str,
    injection_field: str = "__bathos_synthetic_kn_field__",
) -> dict[str, Any]:
    """Reachability admissibility harness with dynamic KN subclass synthesis."""
    with cisternal.span(
        "bathos.invariants.reachability_admissibility", target=target_dataclass.__name__
    ):
        paths_list = list(consumer_paths)
        baseline = check_reachability(target_dataclass, paths_list)

        try:
            kp_v = next(v for v in baseline["verdicts"] if v["field"] == known_positive_field)
        except StopIteration as e:
            raise ValueError(
                f"known_positive_field {known_positive_field!r} not on {target_dataclass}"
            ) from e

        kn_class = make_dataclass(
            f"{target_dataclass.__name__}_KN",
            fields=[(injection_field, str | None, field(default=None))],
            bases=(target_dataclass,),
        )

        injected = check_reachability(kn_class, paths_list)
        kn_v = next(
            (v for v in injected["verdicts"] if v["field"] == injection_field),
            {"verdict": "REACHABILITY-HYPOTHESIS-FAIL", "hit_count": 0, "first_5_hits": []},
        )

        kp_ok = kp_v["verdict"] == "REACHABILITY-HYPOTHESIS-PASS"
        kn_flagged = kn_v["verdict"] == "REACHABILITY-HYPOTHESIS-FAIL"
        admitted = kp_ok and kn_flagged

        if not kp_ok:
            reason = "known_positive_failed"
        elif not kn_flagged:
            reason = "known_negative_not_flagged"
        else:
            reason = "ok"

        record = {
            "checker": "Declared-field reachability (U1)",
            "known_positive": {
                "target_field": known_positive_field,
                "actual_verdict": kp_v["verdict"],
                "hit_count": kp_v["hit_count"],
            },
            "known_negative": {
                "target_field": injection_field,
                "actual_verdict": kn_v["verdict"],
                "hit_count": kn_v["hit_count"],
            },
            "admitted": admitted,
            "status": STATUS_ADMISSIBLE if admitted else STATUS_INADMISSIBLE,
            "reason": reason,
            "n_crashed": 0,
        }
        cisternal.emit_event(
            "bathos.invariants.admissibility_completed",
            checker="reachability",
            admitted=admitted,
        )
        return record


@dataclass(frozen=True)
class ReachabilityInvariantPlugin:
    """U1 plugin: declared-field reachability."""

    id: str = "U1"
    name: str = "reachability"
    description: str = "Assert every declared dataclass field has a consumer-side observable."

    def check(self, config_class: type, consumer_module_paths: Iterable[Path]) -> dict[str, Any]:
        """Run U1 reachability check."""
        return check_reachability(config_class, consumer_module_paths)

    def admissibility(
        self,
        target_dataclass: type,
        consumer_paths: Iterable[Path],
        known_positive_field: str,
        injection_field: str = "__bathos_synthetic_kn_field__",
    ) -> InvariantAdmissibilityResult:
        """Run U1 separating-pair admissibility check."""
        rec = run_reachability_admissibility(
            target_dataclass,
            consumer_paths,
            known_positive_field=known_positive_field,
            injection_field=injection_field,
        )
        return InvariantAdmissibilityResult(
            checker=self.name,
            admitted=bool(rec["admitted"]),
            status=str(rec["status"]),
            reason=str(rec["reason"]),
            known_positive=dict(rec["known_positive"]),
            known_negative=dict(rec["known_negative"]),
            n_crashed=int(rec["n_crashed"]),
        )
