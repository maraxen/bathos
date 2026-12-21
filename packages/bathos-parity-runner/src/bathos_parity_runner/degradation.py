"""Black-box degradation, use-restriction enforcement, and §2.4 limit statements."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_JDG_ID_RE = re.compile(r"^jdg_[0-9a-f]{16}$")
_UNRESTRICTED_MARKERS = frozenset({"", "none", "unrestricted", "public"})

NON_DISTRIBUTIONAL_KINDS = frozenset(
    {"bitwise", "numerical", "structural", "behavioral", "semantic"}
)


class RunnerPolicyError(ValueError):
    """Raised when standalone runner policy refuses execution before or during a run."""


class UseRestrictionRefusedError(RunnerPolicyError):
    """Raised when a restricted target/reference lacks owner-confirmed permitted_use_basis."""


class StochasticValidationError(RunnerPolicyError):
    """Raised when a stochastic target without seed_knob attempts a non-distributional use."""


def enforce_use_restriction(
    declaration: Mapping[str, Any],
    *,
    adapter_manifest: Mapping[str, Any] | None = None,
    judgements_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Refuse restricted references or targets without an owner-confirmed permitted_use_basis.

    An agent-only judgement (``actor.kind != "person"``) or missing judgement record is refused.
    """
    judgements = judgements_by_id or {}

    def _check_entry(entry: Mapping[str, Any], where: str) -> None:
        raw_rest = entry.get("use_restriction")
        if not isinstance(raw_rest, str):
            return
        restriction = raw_rest.strip()
        if restriction.lower() in _UNRESTRICTED_MARKERS:
            return

        basis = entry.get("permitted_use_basis")
        if basis is None or (isinstance(basis, str) and not basis.strip()):
            raise UseRestrictionRefusedError(
                f"{where}: use_restriction={restriction!r} requires an owner-confirmed "
                f"permitted_use_basis judgement"
            )

        if isinstance(basis, Mapping):
            actor_kind = (
                str(basis.get("actor_kind") or basis.get("confirmed_by") or "").strip().lower()
            )
            basis_id = str(basis.get("judgement_id") or basis.get("basis") or "").strip()
            if actor_kind == "agent" or actor_kind not in {"person", "owner", "human"}:
                raise UseRestrictionRefusedError(
                    f"{where}: permitted_use_basis must be owner-confirmed (actor.kind='person'), "
                    f"got actor_kind={actor_kind!r}"
                )
            basis_str = basis_id
        elif isinstance(basis, str):
            basis_str = basis.strip()
        else:
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis must be a jdg_<16-hex> id or owner-confirmed record"
            )

        if not _JDG_ID_RE.match(basis_str):
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} is not an owner-confirmed "
                f"judgement id (expected jdg_<16-hex> backed by actor.kind='person')"
            )

        rec = judgements.get(basis_str)
        if rec is None:
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} has no judgement record in "
                f"judgements.jsonl; owner confirmation cannot be verified"
            )
        actor = rec.get("actor")
        actor_kind = str(actor.get("kind", "")).strip() if isinstance(actor, Mapping) else ""
        if actor_kind != "person":
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} was recorded by actor.kind={actor_kind!r}; "
                f"agent-only basis is refused for use_restriction={restriction!r}"
            )
        choice = str(rec.get("choice") or "").strip()
        if not choice:
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} has an empty choice"
            )
        choice_l = choice.lower()
        if choice_l in {
            "denied",
            "deny",
            "revoked",
            "revoke",
            "expired",
            "rejected",
        } or choice_l.startswith(("denied", "revoked", "expired")):
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} choice={choice!r} is not an allowing judgement"
            )
        for other in judgements.values():
            if (
                isinstance(other, Mapping)
                and str(other.get("supersedes") or "").strip() == basis_str
            ):
                raise UseRestrictionRefusedError(
                    f"{where}: permitted_use_basis={basis_str!r} has been superseded"
                )
        subject = str(rec.get("subject") or "").strip()
        if not subject:
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} has an empty subject"
            )
        entry_name = str(entry.get("name") or "").strip()
        entry_id = str(entry.get("id") or "").strip()
        match_tokens = {tok for tok in (entry_name, entry_id) if tok}
        if not match_tokens:
            raise UseRestrictionRefusedError(
                f"{where}: restricted entry has no name or id to match judgement subject"
            )
        matched = any(
            subject == tok or subject == f"reference:{tok}" or subject == f"target:{tok}"
            for tok in match_tokens
        )
        if not matched:
            shown = entry_name or entry_id
            raise UseRestrictionRefusedError(
                f"{where}: permitted_use_basis={basis_str!r} subject={subject!r} does not match {shown!r}"
            )

    refs = declaration.get("reference")
    if isinstance(refs, list):
        for idx, ref in enumerate(refs):
            if isinstance(ref, Mapping):
                _check_entry(ref, f"declaration.reference[{idx}]")

    if isinstance(adapter_manifest, Mapping):
        target = adapter_manifest.get("target")
        if isinstance(target, Mapping):
            _check_entry(target, "adapter.target")


def validate_stochastic_uses(
    declaration: Mapping[str, Any],
    *,
    adapter_manifest: Mapping[str, Any] | None = None,
) -> None:
    """Reject non-distributional uses when target is stochastic without a seed_knob."""
    if not isinstance(adapter_manifest, Mapping):
        return
    target = adapter_manifest.get("target")
    target_map = target if isinstance(target, Mapping) else {}
    det = adapter_manifest.get("determinism")
    det_map = det if isinstance(det, Mapping) else {}

    stochastic = bool(det_map.get("stochastic", target_map.get("stochastic", False)))
    seed_knob = (
        det_map.get("seed_knob")
        if det_map.get("seed_knob") is not None
        else target_map.get("seed_knob")
    )
    has_seed = isinstance(seed_knob, str) and bool(seed_knob.strip())
    if not stochastic or has_seed:
        return

    uses = declaration.get("use")
    if not isinstance(uses, list):
        return
    for idx, use in enumerate(uses):
        if not isinstance(use, Mapping):
            continue
        pkind = str(use.get("parity_kind") or "").strip()
        if pkind != "distributional":
            raise StochasticValidationError(
                f"declaration.use[{idx}] ({use.get('id', '?')!r}) declares parity_kind={pkind!r} "
                f"against a stochastic black-box target with no seed_knob; non-distributional "
                f"uses require seed_knob or parity_kind='distributional'"
            )


def find_unexposed_knobs(
    cell: Mapping[str, Any],
    *,
    exposed_knobs: Iterable[str] | None,
) -> list[str]:
    """Return planned knob names referenced by *cell* that the black-box adapter does not expose."""
    if exposed_knobs is None:
        return []
    exposed = {str(k) for k in exposed_knobs}
    required: list[str] = []
    for field in ("knob_setting", "knobs", "knob_overrides", "fixed_knobs"):
        mapping = cell.get(field)
        if isinstance(mapping, Mapping):
            for k in mapping:
                ks = str(k)
                if ks not in exposed and ks not in required:
                    required.append(ks)
    raw_req = cell.get("required_knobs")
    if isinstance(raw_req, Sequence) and not isinstance(raw_req, (str, bytes)):
        for k in raw_req:
            ks = str(k)
            if ks not in exposed and ks not in required:
                required.append(ks)
    return required


def build_establish_statement(
    *,
    instrumentation: str,
    adapter_kind: str,
    stochastic: bool = False,
    has_seed_knob: bool = False,
    not_exposed_count: int = 0,
    self_attested_ordering: bool = True,
    determinism_k: int = 2,
) -> dict[str, Any]:
    """Build the fixed §2.4 'what this run can and cannot establish' disclosure block."""
    can_establish = [
        f"Black-box input/output behaviour across executed cells via {adapter_kind!r} adapter "
        "captured as canonical .npy/.npz array digests.",
        "Digest integrity of stored inputs, declared artifacts, and outputs via cisternal-core unit packs.",
    ]
    if determinism_k >= 2 and (not stochastic or has_seed_knob):
        can_establish.append(
            f"Same-input repeatability on the target executable across {determinism_k} repeated runs."
        )
    if stochastic and not has_seed_knob:
        can_establish.append(
            "Distributional parity comparisons only (no fixed-seed pointwise identity)."
        )

    cannot_establish = [
        "Internal layer/component causality or first-divergence localization "
        "(black-box runs record root outputs only; no internal tensor hooks or source AST access).",
        "Behavior of unexposed controls or flags marked not_covered / not_exposed.",
        "Exhaustive coverage outside the executed input suite and declared regime.",
    ]
    if instrumentation == "black_box":
        cannot_establish.append(
            "Internal library imports or in-process RNG/CUDA determinism beyond declared version_cmd and seed_knob."
        )
    if stochastic and not has_seed_knob:
        cannot_establish.append(
            "Deterministic or bitwise/numerical pointwise parity (target is stochastic without seed_knob)."
        )
    if not_exposed_count > 0:
        cannot_establish.append(
            f"Equivalence for {not_exposed_count} planned cell(s) whose required knobs are not exposed."
        )
    if self_attested_ordering:
        cannot_establish.append(
            "Third-party pre-registration ordering proof beyond the bundle's self-attested timestamp "
            "(until pre-anchored in an ingesting ledger before run start)."
        )

    return {
        "title": "what this run can and cannot establish",
        "instrumentation": instrumentation,
        "adapter_kind": adapter_kind,
        "components_scope": "root_only",
        "first_divergence_available": False,
        "can_establish": can_establish,
        "cannot_establish": cannot_establish,
    }
