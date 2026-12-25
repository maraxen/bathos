"""Baseline-protocol parity & held-out fast-path verification (Debt #4025).

Reuses existing sidecar references (``benchmark.baseline_ref``,
``reproduction.requires_pass_stem``, ``[holdout]``, ``[parity.regime]``),
``registry.alias_map``, ``Run.input_digests``, and ``query.get_run`` without
duplicating baseline hyperparameter tables in every sidecar.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.schema import run_failed_reason
from bathos.sidecar import Sidecar

if TYPE_CHECKING:
    from bathos.registry.models import AliasEntry

logger = logging.getLogger(__name__)

_PROTOCOL_CRITICAL_KNOBS = frozenset(
    {
        "dtype",
        "precision",
        "amp_dtype",
        "eval_split",
        "split",
        "dataset_split",
        "batch_size",
        "eval_batch_size",
        "lr",
        "learning_rate",
        "max_steps",
        "epochs",
        "n_steps",
        "seed",
        "scored_scope",
    }
)


def _normalize_knob_name(name: str) -> str:
    return name.lstrip("-").strip().replace("-", "_").lower()


def _normalize_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(float(value)) if isinstance(value, float) else str(value)
    if isinstance(value, (list, tuple)):
        return json.dumps([str(x) for x in value], separators=(",", ":"))
    return str(value).strip()


def discover_project_alias_map(project_root: Path | None) -> list[AliasEntry]:
    """Load project ``alias_map.toml`` if present under ``.bth/``; else return ``[]``."""
    if project_root is None:
        return []
    from bathos.registry.alias_map import load_alias_map

    for rel in (".bth/alias_map.toml", ".bth/registry/alias_map.toml"):
        candidate = project_root / rel
        if candidate.is_file():
            try:
                return list(load_alias_map(candidate))
            except Exception:
                return []
    return []


def build_knob_alias_lookup(entries: Sequence[AliasEntry]) -> dict[str, str]:
    """Map normalized knob names and target aliases to their canonical ``ref`` name."""
    lookup: dict[str, str] = {}
    for entry in entries:
        if entry.kind == "refused":
            continue
        if entry.equivalence not in ("identical", "semantic"):
            continue
        canonical = _normalize_knob_name(entry.ref)
        if not canonical:
            continue
        lookup[canonical] = canonical
        for target in entry.targets:
            t_norm = _normalize_knob_name(target)
            if t_norm:
                lookup[t_norm] = canonical
    return lookup


def extract_cli_flag_knobs(argv: Sequence[str]) -> dict[str, str]:
    """Extract normalized ``{flag: value}`` knobs from script CLI ``argv`` after the script path."""
    tokens = [str(t) for t in argv]
    start = 0
    for idx, tok in enumerate(tokens):
        if tok == "--":
            start = idx + 1
            break
        if idx > 0 and (
            tok.endswith(".py") or tok.endswith(".sh") or tok.endswith(".slurm") or "/" in tok
        ):
            start = idx + 1
            break

    knobs: dict[str, str] = {}
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("-") or tok == "-":
            i += 1
            continue
        if "=" in tok:
            key_raw, val_raw = tok.split("=", 1)
            key = _normalize_knob_name(key_raw)
            if key:
                knobs[key] = val_raw.strip()
            i += 1
            continue
        key = _normalize_knob_name(tok)
        if not key:
            i += 1
            continue
        if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            knobs[key] = tokens[i + 1].strip()
            i += 2
        else:
            knobs[key] = "true"
            i += 1
    return knobs


def _parse_metadata_dict(raw_meta: str | None) -> dict[str, Any]:
    if not raw_meta:
        return {}
    try:
        parsed = json.loads(raw_meta)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _parse_digest_set(raw_digests: str | None) -> set[str]:
    if not raw_digests:
        return set()
    try:
        parsed = json.loads(raw_digests)
        if isinstance(parsed, list):
            return {str(d).strip().lower() for d in parsed if isinstance(d, str) and d.strip()}
    except (json.JSONDecodeError, TypeError):
        pass
    return set()


def _resolve_baseline_run(
    sidecar: Sidecar,
    catalog_dir: Path | None,
    *,
    project_slug: str = "",
) -> Any | None:
    if catalog_dir is None or not catalog_dir.exists():
        return None
    from bathos.query import get_run, list_runs

    ref_candidates: list[str] = []
    if sidecar.baseline_ref and sidecar.baseline_ref.strip():
        ref_candidates.append(sidecar.baseline_ref.strip())
    if sidecar.ratchet is not None and sidecar.ratchet.baseline_ref.strip():
        ref_candidates.append(sidecar.ratchet.baseline_ref.strip())
    if sidecar.reproduction is not None and sidecar.reproduction.reproduces_run.strip():
        ref_candidates.append(sidecar.reproduction.reproduces_run.strip())

    for ref in ref_candidates:
        try:
            run = get_run(ref, catalog_dir, allow_cool_fallback=True, include_superseded=False)
            if run is not None and not run_failed_reason(run.status, run.exit_code):
                return run
        except Exception:
            continue

    if sidecar.reproduction is not None and sidecar.reproduction.requires_pass_stem.strip():
        from bathos.prereg import _matches_exact_stem, _parse_requires_pass_spec

        stem, _pin, bad = _parse_requires_pass_spec(sidecar.reproduction.requires_pass_stem)
        if stem and not bad:
            try:
                runs = list_runs(
                    catalog_dir,
                    project=project_slug or None,
                    status="completed",
                    limit=500,
                )
            except Exception:
                runs = []
            for r in runs:
                if r.outcome != "pass" or run_failed_reason(r.status, r.exit_code):
                    continue
                if _matches_exact_stem(
                    stem,
                    command=r.command or "",
                    argv=r.argv,
                    sidecar_path=r.sidecar_path or "",
                ):
                    return r
    return None


@dataclass(frozen=True)
class BaselineProtocolParityResult:
    """Outcome of automatic baseline-protocol parity check (#4025)."""

    status: str  # "not_applicable" | "baseline_unresolved" | "matched" | "mismatch"
    baseline_run_id: str | None = None
    renamed_knobs_matched: tuple[str, ...] = ()
    exempt_interventions: tuple[str, ...] = ()
    mismatches: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "baseline_run_id": self.baseline_run_id,
            "renamed_knobs_matched": list(self.renamed_knobs_matched),
            "exempt_interventions": list(self.exempt_interventions),
            "mismatches": list(self.mismatches),
        }


def check_baseline_protocol_parity(
    *,
    sidecar: Sidecar,
    argv: Sequence[str],
    catalog_dir: Path | None,
    project_slug: str = "",
    project_root: Path | None = None,
    candidate_input_digests: str | None = None,
    alias_entries: Sequence[AliasEntry] | None = None,
) -> BaselineProtocolParityResult:
    """Verify protocol parity against a cited baseline run without duplicating parameter tables."""
    has_ref = bool(
        (sidecar.baseline_ref or "").strip()
        or (sidecar.ratchet is not None and sidecar.ratchet.baseline_ref.strip())
        or (
            sidecar.reproduction is not None
            and (
                sidecar.reproduction.reproduces_run.strip()
                or sidecar.reproduction.requires_pass_stem.strip()
            )
        )
    )
    if not has_ref:
        return BaselineProtocolParityResult(status="not_applicable")

    base_run = _resolve_baseline_run(sidecar, catalog_dir, project_slug=project_slug)
    if base_run is None:
        return BaselineProtocolParityResult(status="baseline_unresolved")

    entries = (
        list(alias_entries)
        if alias_entries is not None
        else discover_project_alias_map(project_root)
    )
    alias_lookup = build_knob_alias_lookup(entries)

    def _canon(k: str) -> str:
        norm = _normalize_knob_name(k)
        return alias_lookup.get(norm, norm)

    exempt_set: set[str] = set()
    for factor in sidecar.declared_levels:
        exempt_set.add(_canon(factor))
    if sidecar.differential is not None and sidecar.differential.knob.strip():
        exempt_set.add(_canon(sidecar.differential.knob))
    for iso in sidecar.claim_isolates:
        exempt_set.add(_canon(iso))

    base_meta = _parse_metadata_dict(getattr(base_run, "metadata", None))
    base_raw_knobs = extract_cli_flag_knobs(getattr(base_run, "argv", ()) or ())
    cand_raw_knobs = extract_cli_flag_knobs(argv)

    base_canon_knobs: dict[str, tuple[str, str]] = {}
    for rk, rv in base_raw_knobs.items():
        base_canon_knobs[_canon(rk)] = (rk, _normalize_scalar(rv))

    cand_canon_knobs: dict[str, tuple[str, str]] = {}
    for rk, rv in cand_raw_knobs.items():
        cand_canon_knobs[_canon(rk)] = (rk, _normalize_scalar(rv))

    renamed_matched: list[str] = []
    mismatches: list[str] = []
    exempt_used: list[str] = []

    all_knob_keys = sorted(set(base_canon_knobs) | set(cand_canon_knobs))
    for ck in all_knob_keys:
        if ck in exempt_set:
            if ck in base_canon_knobs or ck in cand_canon_knobs:
                exempt_used.append(ck)
            continue
        in_base = ck in base_canon_knobs
        in_cand = ck in cand_canon_knobs
        if in_base and in_cand:
            b_raw, b_val = base_canon_knobs[ck]
            c_raw, c_val = cand_canon_knobs[ck]
            if b_val != c_val:
                mismatches.append(
                    f"knob {ck!r} changed from baseline {b_raw}={b_val!r} to {c_raw}={c_val!r}"
                )
            elif b_raw != c_raw:
                renamed_matched.append(f"{b_raw}->{c_raw} (canonical {ck})")
        elif ck in _PROTOCOL_CRITICAL_KNOBS:
            if in_base and not in_cand:
                b_raw, b_val = base_canon_knobs[ck]
                mismatches.append(
                    f"protocol-critical knob {ck!r} (baseline {b_raw}={b_val!r}) omitted in candidate"
                )
            elif in_cand and not in_base:
                c_raw, c_val = cand_canon_knobs[ck]
                mismatches.append(
                    f"protocol-critical knob {ck!r} ({c_raw}={c_val!r}) added without baseline parity"
                )

    base_regime = (
        dict(base_meta["parity_regime"])
        if isinstance(base_meta.get("parity_regime"), Mapping)
        else {}
    )
    cand_regime = dict(sidecar.parity_regime or {})
    if base_regime and cand_regime:
        base_reg_canon = {_canon(k): (k, _normalize_scalar(v)) for k, v in base_regime.items()}
        cand_reg_canon = {_canon(k): (k, _normalize_scalar(v)) for k, v in cand_regime.items()}
        for rk in sorted(set(base_reg_canon) | set(cand_reg_canon)):
            if rk in exempt_set:
                if rk not in exempt_used:
                    exempt_used.append(rk)
                continue
            if rk in base_reg_canon and rk in cand_reg_canon:
                b_raw, b_val = base_reg_canon[rk]
                c_raw, c_val = cand_reg_canon[rk]
                if b_val != c_val:
                    mismatches.append(
                        f"parity.regime.{rk} changed from {b_raw}={b_val!r} to {c_raw}={c_val!r}"
                    )
                elif b_raw != c_raw:
                    renamed_matched.append(f"regime:{b_raw}->{c_raw} (canonical {rk})")
            elif rk in base_reg_canon:
                b_raw, b_val = base_reg_canon[rk]
                mismatches.append(f"parity.regime.{b_raw}={b_val!r} dropped from candidate")
            else:
                c_raw, c_val = cand_reg_canon[rk]
                mismatches.append(f"parity.regime.{c_raw}={c_val!r} absent in baseline")

    base_digests = _parse_digest_set(getattr(base_run, "input_digests", None))
    cand_digests = _parse_digest_set(candidate_input_digests)
    if sidecar.holdout is None and base_digests and cand_digests and base_digests != cand_digests:
        mismatches.append(
            f"input_digests differ from baseline {base_run.id[:8]} "
            f"(baseline={len(base_digests)}, candidate={len(cand_digests)})"
        )

    return BaselineProtocolParityResult(
        status="mismatch" if mismatches else "matched",
        baseline_run_id=base_run.id,
        renamed_knobs_matched=tuple(sorted(set(renamed_matched))),
        exempt_interventions=tuple(sorted(set(exempt_used))),
        mismatches=tuple(mismatches),
    )


def resolve_holdout_pool_digests(
    pool_entries: Sequence[str],
    base_dir: Path,
) -> tuple[set[str], list[str]]:
    """Resolve ``[holdout].pool`` paths/digests to 64-hex SHA256 digests and missing entries."""
    digests: set[str] = set()
    missing: list[str] = []
    for raw in pool_entries:
        item = raw.strip()
        if not item:
            continue
        if len(item) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in item):
            digests.add(item.lower())
            continue
        p = Path(item)
        cand = p if p.is_absolute() else (base_dir / p)
        if cand.is_file():
            digests.add(hashlib.sha256(cand.read_bytes()).hexdigest())
        else:
            missing.append(item)
    return digests, missing


@dataclass(frozen=True)
class HoldoutGateResult:
    """Result of auto-populating ``heldout_inputs``, overlap checks, and fast-path gate."""

    ok: bool
    verified: bool
    heldout_inputs: tuple[str, ...] = ()
    pool_digests: tuple[str, ...] = ()
    valid_ref_reexec: bool | None = None
    errors: tuple[str, ...] = ()


def verify_holdout_overlap_and_fast_path(
    *,
    sidecar: Sidecar,
    sidecar_dir: Path,
    catalog_dir: Path | None,
    project_slug: str,
    run_input_digests: str | None,
    git_hash: str,
    heldout_fast_path: bool = False,
    derived_from: str | None = None,
    linked_obs_run_id: str | None = None,
) -> HoldoutGateResult:
    """Auto-populate ``heldout_inputs`` from ``input_digests`` and verify overlap/fast-path (#4025)."""
    holdout = sidecar.holdout
    if holdout is None:
        return HoldoutGateResult(ok=True, verified=False)

    pool_digests, missing_pool = resolve_holdout_pool_digests(holdout.pool, sidecar_dir)
    cand_digests = _parse_digest_set(run_input_digests)
    matched_heldout = sorted(cand_digests & pool_digests) if pool_digests else []

    errors: list[str] = []
    if heldout_fast_path:
        if not holdout.pool:
            errors.append("--heldout-fast-path requires a non-empty [holdout].pool")
        if missing_pool:
            errors.append(f"[holdout].pool missing files: {', '.join(missing_pool)}")
        req_floor = holdout.floor if holdout.floor is not None else 1
        if len(matched_heldout) < req_floor:
            errors.append(
                f"held-out fast-path requires at least {req_floor} matched [holdout].pool input(s), "
                f"got {len(matched_heldout)}"
            )

    # Check overlap against prior exploratory/observation runs in the catalog.
    check_digests = (
        set(matched_heldout) if matched_heldout else (pool_digests if heldout_fast_path else set())
    )
    if check_digests and catalog_dir is not None and catalog_dir.exists():
        from bathos.query import get_run, list_runs

        prior_runs: list[Any] = []
        try:
            prior_runs = list_runs(catalog_dir, project=project_slug or None, limit=500)
        except Exception:
            prior_runs = []
        if linked_obs_run_id:
            try:
                obs_run = get_run(
                    linked_obs_run_id,
                    catalog_dir,
                    allow_cool_fallback=True,
                    include_superseded=True,
                )
                if obs_run is not None and all(r.id != obs_run.id for r in prior_runs):
                    prior_runs.append(obs_run)
            except Exception as exc:
                logger.debug(
                    "Could not fetch linked observation run %s: %s", linked_obs_run_id, exc
                )

        for prior in prior_runs:
            prior_meta = _parse_metadata_dict(getattr(prior, "metadata", None))
            is_exploratory = getattr(prior, "epistemic_class", "") == "exploratory" or (
                linked_obs_run_id is not None and prior.id == linked_obs_run_id
            )
            if not is_exploratory:
                continue
            prior_digests = _parse_digest_set(getattr(prior, "input_digests", None))
            for k in ("heldout_inputs", "inputs"):
                raw_list = prior_meta.get(k)
                if isinstance(raw_list, list):
                    for entry in raw_list:
                        if isinstance(entry, str) and len(entry.strip()) == 64:
                            prior_digests.add(entry.strip().lower())
            overlap = sorted(check_digests & prior_digests)
            if overlap:
                errors.append(
                    f"holdout pool input(s) {overlap[0][:12]}... overlap with prior exploratory run "
                    f"{prior.id[:8]}"
                )
                break

    # Verify anchor commit SHA parity and reference re-execution invariance on fast-path.
    valid_ref_reexec: bool | None = None
    if heldout_fast_path:
        anchor_ref = (derived_from or "").strip() or (sidecar.baseline_ref or "").strip()
        repro_ref = (
            sidecar.reproduction.reproduces_run.strip()
            if sidecar.reproduction and sidecar.reproduction.reproduces_run
            else ""
        ) or (linked_obs_run_id or "")

        if (anchor_ref or repro_ref) and (catalog_dir is None or not catalog_dir.exists()):
            errors.append(
                "held-out fast-path cannot verify anchored/reference run without an accessible catalog"
            )
        elif catalog_dir is not None and catalog_dir.exists():
            from bathos.query import get_run

            if anchor_ref:
                try:
                    anchor_run = get_run(
                        anchor_ref, catalog_dir, allow_cool_fallback=True, include_superseded=True
                    )
                except Exception:
                    anchor_run = None
                if anchor_run is None:
                    errors.append(
                        f"held-out fast-path anchor run {anchor_ref!r} could not be resolved in catalog"
                    )
                else:
                    anchor_sha = (getattr(anchor_run, "git_hash", "") or "").strip()
                    if (
                        anchor_sha
                        and anchor_sha != "unknown"
                        and git_hash
                        and git_hash != "unknown"
                        and anchor_sha != git_hash
                    ):
                        errors.append(
                            f"held-out fast-path commit mismatch: HEAD {git_hash[:8]} != anchored "
                            f"run {anchor_run.id[:8]} ({anchor_sha[:8]})"
                        )

            if repro_ref:
                try:
                    ref_run = get_run(
                        repro_ref, catalog_dir, allow_cool_fallback=True, include_superseded=True
                    )
                except Exception:
                    ref_run = None
                if ref_run is None or ref_run.status != "completed" or ref_run.exit_code != 0:
                    valid_ref_reexec = False
                    errors.append(
                        f"held-out fast-path reference run {repro_ref!r} is missing or did not complete cleanly"
                    )
                else:
                    ref_digests = _parse_digest_set(getattr(ref_run, "input_digests", None))
                    if bool(check_digests & ref_digests):
                        valid_ref_reexec = False
                        errors.append(
                            f"held-out fast-path reference run {ref_run.id[:8]} overlaps held-out pool inputs"
                        )
                    else:
                        valid_ref_reexec = True

    verified = (
        (not errors)
        and bool(matched_heldout)
        and (holdout.floor is None or len(matched_heldout) >= holdout.floor)
    )
    return HoldoutGateResult(
        ok=not errors,
        verified=verified,
        heldout_inputs=tuple(matched_heldout),
        pool_digests=tuple(sorted(pool_digests)),
        valid_ref_reexec=valid_ref_reexec,
        errors=tuple(errors),
    )
