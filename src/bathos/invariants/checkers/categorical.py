"""U4: Categorical encoding boundary declaration invariant checker plugin."""

from __future__ import annotations

import ast
import re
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

DEFAULT_ALPHABET_REGEX = re.compile(
    r"^(MPNN|AF|PROTEIN|DNA|RNA|AMINO|VOCAB|ALPHABET|[A-Z]+_ALPHABET|[A-Z]+_VOCAB)$"
)
DEFAULT_CONVERSION_REGEX = re.compile(
    r"^(af|mpnn|onehot|token|vocab|alphabet)_to_"
    r"(af|mpnn|onehot|token|vocab|alphabet|indices?)$",
    re.IGNORECASE,
)
DEFAULT_DOCSTRING_HINTS = (
    "alphabet",
    "vocabulary",
    "amino-acid order",
    "amino acid order",
    "AF order",
    "MPNN order",
    "one-hot",
    "onehot",
    "encoding order",
)


def scan_module_for_declaration(
    src: str, filename: str = "<unknown>", cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Scan a single Python module for explicit categorical alphabet declarations."""
    cfg = cfg or {}
    alphabet_re = cfg.get("alphabet_regex", DEFAULT_ALPHABET_REGEX)
    if isinstance(alphabet_re, str):
        alphabet_re = re.compile(alphabet_re)
    conversion_re = cfg.get("conversion_regex", DEFAULT_CONVERSION_REGEX)
    if isinstance(conversion_re, str):
        conversion_re = re.compile(conversion_re)
    docstring_hints = tuple(cfg.get("docstring_hints", DEFAULT_DOCSTRING_HINTS))

    try:
        tree = ast.parse(src, filename=filename)
    except SyntaxError as e:
        raise RuntimeError(f"Failed to parse source file {filename}: {e}") from e

    evidence: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if (
                    isinstance(tgt, ast.Name)
                    and alphabet_re.match(tgt.id)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and node.value.value.isupper()
                    and 15 <= len(node.value.value) <= 30
                ):
                    evidence.append(
                        {
                            "kind": "constant_declaration",
                            "name": tgt.id,
                            "line": node.lineno,
                            "value": node.value.value,
                        }
                    )
        elif isinstance(node, ast.FunctionDef):
            if conversion_re.match(node.name):
                evidence.append(
                    {
                        "kind": "conversion_function",
                        "name": node.name,
                        "line": node.lineno,
                    }
                )
            fn_doc = ast.get_docstring(node)
            if fn_doc and any(h in fn_doc.lower() for h in docstring_hints):
                evidence.append(
                    {
                        "kind": "function_docstring_hint",
                        "name": node.name,
                        "line": node.lineno,
                    }
                )

    passed = len(evidence) > 0
    return {
        "verdict": "CATEGORICAL-HYPOTHESIS-PASS" if passed else "CATEGORICAL-HYPOTHESIS-FAIL",
        "evidence": evidence,
    }


@cisternal.tool(registry="bathos.invariants", name="check_categorical")
def check_categorical(
    module_paths: Iterable[Path], regex_list: list[str] | None = None
) -> dict[str, Any]:
    """Assert categorical encoding boundaries declare explicit alphabet conventions."""
    with cisternal.span("bathos.invariants.check_categorical"):
        all_evidence: list[dict[str, Any]] = []
        cfg: dict[str, Any] = {}
        if regex_list:
            cfg["alphabet_regex"] = "|".join(regex_list)

        for path in module_paths:
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as e:
                raise RuntimeError(f"Failed to read module {path}: {e}") from e
            res = scan_module_for_declaration(content, filename=str(path), cfg=cfg)
            if res["evidence"]:
                all_evidence.extend(res["evidence"])

        passed = len(all_evidence) > 0
        res = {
            "verdict": "CATEGORICAL-HYPOTHESIS-PASS" if passed else "CATEGORICAL-HYPOTHESIS-FAIL",
            "evidence": all_evidence,
        }
        cisternal.emit_event(
            "bathos.invariants.categorical_evaluated",
            verdict=res["verdict"],
            evidence_count=len(all_evidence),
        )
        return res


def run_categorical_admissibility(
    regex_list: list[str] | None = None,
) -> InvariantAdmissibilityResult:
    """Run separating-pair admissibility for U4 categorical boundary declarations."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        kp = root / "kp_encoding.py"
        kp.write_text('CANONICAL_ALPHABET = "ACDEFGHIKLMNPQRSTVWY"\n', encoding="utf-8")
        kn = root / "kn_encoding.py"
        kn.write_text("def encode(x):\n    return x\n", encoding="utf-8")
        return evaluate_invariant_admissibility(
            "categorical",
            lambda paths: check_categorical(paths, regex_list=regex_list),
            positive_input=[kp],
            negative_input=[kn],
        )


@dataclass(frozen=True)
class CategoricalInvariantPlugin:
    """U4 plugin: categorical encoding boundary declaration."""

    id: str = "U4"
    name: str = "categorical"
    description: str = "Assert categorical encoding boundaries declare alphabet/order conventions."

    def check(
        self,
        module_paths: Iterable[Path],
        regex_list: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run U4 categorical check."""
        return check_categorical(module_paths, regex_list=regex_list)

    def admissibility(
        self,
        regex_list: list[str] | None = None,
    ) -> InvariantAdmissibilityResult:
        """Run U4 separating-pair admissibility check."""
        return run_categorical_admissibility(regex_list=regex_list)
