"""Tests for bathos error codes and resolution hints."""

import ast
from pathlib import Path

from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode

BUILTIN_EXCEPTIONS = {
    "ValueError",
    "RuntimeError",
    "KeyError",
    "NotImplementedError",
    "TypeError",
    "AttributeError",
    "IndexError",
    "SystemExit",
    "Exception",
    "BaseException",
    "StopIteration",
    "GeneratorExit",
    "FileExistsError",
    "FileNotFoundError",
    "OSError",
    "LookupError",
    "ImportError",
}
EXCLUDED_FILES = {"cli.py"}


def _collect_raised_exception_classes(src_root: Path) -> set[str]:
    raised = set()
    for py_file in src_root.rglob("*.py"):
        if py_file.name in EXCLUDED_FILES:
            continue
        tree = ast.parse(py_file.read_text())
        # Names bound as locals (assignment targets, for targets, with-targets)
        # or as `except ... as name` handlers are re-raise idioms, not class
        # references: e.g. campaigns.py builds `mismatch = CampaignError(...)`
        # and later does `raise mismatch`. A bare-name raise of a bound local
        # tells us nothing about a *class* needing a registered code.
        bound: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bound.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and node.exc is not None:
                exc = node.exc
                if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name):
                    if exc.func.id not in bound:
                        raised.add(exc.func.id)
                elif isinstance(exc, ast.Name) and exc.id not in bound:
                    raised.add(exc.id)
    return raised


def test_every_domain_exception_has_registered_code():
    src_root = Path(__file__).parent.parent / "src" / "bathos"
    raised = _collect_raised_exception_classes(src_root)
    domain_exceptions = raised - BUILTIN_EXCEPTIONS
    unregistered = domain_exceptions - set(EXCEPTION_TO_CODE)
    assert not unregistered, (
        f"Domain exceptions raised in src/bathos/ with no EXCEPTION_TO_CODE entry: {unregistered}. "
        "Add them to EXCEPTION_TO_CODE in src/bathos/errors.py."
    )


def test_resolution_hints_complete():
    """Verify that every BathosErrorCode has a non-empty RESOLUTION_HINTS entry."""
    missing = set(BathosErrorCode) - set(RESOLUTION_HINTS)
    assert not missing, f"Missing RESOLUTION_HINTS entries for: {missing}"


def test_resolution_hints_nonempty():
    """Verify that every RESOLUTION_HINTS entry is a non-empty string."""
    for code, hint in RESOLUTION_HINTS.items():
        assert hint and hint.strip(), f"Empty resolution hint for {code}"


def test_campaign_approval_error_codes_registered():
    """Verify all 7 #3633 campaign approval error classes map 1-to-1 to BathosErrorCode."""
    expected = {
        "CampaignApprovalError": BathosErrorCode.CAMPAIGN_APPROVAL_ERROR,
        "ApprovalAgentRefusedError": BathosErrorCode.CAMPAIGN_APPROVAL_AGENT_REFUSED,
        "ApprovalMissingError": BathosErrorCode.CAMPAIGN_APPROVAL_MISSING,
        "ApprovalDuplicateError": BathosErrorCode.CAMPAIGN_APPROVAL_DUPLICATE,
        "ApprovalBindingMismatchError": BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED,
        "ApprovalOwnerMismatchError": BathosErrorCode.CAMPAIGN_APPROVAL_OWNER_MISMATCH,
        "ApprovalExpiredError": BathosErrorCode.CAMPAIGN_APPROVAL_EXPIRED,
    }
    for cls_name, code in expected.items():
        assert EXCEPTION_TO_CODE[cls_name] == code
        assert RESOLUTION_HINTS[code].strip()
