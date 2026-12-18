"""U2: Constant provenance invariant checker plugin."""

from __future__ import annotations

import ast
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cisternal

from bathos.invariants.admissibility import (
    InvariantAdmissibilityResult,
    evaluate_invariant_admissibility,
)

DEFAULT_PROVENANCE_TOKENS = (
    "provenance",
    "measured",
    "measurement",
    "ref:",
    "reference:",
    "cited",
    "issue #",
    "PR #",
    "https://",
    "http://",
    "decision:",
    "decisions/",
    "verified",
    "calibrated",
    "empirical",
    "benchmark",
)


def _has_provenance(
    src_lines: list[str], line_idx: int, tokens: Iterable[str], window: int = 6
) -> tuple[bool, str]:
    lowered_tokens = [t.lower() for t in tokens]
    current_line = src_lines[line_idx].lower()
    for tok in lowered_tokens:
        if tok in current_line:
            return True, src_lines[line_idx].rstrip()

    start = max(0, line_idx - window)
    for idx in range(line_idx - 1, start - 1, -1):
        line = src_lines[idx].strip()
        if not line:
            continue
        if (
            line.startswith("#")
            or line.startswith('"""')
            or line.startswith("'''")
            or line.endswith('"""')
            or line.endswith("'''")
        ):
            lower_line = line.lower()
            for tok in lowered_tokens:
                if tok in lower_line:
                    return True, src_lines[idx].rstrip()
        else:
            break

    return False, ""


def _module_constant_names(node: ast.AST) -> list[str]:
    """Return module-level assignment target names for ``Assign`` and valued ``AnnAssign``."""
    names: list[str] = []
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                names.append(target.id)
    elif (
        isinstance(node, ast.AnnAssign)
        and node.value is not None
        and isinstance(node.target, ast.Name)
    ):
        names.append(node.target.id)
    return names


@cisternal.tool(registry="bathos.invariants", name="check_provenance")
def check_provenance(
    module_paths: Iterable[Path],
    provenance_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Assert module-level uppercase constants carry nearby provenance citations."""
    with cisternal.span("bathos.invariants.check_provenance"):
        tokens = (
            list(DEFAULT_PROVENANCE_TOKENS)
            if provenance_tokens is None
            else list(provenance_tokens)
        )
        unprovenanced: list[dict[str, Any]] = []
        total_constants = 0

        for path in module_paths:
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as e:
                raise RuntimeError(f"Failed to read module {path}: {e}") from e

            try:
                tree = ast.parse(text, filename=str(path))
            except SyntaxError as e:
                raise RuntimeError(f"Failed to parse module {path}: {e}") from e

            src_lines = text.splitlines()
            for node in tree.body:
                for name in _module_constant_names(node):
                    if not name.isupper():
                        continue
                    if name.startswith("DIM_") or name.startswith("DEFAULT_"):
                        continue
                    total_constants += 1
                    has_prov, _ = _has_provenance(src_lines, node.lineno - 1, tokens)
                    if not has_prov:
                        unprovenanced.append(
                            {
                                "module": str(path),
                                "constant": name,
                                "line": node.lineno,
                            }
                        )

        passed = len(unprovenanced) == 0 and total_constants > 0
        res = {
            "verdict": "PROVENANCE-HYPOTHESIS-PASS" if passed else "PROVENANCE-HYPOTHESIS-FAIL",
            "total_constants": total_constants,
            "unprovenanced": unprovenanced,
        }
        cisternal.emit_event(
            "bathos.invariants.provenance_evaluated",
            verdict=res["verdict"],
            total_constants=total_constants,
        )
        return res


def run_provenance_admissibility(
    provenance_tokens: list[str] | None = None,
) -> InvariantAdmissibilityResult:
    """Run separating-pair admissibility for U2 constant provenance."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        kp = root / "kp_constants.py"
        kp.write_text("# Reference: DOI 10.1000/182\nLEARNING_RATE = 0.001\n", encoding="utf-8")
        kn = root / "kn_constants.py"
        kn.write_text("MAGIC_CUTOFF = 42.0\n", encoding="utf-8")
        return evaluate_invariant_admissibility(
            "provenance",
            lambda paths: check_provenance(paths, provenance_tokens=provenance_tokens),
            positive_input=[kp],
            negative_input=[kn],
        )


@dataclass(frozen=True)
class ProvenanceInvariantPlugin:
    """U2 plugin: constant provenance."""

    id: str = "U2"
    name: str = "provenance"
    description: str = "Assert non-exempt module constants carry provenance citations."

    def check(
        self,
        module_paths: Iterable[Path],
        provenance_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run U2 provenance check."""
        return check_provenance(module_paths, provenance_tokens=provenance_tokens)

    def admissibility(
        self,
        provenance_tokens: list[str] | None = None,
    ) -> InvariantAdmissibilityResult:
        """Run U2 separating-pair admissibility check."""
        return run_provenance_admissibility(provenance_tokens=provenance_tokens)
