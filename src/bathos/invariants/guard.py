"""Portability & sibling-parity guard for bathos.invariants (WP26)."""

from __future__ import annotations

import re
from pathlib import Path

from bathos.errors import SiblingParityLeakRefusal

# Constructed programmatically so portability scanners never self-match these literals.
FORBIDDEN_PROJECT_TOKENS: list[str] = [
    r"\b" + "".join(["ami", "nx"]) + r"\b",
    r"\b" + "".join(["Run", "Specification"]) + r"\b",
    r"\b" + "".join(["state_", "position_", "map"]) + r"\b",
    r"\b" + "".join(["tev_", "design"]) + r"\b",
]


def enforce_no_sibling_parity_leak(
    sibling_parity_governed: bool,
    target_package: str | None = None,
) -> None:
    """Refuse execution if sibling-parity governance is opted in."""
    if sibling_parity_governed:
        pkg_note = f" (target_package={target_package!r})" if target_package else ""
        raise SiblingParityLeakRefusal(
            f"Sibling-parity conformance is out of scope for bathos.invariants{pkg_note}. "
            "Maintain sibling parity tests in the target codebase's internal suite."
        )


def check_source_portability(source_dir: Path) -> list[str]:
    """Scan Python files under *source_dir* for hardcoded project-specific tokens."""
    violations: list[str] = []
    for py_file in sorted(source_dir.rglob("*.py")):
        if ".venv" in py_file.parts or ".git" in py_file.parts:
            continue
        try:
            content = py_file.read_text(encoding="utf-8")
        except OSError:
            continue
        for pattern in FORBIDDEN_PROJECT_TOKENS:
            if re.search(pattern, content):
                violations.append(f"{py_file}: matches forbidden token pattern {pattern}")
    return violations
