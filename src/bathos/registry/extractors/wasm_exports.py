"""Thin ``bathos.knob_extractors`` wrapper for ``wasm_exports`` (WP33).

Delegates binary WASM parsing to :mod:`bathos_parity_runner.extractors` so the
standalone runner keeps a pure stdlib + ``cisternal-core`` import graph while
``bth registry extract --extractor wasm_exports`` receives a canonical
:class:`~bathos.registry.models.ReferenceSurface`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.registry.extractors.python_ast import verify_checkout
from bathos.registry.models import KnobEntry, ReferenceSurface


class WasmExportsExtractor:
    """Knob extractor for binary WebAssembly module Export sections (``id=7``)."""

    name = "wasm_exports"

    def extractor_sha256(self) -> str:
        """Return SHA-256 over ``wasm_exports.py`` and ``bathos_parity_runner/extractors.py``."""
        import bathos_parity_runner.extractors as runner_extractors

        h = hashlib.sha256()
        h.update(Path(__file__).read_bytes())
        h.update(b"\x00")
        if runner_extractors.__file__ is not None:
            h.update(Path(runner_extractors.__file__).read_bytes())
        return h.hexdigest()

    def extract(
        self,
        checkout: Path,
        commit: str,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ReferenceSurface:
        """Extract exported descriptors from a ``.wasm`` binary under *checkout*."""
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError("WasmExportsExtractor.extract requires a non-empty pinned commit")

        from bathos_parity_runner.extractors import extract_wasm_exports_from_file

        cfg: Mapping[str, Any] = config or {}
        if "wasm_exports" in cfg and isinstance(cfg["wasm_exports"], Mapping):
            cfg = cfg["wasm_exports"]

        resolved_checkout = Path(checkout).expanduser().resolve()
        if not resolved_checkout.is_dir():
            raise FileNotFoundError(f"Checkout directory does not exist: {resolved_checkout}")

        verify_git = cfg.get("verify_git", True)
        if not isinstance(verify_git, bool):
            raise ValueError("WasmExportsExtractor config 'verify_git' must be a bool")
        actual_commit = (
            verify_checkout(resolved_checkout, commit, require_clean=True)
            if verify_git
            else commit.strip().lower()
        )

        raw_wasm = cfg.get("wasm_path") or cfg.get("module_path") or cfg.get("wasm")
        if isinstance(raw_wasm, str) and raw_wasm.strip():
            cand = Path(raw_wasm.strip()).expanduser()
            wasm_file = cand if cand.is_absolute() else (resolved_checkout / cand)
            wasm_file = wasm_file.resolve()
        else:
            found = sorted(resolved_checkout.glob("*.wasm"))
            if len(found) == 1:
                wasm_file = found[0].resolve()
            elif not found:
                raise ValueError(
                    "WasmExportsExtractor requires config['wasm_path'] or a .wasm file in checkout"
                )
            else:
                raise ValueError(
                    "Multiple .wasm files found in checkout; specify config['wasm_path']"
                )

        try:
            rel_src = wasm_file.relative_to(resolved_checkout).as_posix()
        except ValueError:
            rel_src = wasm_file.name

        repo = str(cfg.get("repo") or wasm_file.stem).strip() or "wasm"
        include_non_knob = bool(cfg.get("include_non_knob_exports", True))
        namespace_refs = bool(cfg.get("namespace_refs", True))

        candidates = extract_wasm_exports_from_file(
            wasm_file,
            source=rel_src,
            include_non_knob_exports=include_non_knob,
        )

        knobs: list[KnobEntry] = []
        unresolved: list[str] = []
        for cand in candidates:
            ref = f"{repo}__{cand['canonical_name']}" if namespace_refs else str(cand["name"])
            is_resolved = bool(cand.get("resolved", True))
            reason = "" if is_resolved else "non_constant_init"
            if not is_resolved:
                unresolved.append(f"{rel_src}:{cand['export_index']}: {ref} ({reason})")
            knobs.append(
                KnobEntry(
                    repo=repo,
                    ref=ref,
                    type=str(cand["type"]),
                    default_repr=cand.get("default_repr"),
                    source=rel_src,
                    line=int(cand["export_index"]),
                    resolved=is_resolved,
                    unresolved_reason=reason,
                    slug=repo,
                    dest=str(cand["name"]),
                    class_name=str(cand["export_kind"]),
                    help_text=json.dumps(cand["descriptor"], sort_keys=True),
                    is_manual=False,
                )
            )

        return ReferenceSurface(
            schema_version="1.0.0",
            extractor=self.name,
            extractor_sha256=self.extractor_sha256(),
            commits={repo: actual_commit},
            knobs=tuple(knobs),
            unresolved=tuple(unresolved),
        )
