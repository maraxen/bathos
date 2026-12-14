"""Configuration schema and loader for structural-invariant audits (WP26)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CLASSIFICATION_VOCABULARY: dict[str, list[str]] = {
    "configuration_suffixes": [
        "Config",
        "Spec",
        "Options",
        "Params",
        "Settings",
        "Plan",
        "Schedule",
        "Policy",
        "Mode",
        "Selector",
        "Registry",
        "Capabilities",
        "Strategy",
        "Kwargs",
    ],
    "categorical_tokens": [
        "Encoding",
        "Onehot",
        "OneHot",
        "Token",
        "Vocab",
        "Alphabet",
        "Categorical",
        "Sequence",
    ],
    "artifact_tokens": [
        "Bundle",
        "Checkpoint",
        "Sink",
        "Writer",
        "Output",
        "Weights",
        "designs",
        "atomic_write",
    ],
}

DEFAULT_CONFIG_PROVENANCE_TOKENS: list[str] = [
    "measured",
    "provenance",
    "cited",
    "ref:",
    "reference:",
    "issue #",
    "https://",
]


@dataclass
class InvariantsConfig:
    """Target configuration for structural-invariant audits."""

    target_package: str
    target_source_root: Path
    target_interpreter: Path | None = None
    target_dataclasses: list[str] = field(default_factory=list)
    consumer_module_globs: list[str] = field(default_factory=list)
    categorical_vocabulary_regexes: list[str] = field(
        default_factory=lambda: [
            r"^[A-Z]+_ALPHABET$",
            r"^[A-Z]+_VOCAB$",
        ]
    )
    provenance_tokens: list[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIG_PROVENANCE_TOKENS)
    )
    artifact_round_trip: dict[str, Any] = field(default_factory=dict)
    vendor_source_root: Path | None = None
    vendor_reference_classes: list[str] = field(default_factory=list)
    superset_alias_map: dict[str, str] = field(default_factory=dict)
    sibling_parity_governed: bool = False
    max_seams_threshold: int = 500
    duplication_component_groups: dict[str, str] = field(default_factory=dict)
    duplication_idiom_keywords: list[str] = field(default_factory=list)
    duplication_min_ast_nodes: int = 8
    duplication_similarity_threshold: float = 0.75
    duplication_exclude_name_patterns: list[str] = field(default_factory=lambda: [r"^__\w+__$"])
    duplication_scan_globs: list[str] = field(default_factory=list)
    duplication_confirm: dict[str, Any] = field(default_factory=dict)
    classification_vocabulary: dict[str, list[str]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_CLASSIFICATION_VOCABULARY.items()}
    )


RedsoxConfig = InvariantsConfig


def load_config(config_path: str | Path) -> InvariantsConfig:
    """Load an invariants audit configuration from YAML or TOML."""
    path = Path(config_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    text = path.read_text(encoding="utf-8")
    raw = tomllib.loads(text) if path.suffix == ".toml" else yaml.safe_load(text) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"Configuration file {path} must decode to a mapping")

    source_root = Path(raw.get("target_source_root", ".")).resolve()
    target_interpreter = (
        Path(raw["target_interpreter"]).resolve() if raw.get("target_interpreter") else None
    )
    default_vocab = {k: list(v) for k, v in DEFAULT_CLASSIFICATION_VOCABULARY.items()}

    return InvariantsConfig(
        target_package=str(raw.get("target_package", "")),
        target_source_root=source_root,
        target_interpreter=target_interpreter,
        target_dataclasses=list(raw.get("target_dataclasses", [])),
        consumer_module_globs=list(raw.get("consumer_module_globs", [])),
        categorical_vocabulary_regexes=list(
            raw.get("categorical_vocabulary_regexes", [r"^[A-Z]+_ALPHABET$", r"^[A-Z]+_VOCAB$"])
        ),
        provenance_tokens=list(
            raw.get("provenance_tokens", list(DEFAULT_CONFIG_PROVENANCE_TOKENS))
        ),
        artifact_round_trip=dict(raw.get("artifact_round_trip", {})),
        vendor_source_root=(
            Path(raw["vendor_source_root"]).resolve() if raw.get("vendor_source_root") else None
        ),
        vendor_reference_classes=list(raw.get("vendor_reference_classes", [])),
        superset_alias_map=dict(raw.get("superset_alias_map", {})),
        sibling_parity_governed=bool(raw.get("sibling_parity_governed", False)),
        max_seams_threshold=int(raw.get("max_seams_threshold", 500)),
        duplication_component_groups=dict(raw.get("duplication_component_groups", {})),
        duplication_idiom_keywords=list(raw.get("duplication_idiom_keywords", [])),
        duplication_min_ast_nodes=int(raw.get("duplication_min_ast_nodes", 8)),
        duplication_similarity_threshold=float(raw.get("duplication_similarity_threshold", 0.75)),
        duplication_exclude_name_patterns=list(
            raw.get("duplication_exclude_name_patterns", [r"^__\w+__$"])
        ),
        duplication_scan_globs=list(raw.get("duplication_scan_globs", [])),
        duplication_confirm=dict(raw.get("duplication_confirm", {})),
        classification_vocabulary=dict(raw.get("classification_vocabulary", default_vocab)),
    )
