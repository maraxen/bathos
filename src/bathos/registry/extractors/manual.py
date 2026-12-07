"""Declarative ``manual`` knob extractor for non-AST targets (spec §4.1, §8.2, WP10b).

Reads declarative TOML or JSON knob specifications without importing or executing
upstream packages. Registered under ``bathos.knob_extractors`` as ``manual``.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.registry.extractors.python_ast import verify_checkout
from bathos.registry.models import KnobEntry, ReferenceSurface


@dataclass(frozen=True)
class ManualSpecConfig:
    """Configuration for :class:`ManualExtractor`."""

    repo: str = ""
    spec_path: str = ""
    knobs: tuple[dict[str, Any], ...] = ()
    verify_git: bool = True

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ManualSpecConfig:
        """Build from a mapping (TOML/JSON config dict)."""
        raw_knobs = data.get("knobs", ())
        if not isinstance(raw_knobs, (list, tuple)):
            raise ValueError("ManualSpecConfig.knobs must be a list of mappings")
        knobs = tuple(dict(item) for item in raw_knobs)
        verify_git = data.get("verify_git", True)
        if not isinstance(verify_git, bool):
            raise ValueError("ManualSpecConfig.verify_git must be a bool")
        return cls(
            repo=str(data.get("repo", "")).strip(),
            spec_path=str(data.get("spec_path", "")).strip(),
            knobs=knobs,
            verify_git=verify_git,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "repo": self.repo,
            "spec_path": self.spec_path,
            "knobs": [dict(k) for k in self.knobs],
            "verify_git": self.verify_git,
        }


def _load_spec_file(spec_path: Path) -> dict[str, Any]:
    if not spec_path.is_file():
        raise FileNotFoundError(f"Manual knob spec file not found: {spec_path}")
    text = spec_path.read_text(encoding="utf-8")
    raw = json.loads(text) if spec_path.suffix.lower() == ".json" else tomllib.loads(text)
    if not isinstance(raw, dict):
        raise ValueError(f"Manual knob spec {spec_path} must be a TOML/JSON table")
    return raw


def _resolve_spec_path(checkout: Path, spec_path_str: str) -> Path:
    candidate = Path(spec_path_str).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    return (checkout / candidate).resolve()


def _build_manual_knob(
    raw: Mapping[str, Any],
    *,
    idx: int,
    default_repo: str,
    default_source: str,
) -> KnobEntry:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Manual knob[{idx}] must be a mapping")
    repo = str(raw.get("repo", default_repo)).strip()
    if not repo:
        raise ValueError(f"Manual knob[{idx}] missing non-empty 'repo'")
    ref = str(raw.get("ref", "")).strip()
    if not ref:
        raise ValueError(f"Manual knob[{idx}] missing non-empty 'ref'")
    knob_type = str(raw.get("type", "object")).strip() or "object"
    default_repr_raw = raw.get("default_repr")
    default_repr = None if default_repr_raw is None else str(default_repr_raw)
    source = str(raw.get("source", default_source))
    line_raw = raw.get("line", 0)
    if isinstance(line_raw, bool) or not isinstance(line_raw, int) or line_raw < 0:
        raise ValueError(f"Manual knob[{idx}] ({ref}) 'line' must be a non-negative int")
    resolved_val = raw.get("resolved", True)
    if not isinstance(resolved_val, bool):
        raise ValueError(f"Manual knob[{idx}] ({ref}) 'resolved' must be a bool")

    slug = str(raw.get("slug", ""))
    dest = str(raw.get("dest", ""))
    if not slug and "__" in ref:
        slug, _, dest_part = ref.partition("__")
        if not dest:
            dest = dest_part

    return KnobEntry(
        repo=repo,
        ref=ref,
        type=knob_type,
        default_repr=default_repr,
        source=source,
        line=line_raw,
        resolved=resolved_val,
        unresolved_reason=str(raw.get("unresolved_reason", "")),
        slug=slug,
        dest=dest,
        class_name=str(raw.get("class_name", "")),
        type_comment=str(raw.get("type_comment", "")),
        help_text=str(raw.get("help_text", "")),
        is_manual=True,
    )


class ManualExtractor:
    """Declarative :class:`~bathos.registry.extractors.KnobExtractor` for non-AST targets."""

    name = "manual"

    def extractor_sha256(self) -> str:
        """Return SHA-256 of ``manual.py`` bytes."""
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def extract(
        self,
        checkout: Path,
        commit: str,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ReferenceSurface:
        """Load manual knob definitions from a TOML/JSON spec or inline config."""
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError("ManualExtractor.extract requires a non-empty pinned commit")

        cfg_map: Mapping[str, Any] = config or {}
        if "manual" in cfg_map and isinstance(cfg_map["manual"], Mapping):
            cfg_map = cfg_map["manual"]
        cfg = ManualSpecConfig.from_dict(cfg_map)

        resolved_checkout = Path(checkout).expanduser().resolve()
        if not resolved_checkout.is_dir():
            raise FileNotFoundError(f"Checkout directory does not exist: {resolved_checkout}")

        if cfg.verify_git:
            actual_commit = verify_checkout(resolved_checkout, commit, require_clean=True)
        else:
            actual_commit = commit.strip().lower()

        spec_payload: dict[str, Any] = {}
        default_source = "<manual>"
        if cfg.spec_path:
            resolved_spec = _resolve_spec_path(resolved_checkout, cfg.spec_path)
            spec_payload = _load_spec_file(resolved_spec)
            try:
                default_source = resolved_spec.relative_to(resolved_checkout).as_posix()
            except ValueError:
                default_source = resolved_spec.name
        elif not cfg.knobs:
            # Support default manual_knobs.toml/json inside checkout when no config is passed.
            for candidate_name in ("manual_knobs.toml", "manual_knobs.json"):
                candidate = resolved_checkout / candidate_name
                if candidate.is_file():
                    spec_payload = _load_spec_file(candidate)
                    default_source = candidate_name
                    break
            else:
                raise ValueError(
                    "ManualExtractor requires config['spec_path'], config['knobs'], "
                    "or manual_knobs.{toml,json} in checkout"
                )

        spec_commit = str(spec_payload.get("commit", "")).strip().lower()
        if spec_commit and spec_commit != actual_commit:
            raise ValueError(
                f"Manual knob spec commit {spec_commit!r} does not match pinned commit {actual_commit!r}"
            )

        repo = cfg.repo or str(spec_payload.get("repo", "")).strip()
        if not repo:
            raise ValueError("ManualExtractor requires non-empty 'repo' in config or spec file")

        raw_knobs = spec_payload.get("knobs", spec_payload.get("knob", cfg.knobs))
        if not isinstance(raw_knobs, (list, tuple)):
            raise ValueError("Manual knob spec 'knobs' must be a list of tables/objects")

        knobs: list[KnobEntry] = []
        seen_refs: set[str] = set()
        unresolved: list[str] = []
        for idx, raw_knob in enumerate(raw_knobs):
            entry = _build_manual_knob(
                raw_knob,
                idx=idx,
                default_repo=repo,
                default_source=default_source,
            )
            if entry.ref in seen_refs:
                raise ValueError(f"Duplicate manual knob ref {entry.ref!r}")
            seen_refs.add(entry.ref)
            if not entry.resolved:
                reason = entry.unresolved_reason or "unresolved"
                unresolved.append(f"{entry.source}:{entry.line}: {entry.ref} ({reason})")
            knobs.append(entry)

        schema_version = str(spec_payload.get("schema_version", "1.0.0"))
        return ReferenceSurface(
            schema_version=schema_version,
            extractor=self.name,
            extractor_sha256=self.extractor_sha256(),
            commits={repo: actual_commit},
            knobs=tuple(knobs),
            unresolved=tuple(unresolved),
        )
