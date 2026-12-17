from __future__ import annotations

import fnmatch
import logging
import math
import re
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import duckdb

from bathos.index import catalog_readable, connect_read
from bathos.sidecar import columns_referenced, find_sidecar, is_parity_or_discrepancy_toml
from bathos.walk import iter_project_files

logger = logging.getLogger(__name__)


class IssueSeverity(str, Enum):  # noqa: UP042 - inheriting str preserves str(Enum) returning Enum member value for serialization
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass
class LintIssue:
    path: Path
    directory: str
    issue: str
    severity: IssueSeverity
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.severity.value}: {self.path} — {self.issue}: {self.detail}"


_VERB_NOUN_RE = re.compile(r"^[a-z][a-z0-9]*_[a-z][a-z0-9_]*$")
_YYMMDD_RE = re.compile(r"^\d{6}_[a-z][a-z0-9_]*$")
_SLURM_VERB_NOUN_RE = re.compile(r"^[a-z][a-z0-9]*_[a-z][a-z0-9_]*$")
_NUMERIC_LITERAL_RE = re.compile(r"(?<![a-zA-Z_])\b-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b")
_PVALUE_TERM_RE = re.compile(r"\bp[\w]*\s*(?:<=|<)\s*0?\.\d+", re.IGNORECASE)
_OR_SPLIT_RE = re.compile(r"\bOR\b", re.IGNORECASE)

# Run-lock files written by `_write_manifest` (bathos/runner.py): the manifest
# filename is built from the *sidecar's* stem (which already ends in ".bth"),
# so the file on disk is "<script_stem>.bth.<run_id>.bth.lock.toml" -- distinct
# from, and not matched by, the plain "*.bth.toml" sidecar suffix.
_SIDECAR_SUFFIX = ".bth.toml"
_LOCK_FILE_SUFFIX = ".bth.lock.toml"


def iter_project_sidecars(root: Path) -> list[Path]:
    """Find every "*.bth.toml" sidecar at or below `root`, in sorted order.

    Thin wrapper over `bathos.walk.iter_project_files`, which owns the
    boundary-pruning logic and documents why a bare rglob is wrong here. The
    `lint.boundary_pruned` event name is preserved rather than taking the shared
    default, so lint's scope reductions stay distinguishable in telemetry from
    compaction's and postmortem lookup's.

    Excludes ``*.parity.bth.toml`` and ``*.discrepancies.bth.toml`` (WP03a).
    """
    return [
        p
        for p in iter_project_files(root, _SIDECAR_SUFFIX, event_name="lint.boundary_pruned")
        if not is_parity_or_discrepancy_toml(p)
    ]


_DIR_RULES: dict[str, dict] = {
    "experiments": {
        "pattern": _VERB_NOUN_RE,
        "extensions": {".py"},
        "sidecar": IssueSeverity.ERROR,
    },
    "benchmarks": {
        "pattern": _VERB_NOUN_RE,
        "extensions": {".py"},
        "sidecar": IssueSeverity.ERROR,
    },
    "validation": {
        "pattern": _VERB_NOUN_RE,
        "extensions": {".py"},
        "sidecar": IssueSeverity.WARNING,
    },
    "analysis": {
        "pattern": _VERB_NOUN_RE,
        "extensions": {".py"},
        "sidecar": None,
    },
    "data": {
        "pattern": _VERB_NOUN_RE,
        "extensions": {".py"},
        "sidecar": None,
    },
    "slurm": {
        "pattern": _SLURM_VERB_NOUN_RE,
        "extensions": {".slurm"},
        "sidecar": None,
    },
    "debug": {
        "pattern": _YYMMDD_RE,
        "extensions": {".py"},
        "sidecar": None,
    },
    "explore": {
        "pattern": _YYMMDD_RE,
        "extensions": {".py"},
        "sidecar": None,
    },
    "scratch": {
        "pattern": _YYMMDD_RE,
        "extensions": {".py"},
        "sidecar": None,
    },
}


_NAMING_TOP_KEYS = frozenset({"exempt", "exempt_dirs"})
_NAMING_DIR_KEYS = frozenset(
    {"exempt", "extensions", "extra_extensions", "pattern", "enabled", "sidecar"}
)
_SIDECAR_LEVELS: dict[str, IssueSeverity | None] = {
    "error": IssueSeverity.ERROR,
    "warning": IssueSeverity.WARNING,
    "none": None,
}


def _copy_default_dir_rules() -> dict[str, dict[str, Any]]:
    return {
        dir_name: {
            "pattern": rules["pattern"],
            "extensions": set(rules["extensions"]),
            "sidecar": rules["sidecar"],
            "enabled": True,
            "custom_pattern": False,
        }
        for dir_name, rules in _DIR_RULES.items()
    }


def _parse_str_list(val: object, field_name: str) -> tuple[str, ...] | str:
    """Return tuple of non-empty strings, or an error detail string."""
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        return f"{field_name} must be a list of non-empty strings"
    return tuple(val)


def _resolve_naming_config(
    project_root: Path,
) -> tuple[
    dict[str, dict[str, Any]],
    tuple[str, ...],
    dict[str, tuple[str, ...]],
    set[str],
    list[LintIssue],
]:
    """Load `.bth.toml` `[lint.naming]` overrides and exemptions on top of `_DIR_RULES`."""
    effective = _copy_default_dir_rules()
    global_exempt: tuple[str, ...] = ()
    dir_exempt: dict[str, tuple[str, ...]] = {}
    exempt_dirs: set[str] = set()
    config_issues: list[LintIssue] = []

    bth_toml = project_root / ".bth.toml"
    if not bth_toml.is_file():
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues

    def _err(detail: str) -> None:
        config_issues.append(
            LintIssue(
                path=bth_toml,
                directory="config",
                issue="invalid_lint_config",
                severity=IssueSeverity.ERROR,
                detail=detail,
            )
        )

    try:
        raw = bth_toml.read_bytes()
    except OSError as exc:
        _err(f"cannot read {bth_toml}: {exc}")
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues

    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        if b"naming" in raw.lower() or b"[lint" in raw.lower():
            _err(f"cannot parse {bth_toml}: {exc}")
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues

    lint_tbl = data.get("lint")
    if lint_tbl is None:
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues
    if not isinstance(lint_tbl, dict):
        _err("[lint] must be a table")
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues

    naming_tbl = lint_tbl.get("naming")
    if naming_tbl is None:
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues
    if not isinstance(naming_tbl, dict):
        _err("[lint.naming] must be a table")
        return effective, global_exempt, dir_exempt, exempt_dirs, config_issues

    allowed_top = _NAMING_TOP_KEYS | set(_DIR_RULES)
    unknown_top = sorted(set(naming_tbl) - allowed_top)
    if unknown_top:
        _err(f"[lint.naming] has unknown key(s): {unknown_top}")

    if "exempt" in naming_tbl:
        parsed = _parse_str_list(naming_tbl["exempt"], "[lint.naming].exempt")
        if isinstance(parsed, str):
            _err(parsed)
        else:
            global_exempt = parsed

    if "exempt_dirs" in naming_tbl:
        parsed = _parse_str_list(naming_tbl["exempt_dirs"], "[lint.naming].exempt_dirs")
        if isinstance(parsed, str):
            _err(parsed)
        else:
            for raw_dir in parsed:
                norm_dir = raw_dir.strip().replace("\\", "/").removeprefix("scripts/").strip("/")
                if norm_dir not in _DIR_RULES:
                    _err(
                        f"[lint.naming].exempt_dirs contains unknown directory {raw_dir!r}; "
                        f"expected one of {sorted(_DIR_RULES)}"
                    )
                else:
                    exempt_dirs.add(norm_dir)

    for dir_name in _DIR_RULES:
        if dir_name not in naming_tbl:
            continue
        dir_cfg = naming_tbl[dir_name]
        section = f"[lint.naming.{dir_name}]"
        if not isinstance(dir_cfg, dict):
            _err(f"{section} must be a table")
            continue
        unknown_dir = sorted(set(dir_cfg) - _NAMING_DIR_KEYS)
        if unknown_dir:
            _err(f"{section} has unknown key(s): {unknown_dir}")

        if "exempt" in dir_cfg:
            parsed = _parse_str_list(dir_cfg["exempt"], f"{section}.exempt")
            if isinstance(parsed, str):
                _err(parsed)
            else:
                dir_exempt[dir_name] = parsed

        if "enabled" in dir_cfg:
            if not isinstance(dir_cfg["enabled"], bool):
                _err(f"{section}.enabled must be a boolean")
            else:
                effective[dir_name]["enabled"] = dir_cfg["enabled"]

        if "extensions" in dir_cfg:
            parsed = _parse_str_list(dir_cfg["extensions"], f"{section}.extensions")
            if isinstance(parsed, str):
                _err(parsed)
            elif any(not ext.startswith(".") or len(ext) < 2 for ext in parsed):
                _err(f"{section}.extensions entries must start with '.' (e.g. '.py')")
            else:
                effective[dir_name]["extensions"] = set(parsed)

        if "extra_extensions" in dir_cfg:
            parsed = _parse_str_list(dir_cfg["extra_extensions"], f"{section}.extra_extensions")
            if isinstance(parsed, str):
                _err(parsed)
            elif any(not ext.startswith(".") or len(ext) < 2 for ext in parsed):
                _err(f"{section}.extra_extensions entries must start with '.' (e.g. '.sh')")
            else:
                effective[dir_name]["extensions"] = effective[dir_name]["extensions"] | set(parsed)

        if "pattern" in dir_cfg:
            pat_val = dir_cfg["pattern"]
            if not isinstance(pat_val, str) or not pat_val:
                _err(f"{section}.pattern must be a non-empty regex string")
            else:
                try:
                    effective[dir_name]["pattern"] = re.compile(pat_val)
                    effective[dir_name]["custom_pattern"] = True
                except re.error as exc:
                    _err(f"{section}.pattern is not a valid regex: {exc}")

        if "sidecar" in dir_cfg:
            sc_val = dir_cfg["sidecar"]
            if not isinstance(sc_val, str) or sc_val.lower() not in _SIDECAR_LEVELS:
                _err(f"{section}.sidecar must be one of {sorted(_SIDECAR_LEVELS)}")
            else:
                effective[dir_name]["sidecar"] = _SIDECAR_LEVELS[sc_val.lower()]

    return effective, global_exempt, dir_exempt, exempt_dirs, config_issues


def _is_naming_exempt(
    script: Path,
    project_root: Path,
    scripts_dir: Path,
    global_exempt: tuple[str, ...],
    dir_exempt: tuple[str, ...],
) -> bool:
    rel_root = script.relative_to(project_root).as_posix()
    rel_scripts = script.relative_to(scripts_dir).as_posix()
    name = script.name
    for pat in (*global_exempt, *dir_exempt):
        norm = pat.strip().replace("\\", "/").lstrip("./")
        if not norm:
            continue
        if "/" in norm:
            if fnmatch.fnmatchcase(rel_root, norm) or fnmatch.fnmatchcase(rel_scripts, norm):
                return True
        elif fnmatch.fnmatchcase(name, norm):
            return True
    return False


def lint_project(
    project_root: Path, *, strict: bool = False, strict_measures: bool = False
) -> list[LintIssue]:
    scripts_dir = project_root / "scripts"
    effective_rules, global_exempt, dir_exempt, exempt_dirs, config_issues = _resolve_naming_config(
        project_root
    )
    issues: list[LintIssue] = list(config_issues)

    if scripts_dir.exists():
        for dir_name, rules in effective_rules.items():
            dir_path = scripts_dir / dir_name
            if not dir_path.exists():
                continue

            dir_naming_disabled = dir_name in exempt_dirs or not rules.get("enabled", True)
            per_dir_pats = dir_exempt.get(dir_name, ())

            for script in sorted(dir_path.iterdir()):
                if script.name.startswith(".") or script.name.startswith("_") or script.is_dir():
                    continue

                # Skip sidecar and run-lock files (the latter written by `_write_manifest`
                # in runner.py as "<script_stem>.bth.<run_id>.bth.lock.toml" -- it ends in
                # ".bth.lock.toml", not ".bth.toml", so needs its own check here).
                if script.suffix == ".toml" and (
                    script.name.endswith(_SIDECAR_SUFFIX) or script.name.endswith(_LOCK_FILE_SUFFIX)
                ):
                    continue

                stem = script.stem
                ext = script.suffix
                exempt = dir_naming_disabled or _is_naming_exempt(
                    script, project_root, scripts_dir, global_exempt, per_dir_pats
                )

                if not exempt:
                    if ext not in rules["extensions"]:
                        issues.append(
                            LintIssue(
                                path=script,
                                directory=dir_name,
                                issue="naming",
                                severity=IssueSeverity.ERROR,
                                detail=f"expected extension {rules['extensions']}, got {ext!r}",
                            )
                        )
                        continue

                    if not rules["pattern"].match(stem):
                        if rules.get("custom_pattern"):
                            expected = f"pattern {rules['pattern'].pattern!r}"
                        elif dir_name not in ("debug", "explore", "scratch"):
                            expected = "verb_noun"
                        else:
                            expected = "YYMMDD_desc"
                        issues.append(
                            LintIssue(
                                path=script,
                                directory=dir_name,
                                issue="naming",
                                severity=IssueSeverity.ERROR,
                                detail=f"expected {expected} style, got {stem!r}",
                            )
                        )

                if (
                    rules["sidecar"] is not None
                    and ext in rules["extensions"]
                    and find_sidecar(script) is None
                ):
                    issues.append(
                        LintIssue(
                            path=script,
                            directory=dir_name,
                            issue="missing_sidecar",
                            severity=rules["sidecar"],
                            detail=f"create {stem}.bth.toml next to this script",
                        )
                    )

        # Tier-1 checks for validation/production experiments
        issues.extend(check_novel_or_reproduces_declared(project_root))

        # Tier-1 check: null-capable outcomes need a positive control (debt #1071)
        issues.extend(check_positive_control_missing(project_root))

        # Tier-1 check: uncorrected multiple-comparisons in outcome conditions (debt #1071)
        issues.extend(check_multiple_comparisons(project_root))

        # Worst-case aggregates gating a verdict with no [breakdown] (spec 261026 D4, #6872)
        issues.extend(check_aggregate_without_breakdown(project_root))

        # Outcomes SQL column binding vs [result_schema] (#3619) and static [outputs] write-isolation (#6870)
        issues.extend(check_outcome_schema_columns(project_root))
        issues.extend(check_outputs_write_isolation(project_root))

        # Epistemic-class contract: stage_name canonicality, restage hints, source grammar (spec §3.1-3.2)
        issues.extend(check_epistemic_sidecars(project_root))

        # Observation promotion, [holdout], laundering tripwire, & calibration run sources (spec §3.4-3.5, S4/S5)
        issues.extend(check_holdout_and_observation_lint(project_root))
        issues.extend(check_calibration_sources(project_root))

        # Unmeasured prose data-quality/filtering claims (#2662) and factor coverage declarations (#2200)
        issues.extend(check_unmeasured_data_quality_claims(project_root))
        issues.extend(check_factor_coverage_lint(project_root))
        issues.extend(check_anti_dilution_and_decomposition(project_root))

        # Unit of independence (#3094) and source/batch confound (#3095) checks
        issues.extend(check_unit_of_independence(project_root))
        issues.extend(check_source_batch_confound(project_root))

        # Step-back review records lint
        issues.extend(check_stepback_reviews(project_root))

    # Landed method-correction sweep (#3099)
    issues.extend(check_correction_sweep(project_root))

    # Scope premises & decision provenance (#3711)
    issues.extend(check_scope_premises(project_root))

    # Outcomes derived negation, DuckDB 3VL NULL fail-closed dry-run, & plan-file literal lint (#3989)
    issues.extend(check_outcome_derived_negation(project_root))
    issues.extend(check_outcome_fail_closed_nulls(project_root))
    issues.extend(check_outcome_plan_literals(project_root))

    # Measure provenance & threshold-convention alignment (#3096, PREREG-010)
    issues.extend(check_measure_provenance(project_root, strict_measures=strict_measures))

    # Estimand, null-role, coverage/power, & assumption discipline (#2677, PREREG-011, STAT-009)
    issues.extend(check_estimand_nulls_assumptions(project_root))

    # AC-06 (#2199): wire check_single_cell_gate into lint_project when a project catalog exists
    issues.extend(_lint_single_cell_campaigns(project_root))

    # Closure Register (#3350): validate .bth/closures.toml if present
    issues.extend(check_closures(project_root))

    # Structured verdict negative-claim gate (#3352, HYG-011) and failure taxonomy (#3354, HYG-012)
    issues.extend(check_negative_verdicts(project_root, strict=strict))
    issues.extend(check_failure_taxonomy(project_root, strict=strict))

    # Direction Checks (#3353): [direction] validation, non-sidecar rejection, and catalog health
    issues.extend(check_direction_checks(project_root))

    # Fractional Margin-Burn Ratchets (#4023): [ratchet] config/sidecar validation & baseline lint
    issues.extend(check_ratchet_checks(project_root))

    # Epistemic outcomes, escalation packets, and S3/S8 step-back drift (#3097)
    issues.extend(check_epistemic_outcomes(project_root))
    issues.extend(check_escalation_packets(project_root))
    issues.extend(check_stepback_drift(project_root))

    # Parity regime, pre-encoder feature diff, full-boundary deliverable, layer scope, and port provenance (#3832, #2322, WP22/#2314)
    issues.extend(check_parity_full_support_regime(project_root))
    issues.extend(check_parity_preencoder_feature_diff(project_root))
    issues.extend(check_parity_full_boundary_deliverable(project_root))
    issues.extend(check_parity_layer_scope(project_root))
    issues.extend(check_port_provenance(project_root))
    issues.extend(check_parity_guidance_example_blocks(project_root))
    issues.extend(check_umbrella_discrepancy(project_root))
    issues.extend(check_single_seed_contrast_scatter(project_root))

    return issues


_VERDICT_LINT_KEYS = frozenset({"strict_legacy", "strict_postmortem_taxonomy"})


def _resolve_verdicts_config(
    project_root: Path,
) -> tuple[bool, bool, re.Pattern[str] | None, list[LintIssue]]:
    """Read `.bth.toml` `[lint.verdicts]` and `[claim].negative_outcome_pattern`."""
    strict_legacy = False
    strict_postmortem_taxonomy = False
    neg_pattern: re.Pattern[str] | None = None
    issues: list[LintIssue] = []

    bth_toml = project_root / ".bth.toml"
    if not bth_toml.is_file():
        return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues

    def _err(detail: str) -> None:
        issues.append(
            LintIssue(
                path=bth_toml,
                directory="config",
                issue="invalid_lint_config",
                severity=IssueSeverity.ERROR,
                detail=detail,
            )
        )

    try:
        data = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
    except Exception:
        return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues

    claim_tbl = data.get("claim")
    if isinstance(claim_tbl, dict) and isinstance(claim_tbl.get("negative_outcome_pattern"), str):
        pat_str = claim_tbl["negative_outcome_pattern"].strip()
        if pat_str:
            with suppress(re.error):
                neg_pattern = re.compile(pat_str, re.IGNORECASE)

    lint_tbl = data.get("lint")
    if not isinstance(lint_tbl, dict):
        return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues

    verdicts_tbl = lint_tbl.get("verdicts")
    if verdicts_tbl is None:
        return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues
    if not isinstance(verdicts_tbl, dict):
        _err("[lint.verdicts] must be a table")
        return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues

    unknown = sorted(set(verdicts_tbl) - _VERDICT_LINT_KEYS)
    if unknown:
        _err(f"[lint.verdicts] has unknown key(s): {unknown}")

    for key in ("strict_legacy", "strict_postmortem_taxonomy"):
        if key in verdicts_tbl:
            val = verdicts_tbl[key]
            if not isinstance(val, bool):
                _err(f"[lint.verdicts].{key} must be a boolean")
            elif key == "strict_legacy":
                strict_legacy = val
            else:
                strict_postmortem_taxonomy = val

    return strict_legacy, strict_postmortem_taxonomy, neg_pattern, issues


def _ack_matches_banner(acks: Sequence[str], banner: dict[str, Any]) -> bool:
    from bathos.verdicts import _id_or_path_matches

    candidates = [
        str(banner.get("addendum_id", "")),
        str(banner.get("addendum_path", "")),
        str(banner.get("parent_id", "")),
    ]
    return any(
        _id_or_path_matches(ack, cand)
        for ack in acks
        if ack and ack.strip()
        for cand in candidates
        if cand
    )


def check_negative_verdicts(project_root: Path, *, strict: bool = False) -> list[LintIssue]:
    """Fail-closed negative-claim lint gate (`HYG-011`, port of `asr just c5-negatives`)."""
    from bathos.doc_store import _scan_doc_directories, extract_doc_citations
    from bathos.errors import VerdictAddendumInvalidError
    from bathos.findings import list_findings
    from bathos.verdicts import (
        _is_addendum_mapping,
        _parse_addendum_mapping,
        _rel_path_str,
        _scan_verdict_sources,
        discover_verdicts,
        resolve_supersession_banners,
        validate_verdict,
    )

    strict_legacy, _, neg_pattern, cfg_issues = _resolve_verdicts_config(project_root)
    issues: list[LintIssue] = list(cfg_issues)
    effective_strict = strict or strict_legacy

    # Validate addenda syntax/required reason first
    for p, source_kind, data in _scan_verdict_sources(
        project_root, include_findings=True, include_docs=True
    ):
        if not _is_addendum_mapping(data):
            continue
        try:
            _parse_addendum_mapping(
                data,
                default_id=p.stem,
                source_kind=source_kind,
                file_path=p,
                rel_path=_rel_path_str(p, project_root),
            )
        except VerdictAddendumInvalidError as exc:
            issues.append(
                LintIssue(
                    path=p,
                    directory=p.parent.name,
                    issue="verdict_addendum_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=str(exc),
                )
            )

    # Validate discovered verdicts (Rules N1-N5)
    verdicts = discover_verdicts(
        project_root,
        include_findings=True,
        include_docs=True,
        attach_banners=True,
        raise_on_shape_error=False,
    )
    sev_map = {
        "error": IssueSeverity.ERROR,
        "warning": IssueSeverity.WARNING,
        "info": IssueSeverity.INFO,
    }
    for v in verdicts:
        res = validate_verdict(
            v,
            strict_legacy=effective_strict,
            force_structured=False,
            legacy=not effective_strict,
            negative_pattern=neg_pattern,
        )
        v_path = v.file_path or project_root
        v_dir = v_path.parent.name if v.file_path else "verdicts"
        for iss in res.issues:
            issues.append(
                LintIssue(
                    path=v_path,
                    directory=v_dir,
                    issue=iss.issue,
                    severity=sev_map.get(iss.severity, IssueSeverity.ERROR),
                    detail=iss.message,
                )
            )

    # Rule N6: active decision docs, findings, or closures citing superseded claims without acknowledgment
    seen_docs: set[Path] = set()
    for ds in _scan_doc_directories(project_root):
        for md_path in sorted(ds.rglob("*.md")):
            resolved_md = md_path.resolve()
            if resolved_md in seen_docs or "archive" in md_path.parts:
                continue
            seen_docs.add(resolved_md)
            try:
                content = md_path.read_text(encoding="utf-8")
            except OSError:
                continue
            citations = extract_doc_citations(content)
            if citations.doc_status in ("superseded", "archived"):
                continue
            rel_doc = _rel_path_str(resolved_md, project_root)
            banners = resolve_supersession_banners(
                project_root,
                doc_path=rel_doc,
                parent_path=rel_doc,
                run_ids=citations.run_ids,
                campaign_ids=citations.campaign_ids,
                finding_id=citations.finding_ids[0] if citations.finding_ids else "",
            )
            for b in banners:
                if not _ack_matches_banner(citations.acknowledged_overrides, b):
                    issues.append(
                        LintIssue(
                            path=md_path,
                            directory="docs",
                            issue="superseded_claim_unacknowledged",
                            severity=IssueSeverity.WARNING,
                            detail=b.get("banner_text", ""),
                        )
                    )

    with suppress(Exception):
        for f in list_findings(workspace_root=project_root, include_superseded=False):
            if f.active_status in ("superseded", "void") or not f.supersession_banners:
                continue
            acks: list[str] = []
            if f.file_path and f.file_path.is_file():
                with suppress(Exception):
                    fdata = tomllib.loads(f.file_path.read_text(encoding="utf-8"))
                    for k in ("acknowledged_addenda", "acknowledged_overrides"):
                        raw_ack = fdata.get(k)
                        if isinstance(raw_ack, list):
                            acks.extend(str(x) for x in raw_ack if isinstance(x, str))
            for b in f.supersession_banners:
                if not _ack_matches_banner(acks, b):
                    issues.append(
                        LintIssue(
                            path=f.file_path or (project_root / ".bth" / "findings"),
                            directory="findings",
                            issue="superseded_claim_unacknowledged",
                            severity=IssueSeverity.WARNING,
                            detail=b.get("banner_text", ""),
                        )
                    )

    closures_path = project_root / ".bth" / "closures.toml"
    if closures_path.is_file():
        with suppress(Exception):
            from bathos.closures import list_avenues

            for av in list_avenues(workspace_root=project_root, check_validity=True):
                if av.status in ("VOID", "UNTESTED", "PARKED") or not av.supersession_banners:
                    continue
                for b in av.supersession_banners:
                    issues.append(
                        LintIssue(
                            path=closures_path,
                            directory="closures",
                            issue="superseded_claim_unacknowledged",
                            severity=IssueSeverity.WARNING,
                            detail=f"Avenue '{av.id}': {b.get('banner_text', '')}",
                        )
                    )

    return issues


def check_failure_taxonomy(project_root: Path, *, strict: bool = False) -> list[LintIssue]:
    """Validate `failure_class` & `establishing_control` taxonomy and closure consistency (`HYG-012`)."""
    from bathos.postmortem import ValidationError as PMValidationError
    from bathos.postmortem import _validate_failure_taxonomy, parse_postmortem

    _, strict_postmortem_taxonomy, _, cfg_issues = _resolve_verdicts_config(project_root)
    issues: list[LintIssue] = list(cfg_issues)
    effective_strict = strict or strict_postmortem_taxonomy

    for pm_file in iter_project_files(
        project_root, ".bth.postmortem.toml", event_name="lint.boundary_pruned"
    ):
        try:
            pm = parse_postmortem(pm_file)
        except ValueError:
            continue
        pm_errors: list[PMValidationError] = []
        pm_warnings: list[str] = []
        _validate_failure_taxonomy(
            pm,
            None,
            pm_errors,
            pm_warnings,
            pm_file,
            strict_taxonomy=effective_strict,
        )
        for err in pm_errors:
            msg = err.message
            if "establishing_control" in msg:
                issue_name = "postmortem_control_required"
            elif "Invalid failure_class" in msg:
                issue_name = "postmortem_failure_class_invalid"
            else:
                issue_name = "postmortem_taxonomy_invalid"
            issues.append(
                LintIssue(
                    path=pm_file,
                    directory=pm_file.parent.name,
                    issue=issue_name,
                    severity=IssueSeverity.ERROR,
                    detail=msg,
                )
            )
        for warn in pm_warnings:
            if "run-id check skipped" in warn:
                continue
            issue_name = (
                "weak_closure_undetermined"
                if "weak_closure" in warn
                else "postmortem_missing_failure_class"
            )
            issues.append(
                LintIssue(
                    path=pm_file,
                    directory=pm_file.parent.name,
                    issue=issue_name,
                    severity=IssueSeverity.WARNING,
                    detail=warn,
                )
            )

    closures_path = project_root / ".bth" / "closures.toml"
    if closures_path.is_file():
        with suppress(Exception):
            from bathos.closures import list_avenues

            for av in list_avenues(workspace_root=project_root, check_validity=True):
                if av.status == "CLOSED-MECHANISM" and "undetermined" in av.failure_classes:
                    issues.append(
                        LintIssue(
                            path=closures_path,
                            directory="closures",
                            issue="closure_weak_undetermined",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"Avenue '{av.id}' is CLOSED-MECHANISM but linked to "
                                f"undetermined failure_class ({', '.join(av.weak_closure_reasons)})"
                            ),
                        )
                    )

    return issues


def check_closures(project_root: Path) -> list[LintIssue]:
    """Validate <project_root>/.bth/closures.toml schema, supersedes, and read-time validity."""
    closures_path = project_root / ".bth" / "closures.toml"
    if not closures_path.exists():
        return []

    from bathos.closures import CLOSED_OR_VOID_STATUSES, validate_closures

    issues: list[LintIssue] = []
    # Check schema + supersedes offline; check links when findings/catalog exist
    has_findings_dir = (project_root / ".bth" / "findings").is_dir()
    report = validate_closures(project_root, check_links=False)
    for err in report.errors:
        issues.append(
            LintIssue(
                path=closures_path,
                directory=".bth",
                issue="closure_invalid",
                severity=IssueSeverity.ERROR,
                detail=err,
            )
        )

    if not report.ok:
        return issues

    for rec in report.avenues:
        if rec.effective_validity == "needs_recheck":
            detail = "; ".join(rec.validity_warnings) or (
                f"Avenue '{rec.id}' requires recheck due to hidden runs or invalid findings"
            )
            issues.append(
                LintIssue(
                    path=closures_path,
                    directory=".bth",
                    issue="closure_needs_recheck",
                    severity=IssueSeverity.WARNING,
                    detail=detail,
                )
            )
        elif rec.finding_ids and (has_findings_dir or rec.status in CLOSED_OR_VOID_STATUSES):
            for vw in rec.validity_warnings:
                if "finding" in vw and "not found" in vw:
                    issues.append(
                        LintIssue(
                            path=closures_path,
                            directory=".bth",
                            issue="closure_unlinked_finding",
                            severity=IssueSeverity.WARNING,
                            detail=f"Avenue '{rec.id}': {vw}",
                        )
                    )

    return issues


def check_novel_or_reproduces_declared(project_root: Path) -> list[LintIssue]:
    """Check that validation/production experiments declare [reproduction] or novel=true (AC-7, Tier-1).

    Filesystem-only check: reads sidecars directly from disk.
    Error-severity for validation/production stage_name values.

    Args:
        project_root: Path to project root.

    Returns:
        List of LintIssue objects with severity ERROR for validation/production violations.
    """
    from bathos.sidecar import SidecarKind, parse_sidecar

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []

    # Only check experiments and validation sidecars
    for dir_name in ["experiments", "validation"]:
        dir_path = scripts_dir / dir_name
        if not dir_path.exists():
            continue

        for script in sorted(dir_path.iterdir()):
            if script.name.startswith(".") or script.name.startswith("_") or script.is_dir():
                continue

            # Skip non-sidecar files
            if not (
                script.suffix == ".toml" and script.name.endswith(".bth.toml")
            ) or is_parity_or_discrepancy_toml(script):
                continue

            # Parse sidecar
            try:
                sidecar = parse_sidecar(script)
            except Exception:
                # Silently skip unparseable sidecars — other lint checks will catch them
                continue

            # Only enforce for experiment sidecars in validation/production stages
            if sidecar.kind != SidecarKind.EXPERIMENT:
                continue

            if sidecar.gate_stage not in ("validation", "production"):
                continue

            # Check: must have [reproduction] or novel=true
            has_reproduction = sidecar.reproduction is not None and (
                sidecar.reproduction.reproduces_paper or sidecar.reproduction.reproduces_run
            )

            if not has_reproduction and not sidecar.novel:
                issues.append(
                    LintIssue(
                        path=script,
                        directory=dir_name,
                        issue="NOVEL_OR_REPRODUCES_REQUIRED",
                        severity=IssueSeverity.ERROR,
                        detail="validation/production experiment must declare [reproduction] or novel=true",
                    )
                )

    return issues


def check_positive_control_missing(project_root: Path) -> list[LintIssue]:
    """Flag experiment sidecars with a null-capable outcome but no positive control (debt #1071).

    Filesystem-only check: reads sidecars directly from disk. WARNING-severity (not ERROR --
    advisory, so it doesn't retroactively break every pre-existing sidecar in a lint-clean
    project the day this check ships).

    A "null-capable" outcome is one that could legitimately fire when the measured effect is
    genuinely absent -- a `fail` label, or any branch declared `is_residual=true` (the
    catch-all fallback). Without a positive control ([differential] or
    [controls].positive_outcome), such a sidecar has no way to tell "the effect is genuinely
    absent" apart from "the measurement pipeline is broken" -- the exact incident this debt
    was filed after (13 experiments where a broken/insensitive pipeline silently read as a
    legitimate null result).
    """
    from bathos.sidecar import SidecarKind, parse_sidecar

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []

    for dir_name in ["experiments", "validation"]:
        dir_path = scripts_dir / dir_name
        if not dir_path.exists():
            continue

        for script in sorted(dir_path.iterdir()):
            if script.name.startswith(".") or script.name.startswith("_") or script.is_dir():
                continue

            if not (
                script.suffix == ".toml" and script.name.endswith(".bth.toml")
            ) or is_parity_or_discrepancy_toml(script):
                continue

            try:
                sidecar = parse_sidecar(script)
            except Exception:
                # Silently skip unparseable sidecars — other lint checks will catch them
                continue

            if sidecar.kind != SidecarKind.EXPERIMENT:
                continue

            is_null_capable = any(
                label == "fail" or spec.is_residual for label, spec in sidecar.outcomes.items()
            )
            if not is_null_capable:
                continue

            has_differential = sidecar.differential is not None
            has_positive_control = bool(
                sidecar.controls is not None and sidecar.controls.positive_outcome
            )
            if has_differential or has_positive_control:
                continue

            issues.append(
                LintIssue(
                    path=script,
                    directory=dir_name,
                    issue="POSITIVE_CONTROL_MISSING",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        "sidecar has a null-capable outcome (fail/is_residual) but no "
                        "[differential] block and no [controls].positive_outcome — cannot "
                        "distinguish 'effect genuinely absent' from 'measurement broken'"
                    ),
                )
            )

    return issues


def check_aggregate_without_breakdown(project_root: Path) -> list[LintIssue]:
    """Flag sidecars whose verdict rests on a worst-case aggregate with no `[breakdown]` (STAT-005).

    Filesystem-only (Tier-1): ERROR for confirmatory sidecars whose `[outcomes]` rest on an
    uncovered worst-case aggregate (#6872), WARNING for exploratory/calibrating/legacy sidecars.
    A maximum over units says nothing about how many units produced it; `[breakdown]` makes the
    run emit the worst unit, the runner-up, the median and the count over the bound. Covered by a
    `[breakdown.aggregates]` entry or a run-time `waive`.
    Detection is `bathos.sidecar.uncovered_aggregates` (the same one `bth run` prints from).
    """
    from bathos.sidecar import parse_sidecar, resolve_epistemic_class, uncovered_aggregates

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []
    for dir_name in ["experiments", "benchmarks", "validation"]:
        dir_path = scripts_dir / dir_name
        if not dir_path.exists():
            continue
        for script in sorted(dir_path.iterdir()):
            if script.name.startswith(".") or script.name.startswith("_") or script.is_dir():
                continue
            if not script.name.endswith(".bth.toml") or is_parity_or_discrepancy_toml(script):
                continue
            try:
                sidecar = parse_sidecar(script)
            except Exception:
                # Unparseable sidecars are reported by the other checks
                continue
            cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=False)
            for u in uncovered_aggregates(sidecar):
                sev = (
                    IssueSeverity.ERROR
                    if cls == "confirmatory"
                    and any(src.startswith("outcomes.") for src in u.sources)
                    else IssueSeverity.WARNING
                )
                issues.append(
                    LintIssue(
                        path=script,
                        directory=dir_name,
                        issue="AGGREGATE_WITHOUT_BREAKDOWN",
                        severity=sev,
                        detail=(
                            f"{u.column!r} gates a verdict ({', '.join(u.sources)}) with no "
                            f"[breakdown]; declare [breakdown.aggregates.{u.column}] or "
                            '[breakdown] waive = "reason" (rule STAT-005)'
                        ),
                    )
                )
    return issues


def check_outcome_schema_columns(project_root: Path) -> list[LintIssue]:
    """Parse every sidecar `[outcomes]` condition via DuckDB against `[result_schema]` (#3619).

    Emits an ERROR LintIssue when an outcome `condition` references a column not declared in
    `[result_schema]` or has a DuckDB SQL syntax/binder error, and a WARNING LintIssue when an
    `adversarial_check` references an undeclared column or fails DuckDB parsing.
    """
    from bathos.sidecar import parse_sidecar
    from bathos.validate import _validate_sql_condition

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not sidecar.outcomes:
            continue
        dir_name = sidecar_path.parent.name
        for label, spec in sidecar.outcomes.items():
            for sql_field, expr in (
                ("condition", spec.condition),
                ("adversarial_check", spec.adversarial_check),
            ):
                if not expr or "${" in expr:
                    continue
                sql_err = _validate_sql_condition(expr, sidecar.result_schema)
                if sql_err is not None:
                    sev = IssueSeverity.ERROR if sql_field == "condition" else IssueSeverity.WARNING
                    issues.append(
                        LintIssue(
                            path=sidecar_path,
                            directory=dir_name,
                            issue="OUTCOME_UNDECLARED_COLUMN",
                            severity=sev,
                            detail=f"outcomes.{label}.{sql_field}: {sql_err}",
                        )
                    )
    return issues


_SQL_NORM_KEYWORDS = frozenset(
    {
        "AND",
        "OR",
        "NOT",
        "IS",
        "NULL",
        "TRUE",
        "FALSE",
        "COALESCE",
        "IN",
        "BETWEEN",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "LIKE",
        "ILIKE",
    }
)
_SQL_TAUTOLOGY_RE = re.compile(r"^(?:true|1\s*==?\s*1|0\s*==?\s*0)$", re.IGNORECASE)
_NON_PASS_OUTCOME_LABELS = frozenset(
    {
        "invalid",
        "fail",
        "failed",
        "marginal",
        "error",
        "unknown",
        "rejected",
        "falsified",
        "no_go",
        "no-go",
    }
)
_NON_PASS_OUTCOME_SUFFIXES = ("_invalid", "_fail", "_failed", "_rejected")
_MAX_NULL_ABLATION_WITNESS_PROBES = 128


def _unwrap_sql_parens(expr: str) -> str:
    """Strip balanced outer parentheses from a SQL expression, respecting quoted literals."""
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        in_single = False
        in_double = False
        balanced = True
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if in_single:
                if ch == "'":
                    if i + 1 < n and s[i + 1] == "'":
                        i += 2
                        continue
                    in_single = False
                i += 1
                continue
            if in_double:
                if ch == '"':
                    if i + 1 < n and s[i + 1] == '"':
                        i += 2
                        continue
                    in_double = False
                i += 1
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < n - 1:
                    balanced = False
                    break
            i += 1
        if balanced and depth == 0 and not in_single and not in_double:
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_sql_call_args(inner: str) -> list[str]:
    """Split top-level comma-separated SQL function arguments outside parens/quotes."""
    args: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    start = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                if i + 1 < n and inner[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            args.append(inner[start:i].strip())
            start = i + 1
        i += 1
    args.append(inner[start:].strip())
    return args


def _has_top_level_boolean_connective(expr: str) -> bool:
    """Return True if `expr` has a top-level AND/OR keyword outside parens and quotes."""
    depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                if i + 1 < n and expr[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            prev_ok = i == 0 or not (expr[i - 1].isalnum() or expr[i - 1] == "_")
            if prev_ok and re.match(r"(?:AND|OR)(?![A-Za-z0-9_])", expr[i:], re.IGNORECASE):
                return True
        i += 1
    return False


def _strip_leading_not(expr: str) -> str | None:
    """If `expr` is a whole-expression unary `NOT <operand>`, return `<operand>`, else None."""
    s = _unwrap_sql_parens(expr)
    m = re.match(r"^NOT(?=(?:\s|\())", s, re.IGNORECASE)
    if not m:
        return None
    rest = s[m.end() :].strip()
    if not rest or _has_top_level_boolean_connective(rest):
        return None
    return rest


def _extract_sql_call(expr: str, func_name: str) -> list[str] | None:
    """If `expr` is `<func_name>(arg1, arg2, ...)`, return the top-level arg list, else None."""
    s = _unwrap_sql_parens(expr)
    m = re.match(rf"^{re.escape(func_name)}\s*\(", s, re.IGNORECASE)
    if not m or not s.endswith(")"):
        return None
    open_idx = m.end() - 1
    depth = 0
    in_single = False
    in_double = False
    i = open_idx
    n = len(s)
    while i < n:
        ch = s[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                if i + 1 < n and s[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                if i != n - 1:
                    return None
                return _split_sql_call_args(s[open_idx + 1 : i])
        i += 1
    return None


def _normalize_sql_expr(expr: str) -> str:
    """Canonicalize SQL whitespace, outer parens, keyword casing, and `==`/`<>` aliases."""
    s = _unwrap_sql_parens(expr)
    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if s[j] == "'":
                    if j + 1 < n and s[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(s[i:j])
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if s[j] == '"':
                    if j + 1 < n and s[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(s[i:j])
            i = j
            continue
        two = s[i : i + 2]
        if two in ("<=", ">=", "!=", "<>", "==", "::"):
            if two == "==":
                tokens.append("=")
            elif two == "<>":
                tokens.append("!=")
            else:
                tokens.append(two)
            i += 2
            continue
        if ch in "(),=<>+-*/.":
            tokens.append(ch)
            i += 1
            continue
        j = i
        while j < n and (s[j].isalnum() or s[j] == "_"):
            j += 1
        if j == i:
            tokens.append(ch)
            i += 1
            continue
        word = s[i:j]
        upper = word.upper()
        tokens.append(upper if upper in _SQL_NORM_KEYWORDS else word)
        i = j
    return " ".join(tokens)


def _is_sql_tautology(expr: str) -> bool:
    """Return True for unconditional catch-all SQL conditions (`true`, `1 = 1`, `1 == 1`, `0 = 0`)."""
    return bool(_SQL_TAUTOLOGY_RE.match(_unwrap_sql_parens(expr)))


def _is_safe_derived_negation(valid_cond: str, invalid_cond: str) -> bool:
    """Return True if `invalid_cond` is a DuckDB 3VL-safe negation of `valid_cond`.

    Accepts:
      - `NOT COALESCE(<valid_cond>, FALSE)`
      - `COALESCE(NOT (<valid_cond>), TRUE)` (or `COALESCE(NOT <valid_cond>, TRUE)`)
    """
    norm_valid = _normalize_sql_expr(valid_cond)
    if not norm_valid:
        return False

    # Form 1: NOT COALESCE(<valid_cond>, FALSE)
    neg_body = _strip_leading_not(invalid_cond)
    if neg_body is not None:
        args = _extract_sql_call(neg_body, "COALESCE")
        if (
            args is not None
            and len(args) == 2
            and _normalize_sql_expr(args[1]) == "FALSE"
            and _normalize_sql_expr(args[0]) == norm_valid
        ):
            return True

    # Form 2: COALESCE(NOT (<valid_cond>), TRUE)
    args = _extract_sql_call(invalid_cond, "COALESCE")
    if args is not None and len(args) == 2 and _normalize_sql_expr(args[1]) == "TRUE":
        inner_neg = _strip_leading_not(args[0])
        if inner_neg is not None and _normalize_sql_expr(inner_neg) == norm_valid:
            return True

    return False


def _matching_valid_invalid_pairs(
    outcomes: dict[str, Any],
) -> list[tuple[str, int, str, int]]:
    """Return `(valid_label, valid_idx, invalid_label, invalid_idx)` pairs in declaration order."""
    labels = list(outcomes.keys())
    idx_by_label = {lbl: idx for idx, lbl in enumerate(labels)}
    pairs: list[tuple[str, int, str, int]] = []
    for inv_idx, inv_label in enumerate(labels):
        if inv_label == "invalid":
            val_label = "valid"
        elif inv_label.endswith("_invalid") and len(inv_label) > len("_invalid"):
            val_label = f"{inv_label[: -len('_invalid')]}_valid"
        else:
            continue
        if val_label in idx_by_label:
            pairs.append((val_label, idx_by_label[val_label], inv_label, inv_idx))
    return pairs


def check_outcome_derived_negation(project_root: Path) -> list[LintIssue]:
    """Enforce DuckDB 3VL-safe derived negation on paired `valid`/`_invalid` outcomes (#3989).

    When a sidecar defines `valid` (or `<prefix>_valid`) alongside `invalid` (or
    `<prefix>_invalid`), refuses `_invalid` unless it is either:
      (a) an unconditional residual catch-all (`is_residual = true`, e.g. `condition = "true"`)
          placed after `valid`, OR
      (b) `NOT COALESCE(<valid_condition>, FALSE)` or `COALESCE(NOT (<valid_condition>), TRUE)`.

    Actively refuses bare `NOT (<valid_condition>)` because in DuckDB SQL `NOT (NULL)` evaluates
    to `NULL` (falsy), causing absent fields to fall through to `"unknown"` instead of failing
    closed. Skips unfilled `${...}` scaffold placeholders.
    """
    from bathos.sidecar import parse_sidecar

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not sidecar.outcomes:
            continue

        dir_name = sidecar_path.parent.name
        for valid_label, valid_idx, invalid_label, invalid_idx in _matching_valid_invalid_pairs(
            sidecar.outcomes
        ):
            valid_spec = sidecar.outcomes[valid_label]
            invalid_spec = sidecar.outcomes[invalid_label]
            valid_cond = (valid_spec.condition or "").strip()
            invalid_cond = (invalid_spec.condition or "").strip()
            if not valid_cond or not invalid_cond or "${" in valid_cond or "${" in invalid_cond:
                continue

            if _is_safe_derived_negation(valid_cond, invalid_cond):
                continue

            if (
                invalid_spec.is_residual
                and invalid_idx > valid_idx
                and _is_sql_tautology(invalid_cond)
            ):
                continue

            if _strip_leading_not(invalid_cond) is not None:
                detail = (
                    f"outcomes.{invalid_label}.condition uses DuckDB 3VL-unsafe negation "
                    f"({invalid_cond!r}): in DuckDB SQL, NOT (NULL) evaluates to NULL (falsy) "
                    "so absent fields fall through to 'unknown' instead of failing closed; "
                    f"use NOT COALESCE({valid_cond}, FALSE), "
                    f"COALESCE(NOT ({valid_cond}), TRUE), or a residual catch-all "
                    f'(condition = "true", is_residual = true) placed after {valid_label!r}'
                )
            elif (
                invalid_spec.is_residual
                and _is_sql_tautology(invalid_cond)
                and invalid_idx < valid_idx
            ):
                detail = (
                    f"outcomes.{invalid_label} is a residual catch-all placed before "
                    f"outcomes.{valid_label}; move {invalid_label!r} after {valid_label!r} "
                    "or use NOT COALESCE(<valid>, FALSE)"
                )
            else:
                detail = (
                    f"outcomes.{invalid_label} paired with outcomes.{valid_label} must be either "
                    f'a residual catch-all (condition = "true", is_residual = true) placed after '
                    f"{valid_label!r}, or a 3VL-safe negation NOT COALESCE({valid_cond}, FALSE) / "
                    f"COALESCE(NOT ({valid_cond}), TRUE)"
                )

            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=dir_name,
                    issue="OUTCOME_DERIVED_NEGATION",
                    severity=IssueSeverity.ERROR,
                    detail=detail,
                )
            )
    return issues


def _is_pass_direction_outcome(sidecar: Any, label: str, spec: Any) -> bool:
    """Return True if `label` is a pass-direction outcome for NULL fail-closed analysis."""
    from bathos.sidecar import RESERVED_OUTCOME_LABELS

    if spec.is_residual:
        return False
    low = label.lower()
    if low in _NON_PASS_OUTCOME_LABELS or low.endswith(_NON_PASS_OUTCOME_SUFFIXES):
        return False
    if label in RESERVED_OUTCOME_LABELS:
        return False
    controls = getattr(sidecar, "controls", None)
    return not (controls is not None and label in (controls.negative_outcome or ()))


def _non_null_default_for_type(field_type: str) -> Any:
    return {
        "int": 1,
        "float": 1.0,
        "bool": True,
        "str": "ok",
        "dict": {},
        "list": [],
    }.get(field_type, "ok")


def _delete_dotted(target: dict[str, Any], dotted_key: str) -> None:
    parts = dotted_key.split(".")
    cur: Any = target
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return
        cur = cur[part]
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)


def _copy_nested_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, dict):
            out[k] = _copy_nested_row(v)
        elif isinstance(v, list):
            out[k] = list(v)
        else:
            out[k] = v
    return out


def _preferred_value_from_constraint(
    field_type: str,
    col: str,
    parsed_conj: Any,
    str_literals: set[str],
) -> Any:
    """Pick a single constraint-guided non-NULL value likely to satisfy `parsed_conj`."""
    if parsed_conj is not None:
        if field_type == "bool":
            eqs = parsed_conj.eq.get(col, set())
            for kind, val in eqs:
                if kind == "eq" and isinstance(val, bool):
                    return val
                if kind == "neq" and isinstance(val, bool):
                    return not val
            return True
        if field_type == "str":
            eqs = parsed_conj.eq.get(col, set())
            for kind, val in eqs:
                if kind == "eq" and isinstance(val, str):
                    return val
            neqs = {val for kind, val in eqs if kind == "neq" and isinstance(val, str)}
            for cand in [*sorted(str_literals), "ok", "__other__"]:
                if cand not in neqs:
                    return cand
            return "ok"
        if field_type in ("int", "float"):
            nc = parsed_conj.num.get(col)
            if nc is not None and not nc.is_empty():
                if nc.lo is not None and nc.hi is not None:
                    val_f = (nc.lo + nc.hi) / 2.0
                    if field_type == "int":
                        lo_i = math.ceil(nc.lo) if nc.lo_inc else math.floor(nc.lo) + 1
                        hi_i = math.floor(nc.hi) if nc.hi_inc else math.ceil(nc.hi) - 1
                        if lo_i <= hi_i:
                            for cand_i in (lo_i, (lo_i + hi_i) // 2, hi_i):
                                if float(cand_i) not in nc.neq:
                                    return cand_i
                    elif val_f not in nc.neq:
                        return val_f
                elif nc.lo is not None:
                    if field_type == "int":
                        cand_i = math.ceil(nc.lo) if nc.lo_inc else math.floor(nc.lo) + 1
                        while float(cand_i) in nc.neq:
                            cand_i += 1
                        return cand_i
                    cand_f = nc.lo if nc.lo_inc else nc.lo + max(1.0, abs(nc.lo) * 0.1)
                    if cand_f in nc.neq:
                        cand_f += 1.0
                    return cand_f
                elif nc.hi is not None:
                    if field_type == "int":
                        cand_i = math.floor(nc.hi) if nc.hi_inc else math.ceil(nc.hi) - 1
                        while float(cand_i) in nc.neq:
                            cand_i -= 1
                        return cand_i
                    cand_f = nc.hi if nc.hi_inc else nc.hi - max(1.0, abs(nc.hi) * 0.1)
                    if cand_f in nc.neq:
                        cand_f -= 1.0
                    return cand_f
    return _non_null_default_for_type(field_type)


def _find_satisfying_witness_row(
    condition: str,
    ref_cols: list[str],
    leaf_types: dict[str, str],
    result_schema: dict[str, Any],
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, Any], bool]:
    """Find a non-NULL row satisfying `condition`, or return `(default_row, False)`."""
    import itertools

    from bathos.sidecar import _condition_value
    from bathos.validate import (
        _assign_dotted,
        _extract_condition_literals,
        _parse_conjunction,
    )

    per_field_nums, global_nums, str_literals, _ = _extract_condition_literals(
        [condition], leaf_types
    )
    parsed_conj = _parse_conjunction(condition)

    base_row: dict[str, Any] = {}
    for col, ftype in leaf_types.items():
        _assign_dotted(
            base_row,
            col,
            _preferred_value_from_constraint(ftype, col, parsed_conj, str_literals),
        )

    try:
        if bool(_condition_value(condition, base_row, con=con, result_schema=result_schema)):
            return base_row, True
    except Exception:
        return base_row, False

    # Build compact non-NULL candidate sets per referenced column
    candidates: dict[str, list[Any]] = {}
    for col in ref_cols:
        ftype = leaf_types[col]
        pref = _preferred_value_from_constraint(ftype, col, parsed_conj, str_literals)
        if ftype == "bool":
            cands: list[Any] = [pref, not pref]
        elif ftype == "str":
            cands = list(dict.fromkeys([pref, *sorted(str_literals)[:3], "ok", ""]))[:5]
        elif ftype == "int":
            nums = per_field_nums.get(col) or global_nums
            extra: list[int] = [pref] if parsed_conj is not None else []
            for c in sorted(nums)[:3]:
                extra.extend([math.floor(c), math.ceil(c) + 1, math.floor(c) - 1])
            extra.extend([1, 2, 0, 3, -1])
            cands = list(dict.fromkeys(extra))[:7]
        elif ftype == "float":
            nums = per_field_nums.get(col) or global_nums
            extra_f: list[float] = [pref] if parsed_conj is not None else []
            for c in sorted(nums)[:3]:
                eps = max(1e-3, abs(c) * 1e-3)
                extra_f.extend([float(c), float(c) + eps, float(c) - eps])
            extra_f.extend([1.0, 2.0, 0.0, 0.5, -1.0])
            cands = list(dict.fromkeys(extra_f))[:7]
        else:
            cands = [pref]
        candidates[col] = cands

    # Try bounded Cartesian product when small, else coordinate & relational sweeps
    total = 1
    for col in ref_cols:
        total *= max(len(candidates[col]), 1)

    probes: list[dict[str, Any]] = []
    if total <= _MAX_NULL_ABLATION_WITNESS_PROBES:
        for combo in itertools.product(*(candidates[c] for c in ref_cols)):
            probes.append(dict(zip(ref_cols, combo, strict=True)))
    else:
        seen: set[tuple[tuple[str, str], ...]] = set()

        def _add_probe(vals: list[Any]) -> None:
            key = tuple((type(v).__name__, repr(v)) for v in vals)
            if key not in seen and len(probes) < _MAX_NULL_ABLATION_WITNESS_PROBES:
                seen.add(key)
                probes.append(dict(zip(ref_cols, vals, strict=True)))

        anchors = [candidates[c][0] for c in ref_cols]
        for idx, col in enumerate(ref_cols):
            for val in candidates[col]:
                row_vals = list(anchors)
                row_vals[idx] = val
                _add_probe(row_vals)
        max_len = max(len(candidates[c]) for c in ref_cols)
        for k in range(max_len):
            _add_probe([candidates[c][min(k, len(candidates[c]) - 1)] for c in ref_cols])
        # Increasing / decreasing ordinal assignments for relational predicates (e.g. a < b < c)
        inc_vals = [
            (
                idx + 1
                if leaf_types[c] == "int"
                else float(idx + 1)
                if leaf_types[c] == "float"
                else candidates[c][0]
            )
            for idx, c in enumerate(ref_cols)
        ]
        dec_vals = [
            (
                len(ref_cols) - idx
                if leaf_types[c] == "int"
                else float(len(ref_cols) - idx)
                if leaf_types[c] == "float"
                else candidates[c][0]
            )
            for idx, c in enumerate(ref_cols)
        ]
        _add_probe(inc_vals)
        _add_probe(dec_vals)

    for assignment in probes:
        probe = _copy_nested_row(base_row)
        for col, val in assignment.items():
            _assign_dotted(probe, col, val)
        try:
            if bool(_condition_value(condition, probe, con=con, result_schema=result_schema)):
                return probe, True
        except Exception:
            continue

    return base_row, False


def check_outcome_fail_closed_nulls(project_root: Path) -> list[LintIssue]:
    """Dry-run `[outcomes]` via DuckDB with schema columns bound to `NULL::<type>` (#3989).

    Tests both:
      1. All-NULL dry-run (every `[result_schema]` column bound to `NULL::<type>`).
      2. Single-column NULL ablation on every column referenced in pass-direction outcomes.

    Verifies:
      - No pass-direction outcome evaluates truthy when any referenced column is NULL
        (`OUTCOME_NULL_PASS_FAIL_OPEN`, ERROR).
      - When an `_invalid` or `is_residual = true` branch exists, the all-NULL and ablated-field
        rows are caught instead of falling through to `'unknown'`
        (`OUTCOME_NULL_FALLTHROUGH_UNKNOWN`, ERROR when an `_invalid` branch is declared,
        WARNING for legacy non-`_invalid` residual branches).

    Skips unfilled `${...}` scaffold placeholders and conditions with SQL/binder errors
    (reported by `check_outcome_schema_columns`).
    """
    from bathos.sidecar import _condition_value, parse_sidecar
    from bathos.validate import _flatten_schema_types, _strip_sql_string_literals

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not sidecar.outcomes or not sidecar.result_schema:
            continue

        conditions = [
            (label, (spec.condition or "").strip(), spec)
            for label, spec in sidecar.outcomes.items()
            if (spec.condition or "").strip()
        ]
        if not conditions or any("${" in cond for _, cond, _ in conditions):
            continue

        leaf_types = _flatten_schema_types(sidecar.result_schema)
        if not leaf_types:
            continue

        dir_name = sidecar_path.parent.name
        pass_labels = {
            label
            for label, _, spec in conditions
            if _is_pass_direction_outcome(sidecar, label, spec)
        }
        has_invalid_branch = any(
            label == "invalid" or label.endswith("_invalid") for label, _, _ in conditions
        )
        has_residual_branch = any(spec.is_residual for _, _, spec in conditions)
        expect_catch = has_invalid_branch or has_residual_branch

        con = duckdb.connect(":memory:")
        try:
            # 1. All-NULL dry-run
            fail_open_triggers: dict[str, list[str]] = {}
            all_null_matched: str | None = None
            sql_broken = False
            for label, cond, _ in conditions:
                try:
                    val = _condition_value(cond, {}, con=con, result_schema=sidecar.result_schema)
                except Exception:
                    sql_broken = True
                    break
                if bool(val):
                    if all_null_matched is None:
                        all_null_matched = label
                    if label in pass_labels:
                        fail_open_triggers.setdefault(label, []).append("all-NULL")

            if sql_broken:
                continue

            all_null_fell_through = expect_catch and all_null_matched is None

            # 2. Single-column NULL ablation on columns referenced by pass-direction outcomes
            leaf_keys = set(leaf_types)
            ablated_fallthrough_cols: list[str] = []
            for label, cond, _ in conditions:
                if label not in pass_labels:
                    continue
                ref_cols = sorted(columns_referenced(_strip_sql_string_literals(cond), leaf_keys))
                if not ref_cols:
                    continue
                witness, _ = _find_satisfying_witness_row(
                    cond, ref_cols, leaf_types, sidecar.result_schema, con
                )
                for col in ref_cols:
                    ablated = _copy_nested_row(witness)
                    _delete_dotted(ablated, col)
                    try:
                        pass_val = _condition_value(
                            cond, ablated, con=con, result_schema=sidecar.result_schema
                        )
                    except Exception:
                        continue
                    if bool(pass_val):
                        triggers = fail_open_triggers.setdefault(label, [])
                        tag = f"{col}=NULL"
                        if tag not in triggers:
                            triggers.append(tag)
                    elif expect_catch:
                        matched_any = False
                        eval_err = False
                        for _, o_cond, _ in conditions:
                            try:
                                if bool(
                                    _condition_value(
                                        o_cond,
                                        ablated,
                                        con=con,
                                        result_schema=sidecar.result_schema,
                                    )
                                ):
                                    matched_any = True
                                    break
                            except Exception:
                                eval_err = True
                                break
                        if not eval_err and not matched_any and col not in ablated_fallthrough_cols:
                            ablated_fallthrough_cols.append(col)
        finally:
            con.close()

        for pass_label, triggers in fail_open_triggers.items():
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=dir_name,
                    issue="OUTCOME_NULL_PASS_FAIL_OPEN",
                    severity=IssueSeverity.ERROR,
                    detail=(
                        f"outcomes.{pass_label} evaluated truthy when absent schema field(s) "
                        f"bound to NULL ({', '.join(triggers)}); pass-direction outcomes must "
                        "fail closed on NULL"
                    ),
                )
            )

        if all_null_fell_through or ablated_fallthrough_cols:
            reasons: list[str] = []
            if all_null_fell_through:
                reasons.append("all-NULL row")
            if ablated_fallthrough_cols:
                reasons.append(
                    f"single-column NULL ablation ({', '.join(ablated_fallthrough_cols)})"
                )
            sev = IssueSeverity.ERROR if has_invalid_branch else IssueSeverity.WARNING
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=dir_name,
                    issue="OUTCOME_NULL_FALLTHROUGH_UNKNOWN",
                    severity=sev,
                    detail=(
                        f"DuckDB NULL dry-run fell through to 'unknown' on {' and '.join(reasons)} "
                        "despite declared _invalid/residual branch; use NOT COALESCE(<valid>, FALSE) "
                        'or an unconditional residual catch-all (condition = "true", is_residual = true)'
                    ),
                )
            )

    return issues


def _planned_counter_target_columns(
    leaf_types: dict[str, str], planned_cols: list[str]
) -> list[str]:
    """Identify schema columns (always including `units_checked`) that track `planned_*` counts."""
    target_leaves: set[str] = {"units_checked"}
    for pcol in planned_cols:
        leaf = pcol.rsplit(".", 1)[-1]
        stem = leaf.removeprefix("planned_")
        for suffix in ("_min", "_max", "_count"):
            if stem.endswith(suffix) and len(stem) > len(suffix):
                stem = stem[: -len(suffix)]
                break
        if stem:
            target_leaves.update(
                {
                    f"{stem}_checked",
                    f"actual_{stem}",
                    f"observed_{stem}",
                    f"n_{stem}",
                    stem,
                }
            )

    targets: list[str] = []
    for col in sorted(leaf_types):
        leaf = col.rsplit(".", 1)[-1]
        if leaf.startswith("planned_"):
            continue
        if leaf in target_leaves:
            targets.append(col)
    if "units_checked" not in targets and not any(c.endswith(".units_checked") for c in targets):
        targets.append("units_checked")
    return targets


_ARITH_STOP_KW_RE = re.compile(
    r"^(?:AND|OR|THEN|ELSE|END|WHEN|WHERE)(?![A-Za-z0-9_])", re.IGNORECASE
)
_ARITH_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_ARITH_NON_COL_KW = frozenset({"AND", "OR", "NOT", "TRUE", "FALSE", "NULL"})


def _has_adjacent_column_arithmetic(expr: str, pos: int, *, side: str) -> bool:
    """Return True if an integer literal at `pos` is part of arithmetic with a column identifier.

    Exempts column-derived expressions like `units_checked == 2 * planned_units` or
    `planned_units - 2 <= units_checked`, while keeping pure constant literals like
    `units_checked == 72` or `units_checked == 36 * 2` flagged.
    """
    if side == "after":
        tail = expr[pos:]
        if not re.match(r"^\s*[+\-*/%]", tail):
            return False
        depth = 0
        i = 0
        n = len(tail)
        while i < n:
            ch = tail[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if ch in ",;=!<>":
                    break
                prev_ok = i == 0 or not (tail[i - 1].isalnum() or tail[i - 1] == "_")
                if prev_ok and _ARITH_STOP_KW_RE.match(tail[i:]):
                    break
            i += 1
        arith_slice = tail[:i]
    else:
        head = expr[:pos]
        if not re.search(r"[+\-*/%]\s*$", head):
            return False
        depth = 0
        i = len(head) - 1
        while i >= 0:
            ch = head[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                if depth == 0:
                    i += 1
                    break
                depth -= 1
            elif depth == 0:
                if ch in ",;=!<>":
                    i += 1
                    break
                if ch.isalnum() or ch == "_":
                    j = i
                    while j >= 0 and (head[j].isalnum() or head[j] == "_"):
                        j -= 1
                    word = head[j + 1 : i + 1]
                    if _ARITH_STOP_KW_RE.match(word):
                        i += 1
                        break
                    i = j + 1
            i -= 1
        arith_slice = head[max(0, i) :]

    return any(
        m.group(1).upper() not in _ARITH_NON_COL_KW for m in _ARITH_IDENT_RE.finditer(arith_slice)
    )


def _find_bare_plan_literal_comparisons(
    stripped_expr: str,
    target_cols: list[str],
    *,
    refs_planned: bool,
) -> list[str]:
    """Find bare integer literal comparisons against plan-tracked columns (e.g. `units_checked == 72`)."""
    hits: list[str] = []
    if not target_cols:
        return hits

    col_alt = "|".join(re.escape(c) for c in sorted(target_cols, key=len, reverse=True))
    left_re = re.compile(
        rf"(?<![A-Za-z0-9_.])({col_alt})\s*(==|=|!=|<>|<=|>=|<|>)\s*(\d+)(?![.\dA-Za-z_eE])"
    )
    right_re = re.compile(
        rf"(?<![.\dA-Za-z_eE])(\d+)\s*(==|=|!=|<>|<=|>=|<|>)\s*({col_alt})(?![A-Za-z0-9_.])"
    )
    between_re = re.compile(
        rf"(?<![A-Za-z0-9_.])({col_alt})\s+(?:NOT\s+)?BETWEEN\s+([A-Za-z0-9_.]+)\s+AND\s+([A-Za-z0-9_.]+)",
        re.IGNORECASE,
    )
    in_re = re.compile(
        rf"(?<![A-Za-z0-9_.])({col_alt})\s+(?:NOT\s+)?IN\s*\(([^)]+)\)",
        re.IGNORECASE,
    )

    def _is_exempt_int(val: int, op: str, *, reversed_side: bool) -> bool:
        if val == 0:
            return True
        if val == 1 and refs_planned:
            if not reversed_side and op in (">=", "<"):
                return True
            if reversed_side and op in ("<=", ">"):
                return True
        return False

    for m in left_re.finditer(stripped_expr):
        op, num_s = m.group(2), m.group(3)
        if _has_adjacent_column_arithmetic(stripped_expr, m.end(3), side="after"):
            continue
        if not _is_exempt_int(int(num_s), op, reversed_side=False):
            hits.append(m.group(0).strip())

    for m in right_re.finditer(stripped_expr):
        num_s, op = m.group(1), m.group(2)
        if _has_adjacent_column_arithmetic(stripped_expr, m.start(1), side="before"):
            continue
        if not _is_exempt_int(int(num_s), op, reversed_side=True):
            hits.append(m.group(0).strip())

    for m in between_re.finditer(stripped_expr):
        lo_s, hi_s = m.group(2), m.group(3)
        lo_bare = (
            lo_s.isdigit()
            and int(lo_s) != 0
            and not _has_adjacent_column_arithmetic(stripped_expr, m.end(2), side="after")
        )
        hi_bare = (
            hi_s.isdigit()
            and int(hi_s) != 0
            and not _has_adjacent_column_arithmetic(stripped_expr, m.end(3), side="after")
        )
        if lo_bare or hi_bare:
            hits.append(m.group(0).strip())

    for m in in_re.finditer(stripped_expr):
        items = [part.strip() for part in m.group(2).split(",")]
        if any(item.isdigit() and int(item) != 0 for item in items):
            hits.append(m.group(0).strip())

    return list(dict.fromkeys(hits))


def check_outcome_plan_literals(project_root: Path) -> list[LintIssue]:
    """Flag bare integer literals on `units_checked` when `[result_schema]` declares `planned_*` (#3989).

    When a script emits `planned_*` columns (e.g. `planned_units`, `planned_units_min`,
    `planned_units_max` read from a planner-written `plan.json` bound via `inputs_sha256`),
    outcome conditions must reference those schema columns rather than hardcoding bare integer
    literals like `units_checked == 72`. Skips unfilled `${...}` scaffold placeholders.
    """
    from bathos.sidecar import parse_sidecar
    from bathos.validate import _flatten_schema_types, _strip_sql_string_literals

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not sidecar.outcomes or not sidecar.result_schema:
            continue

        leaf_types = _flatten_schema_types(sidecar.result_schema)
        planned_cols = sorted(
            col for col in leaf_types if col.rsplit(".", 1)[-1].startswith("planned_")
        )
        if not planned_cols:
            continue

        target_cols = _planned_counter_target_columns(leaf_types, planned_cols)
        dir_name = sidecar_path.parent.name
        planned_set = set(planned_cols)

        for label, spec in sidecar.outcomes.items():
            for sql_field, expr in (
                ("condition", spec.condition),
                ("adversarial_check", spec.adversarial_check),
            ):
                if not expr or "${" in expr:
                    continue
                stripped = _strip_sql_string_literals(expr)
                refs_planned = bool(columns_referenced(stripped, planned_set))
                hits = _find_bare_plan_literal_comparisons(
                    stripped, target_cols, refs_planned=refs_planned
                )
                if hits:
                    sev = IssueSeverity.ERROR if sql_field == "condition" else IssueSeverity.WARNING
                    issues.append(
                        LintIssue(
                            path=sidecar_path,
                            directory=dir_name,
                            issue="OUTCOME_PLAN_LITERAL",
                            severity=sev,
                            detail=(
                                f"outcomes.{label}.{sql_field} compares against bare integer "
                                f"literal(s) ({', '.join(hits)}) while [result_schema] declares "
                                f"planned column(s) ({', '.join(planned_cols)}); reference the "
                                "declared planned_* column instead of hardcoding a cell count"
                            ),
                        )
                    )
    return issues


def check_outputs_write_isolation(project_root: Path) -> list[LintIssue]:
    """Detect statically visible log/redirect paths inside declared `[outputs]` roots (#6870)."""
    from bathos.output_tiers.reference import path_in_declared_roots
    from bathos.sidecar import parse_sidecar
    from bathos.validate import validate_outputs_write_isolation

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []
    all_roots: list[tuple[Path, tuple[str, ...]]] = []

    bth_toml = project_root / ".bth.toml"
    project_slurm_log_dir: str | None = None
    if bth_toml.is_file():
        try:
            cfg = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
            slurm_cfg = cfg.get("slurm")
            if isinstance(slurm_cfg, dict) and isinstance(slurm_cfg.get("log_dir"), str):
                project_slurm_log_dir = slurm_cfg["log_dir"].strip() or None
        except Exception as exc:
            logger.debug("Could not read [slurm] log_dir from %s: %s", bth_toml, exc)

    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if sidecar.outputs is None or not sidecar.outputs.roots:
            continue
        dir_name = sidecar_path.parent.name
        all_roots.append((sidecar_path, sidecar.outputs.roots))
        for val_err in validate_outputs_write_isolation(sidecar, sidecar_path):
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=dir_name,
                    issue="OUTPUT_WRITE_ISOLATION",
                    severity=IssueSeverity.ERROR,
                    detail=f"[{val_err.field}] {val_err.message}",
                )
            )
        if project_slurm_log_dir:
            cand = (
                Path(project_slurm_log_dir)
                if Path(project_slurm_log_dir).is_absolute()
                else (project_root / project_slurm_log_dir)
            )
            matched = path_in_declared_roots(cand, sidecar.outputs.roots, project_root)
            if matched is not None:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory=dir_name,
                        issue="OUTPUT_WRITE_ISOLATION",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f".bth.toml [slurm].log_dir={project_slurm_log_dir!r} resolves inside "
                            f"declared [outputs] root {matched!r}"
                        ),
                    )
                )

    slurm_dir = scripts_dir / "slurm"
    if all_roots and slurm_dir.is_dir():
        sbatch_out_re = re.compile(
            r"^\s*#SBATCH\s+(?:--output|--error|-o|-e)(?:=|\s+)(\S+)", re.MULTILINE
        )
        for slurm_file in sorted(slurm_dir.glob("*.slurm")):
            try:
                text = slurm_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in sbatch_out_re.finditer(text):
                raw_target = m.group(1).strip().strip("\"'")
                if not raw_target:
                    continue
                cand = (
                    Path(raw_target)
                    if Path(raw_target).is_absolute()
                    else (project_root / raw_target)
                )
                for _sc_path, roots in all_roots:
                    matched = path_in_declared_roots(cand, roots, project_root)
                    if matched is not None:
                        issues.append(
                            LintIssue(
                                path=slurm_file,
                                directory="slurm",
                                issue="OUTPUT_WRITE_ISOLATION",
                                severity=IssueSeverity.ERROR,
                                detail=(
                                    f"#SBATCH log target {raw_target!r} resolves inside declared "
                                    f"[outputs] root {matched!r}"
                                ),
                            )
                        )
                        break
    return issues


def check_multiple_comparisons(project_root: Path, min_tests: int = 3) -> list[LintIssue]:
    """Flag sidecar outcome conditions OR-ing together >= min_tests apparent significance
    tests with no visible multiple-comparison correction (debt #1071 statistical corollary).

    Filesystem-only, static heuristic (Tier-1): a naive "any of N tests significant" union
    inflates the family-wise false-positive rate to roughly 1-(1-alpha)^N. This is exactly
    the shape of the incident that motivated this check -- a gate that ran 90 tests and
    initially fired on a single uncorrected p=0.0497. AND-joined comparisons are excluded:
    ANDing tests is conservative (every one must fire), not the anti-pattern; only OR-chains
    are flagged.

    A live runtime check over actually-recorded p-values (e.g. wiring
    bathos.stats_gates.holm_correction into a battery of real per-run results) is explicitly
    out of scope here -- nothing today persists per-run p-values anywhere queryable, so that
    would need new capture plumbing comparable in size to this debt's other pieces.

    Suppressed per-outcome by setting `multiple_comparisons_correction` to a non-empty value
    (e.g. "holm") once a real correction has actually been applied upstream to that outcome's
    underlying test battery.
    """
    from bathos.sidecar import parse_sidecar

    scripts_dir = project_root / "scripts"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []

    for dir_name in ["experiments", "benchmarks", "validation"]:
        dir_path = scripts_dir / dir_name
        if not dir_path.exists():
            continue

        for script in sorted(dir_path.iterdir()):
            if script.name.startswith(".") or script.name.startswith("_") or script.is_dir():
                continue
            if not (
                script.suffix == ".toml" and script.name.endswith(".bth.toml")
            ) or is_parity_or_discrepancy_toml(script):
                continue

            try:
                sidecar = parse_sidecar(script)
            except Exception:
                # Silently skip unparseable sidecars — other lint checks will catch them
                continue

            for label, spec in sidecar.outcomes.items():
                if spec.multiple_comparisons_correction:
                    continue

                segments = _OR_SPLIT_RE.split(spec.condition or "")
                test_count = sum(1 for seg in segments if _PVALUE_TERM_RE.search(seg))
                if test_count < min_tests:
                    continue

                issues.append(
                    LintIssue(
                        path=script,
                        directory=dir_name,
                        issue="UNCORRECTED_MULTIPLE_COMPARISONS",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"outcome '{label}' ORs together {test_count} apparent "
                            "significance tests with no visible multiple-comparison "
                            "correction — a naive 'any of N' union inflates the family-wise "
                            "false-positive rate to ~1-(1-alpha)^N; apply Holm-Bonferroni "
                            "(bathos.stats_gates.holm_correction) or set "
                            "multiple_comparisons_correction on this outcome"
                        ),
                    )
                )

    return issues


def check_residual_rates(catalog_dir: Path, threshold: float = 0.10) -> list[LintIssue]:
    """Check for high residual rates in campaigns.

    Joins campaign_runs + runs, groups by campaign_id, computes residual_count/total.
    Returns WARNING if rate > threshold.

    Args:
        catalog_dir: Path to catalog directory.
        threshold: Residual rate threshold (default 0.10 = 10%).

    Returns:
        List of LintIssue objects with severity WARNING.
    """

    if not catalog_readable(catalog_dir):
        return []

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        # Check if campaign_runs and runs tables exist
        try:
            rows = db.execute(
                """
                SELECT
                    COALESCE(cr.campaign_id, r.campaign_id, '') as campaign_id,
                    COUNT(*) as total,
                    SUM(CASE WHEN r.outcome_is_residual THEN 1 ELSE 0 END) as residual_count
                FROM runs r
                LEFT JOIN campaign_runs cr ON r.id = cr.run_id
                GROUP BY COALESCE(cr.campaign_id, r.campaign_id, '')
                HAVING total > 0
            """
            ).fetchall()
        except Exception:
            # Tables don't exist or query failed
            db.close()
            return []

        issues: list[LintIssue] = []
        for campaign_id, total, residual_count in rows:
            residual_count = residual_count or 0
            rate = residual_count / total if total > 0 else 0
            if rate > threshold:
                issues.append(
                    LintIssue(
                        path=catalog_dir / "bathos.db",
                        directory="catalog",
                        issue="high_residual_rate",
                        severity=IssueSeverity.WARNING,
                        detail=f"Campaign {campaign_id[:8]}: {residual_count}/{total} "
                        f"residual ({rate:.1%})",
                    )
                )

        db.close()
        return issues
    except Exception:
        return []


def check_bypass_trend(catalog_dir: Path) -> list[LintIssue]:
    """Check for increasing bypass rate trend week-over-week.

    Queries runs from last 4 weeks grouped by week.
    Returns WARNING if latest week bypass rate > previous week.

    Args:
        catalog_dir: Path to catalog directory.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    from datetime import UTC, datetime, timedelta

    if not catalog_readable(catalog_dir):
        return []

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        # Get last 4 weeks of data
        four_weeks_ago = datetime.now(UTC) - timedelta(weeks=4)

        try:
            rows = db.execute(
                """
                SELECT
                    DATE_TRUNC('week', timestamp) as week,
                    COUNT(*) as total,
                    SUM(CASE WHEN sidecar_mode = 'bypassed' THEN 1 ELSE 0 END) as bypassed_count
                FROM runs
                WHERE timestamp > ?
                GROUP BY week
                ORDER BY week DESC
                LIMIT 4
            """,
                [four_weeks_ago],
            ).fetchall()
        except Exception:
            db.close()
            return []

        if len(rows) < 2:
            db.close()
            return []

        # rows[0] is latest week, rows[1] is previous week
        latest_week, latest_total, latest_bypassed = rows[0]
        prev_week, prev_total, prev_bypassed = rows[1]

        latest_bypassed = latest_bypassed or 0
        prev_bypassed = prev_bypassed or 0

        latest_rate = latest_bypassed / latest_total if latest_total > 0 else 0
        prev_rate = prev_bypassed / prev_total if prev_total > 0 else 0

        issues: list[LintIssue] = []
        if latest_rate > prev_rate:
            issues.append(
                LintIssue(
                    path=catalog_dir / "bathos.db",
                    directory="catalog",
                    issue="increasing_bypass_trend",
                    severity=IssueSeverity.WARNING,
                    detail=f"Bypass rate increased: {prev_rate:.1%} "
                    f"(prev week) → {latest_rate:.1%} (latest week)",
                )
            )

        db.close()
        return issues
    except Exception:
        return []


def check_popper_adversarial(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory: warn for POPPER sidecars missing adversarial_check in all outcome branches.

    Scans scripts/experiments/**/*.bth.toml for sidecars with a [popper] block.
    Issues WARNING if none of the [outcomes.*] branches declare adversarial_check.

    Args:
        project_root: Path to project root.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    scripts_dir = project_root / "scripts" / "experiments"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(scripts_dir):
        try:
            data = tomllib.loads(sidecar_path.read_text())
        except Exception:
            continue

        # Only process sidecars with [experiment] + [popper] blocks
        if "experiment" not in data or "popper" not in data:
            continue

        outcomes = data.get("outcomes", {})
        has_adversarial = any(
            branch.get("adversarial_check")
            for branch in outcomes.values()
            if isinstance(branch, dict)
        )
        if not has_adversarial:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="experiments",
                    issue="popper_missing_adversarial_check",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        "POPPER sidecar has no adversarial_check in any [outcomes.*] branch — "
                        "add adversarial_check to at least one outcome for stronger validity"
                    ),
                )
            )

    return issues


def check_unfired_branches(catalog_dir: Path, min_runs: int = 5) -> list[LintIssue]:
    """Check for branches (command+sidecar_sha256) that always produce same outcome.

    Query runs grouped by (command, sidecar_sha256) where count >= min_runs.
    Returns WARNING if all runs have same outcome label.

    Args:
        catalog_dir: Path to catalog directory.
        min_runs: Minimum number of runs per branch (default 5).

    Returns:
        List of LintIssue objects with severity WARNING.
    """

    if not catalog_readable(catalog_dir):
        return []

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        try:
            rows = db.execute(
                """
                SELECT
                    command,
                    sidecar_sha256,
                    COUNT(*) as total,
                    COUNT(DISTINCT outcome) as outcome_count
                FROM runs
                WHERE outcome IS NOT NULL AND outcome != ''
                GROUP BY command, sidecar_sha256
                HAVING total >= ? AND outcome_count = 1
            """,
                [min_runs],
            ).fetchall()
        except Exception:
            db.close()
            return []

        issues: list[LintIssue] = []
        for command, sidecar_sha256, total, outcome_count in rows:
            issues.append(
                LintIssue(
                    path=catalog_dir / "bathos.db",
                    directory="catalog",
                    issue="single_outcome_branch_fired",
                    severity=IssueSeverity.WARNING,
                    detail=f"Branch fired consistently ({total} runs, "
                    f"1 outcome) — consider hypothesis validated: "
                    f"Script {command[:40]} (sidecar: {sidecar_sha256[:8]})",
                )
            )

        db.close()
        return issues
    except Exception:
        return []


def check_run_concentration(catalog_dir: Path, threshold: int = 20) -> list[LintIssue]:
    """Check for campaigns or scripts accumulating unvalidated runs past a soft cap (C3).

    Two aggregations over the runs table:
    - per campaign_id (COALESCE empty -> an '<uncampaigned>' bucket),
    - per script_sha256 (with a command label).
    Counts runs where outcome is unset/unknown/none. Emits one WARNING LintIssue per bucket
    whose unvalidated count is strictly greater than threshold — silent accumulation of
    unvalidated work is a forced-checkpoint signal, not a hard failure.

    Args:
        catalog_dir: Path to catalog directory.
        threshold: Unvalidated-run count threshold (default 20; strict `>`).

    Returns:
        List of LintIssue objects with severity WARNING.
    """

    if not catalog_readable(catalog_dir):
        return []

    unvalidated = "(outcome IS NULL OR trim(outcome) IN ('', 'unknown', 'none'))"

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        issues: list[LintIssue] = []

        try:
            campaign_rows = db.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(campaign_id, ''), '<uncampaigned>') AS bucket,
                    COUNT(*) FILTER (WHERE {unvalidated}) AS noout,
                    COUNT(*) AS total
                FROM runs
                GROUP BY 1
                HAVING COUNT(*) FILTER (WHERE {unvalidated}) > ?
                ORDER BY 2 DESC
                """,
                [threshold],
            ).fetchall()
        except Exception:
            db.close()
            return []

        for bucket, noout, total in campaign_rows:
            issues.append(
                LintIssue(
                    path=catalog_dir / "bathos.db",
                    directory="catalog",
                    issue="run-concentration",
                    severity=IssueSeverity.WARNING,
                    detail=f"{bucket}: {noout}/{total} unvalidated",
                )
            )

        try:
            script_rows = db.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(script_sha256, ''), '<no-script-hash>') AS bucket,
                    any_value(command) AS cmd,
                    COUNT(*) FILTER (WHERE {unvalidated}) AS noout,
                    COUNT(*) AS total
                FROM runs
                GROUP BY 1
                HAVING COUNT(*) FILTER (WHERE {unvalidated}) > ?
                ORDER BY 3 DESC
                """,
                [threshold],
            ).fetchall()
        except Exception:
            db.close()
            return issues

        for bucket, cmd, noout, total in script_rows:
            label = bucket[:16] if bucket != "<no-script-hash>" else bucket
            cmd_label = (cmd or "")[:48]
            issues.append(
                LintIssue(
                    path=catalog_dir / "bathos.db",
                    directory="catalog",
                    issue="run-concentration",
                    severity=IssueSeverity.WARNING,
                    detail=f"{label} ({cmd_label}): {noout}/{total} unvalidated",
                )
            )

        db.close()
        return issues
    except Exception:
        return []


#: Tautological conjuncts that make an adversarial_check *look* stronger while adding nothing.
#: Spec Item 6 heuristic (a). `\btrue\b` is matched only as a bare conjunct so a legitimate
#: `flag = true` comparison is not swept up.
_TAUTOLOGY_RES = (
    re.compile(r"\b1\s*=\s*1\b"),
    re.compile(r"(?:^|\b(?:and|or)\b)\s*true\s*(?:$|\b(?:and|or)\b)", re.IGNORECASE),
    re.compile(r"\b(\w+)\s*=\s*\1\b", re.IGNORECASE),  # col = col
)


# Which declared result_schema columns a SQL fragment mentions: a word-boundary search against
# the declared schema, not a SQL parse. One implementation, shared with `uncovered_aggregates`.
_columns_referenced = columns_referenced


def check_adversarial_checks(project_root: Path) -> list[LintIssue]:
    """Tier-2: quality checks on `adversarial_check`, per spec Item 6 (a)/(b).

    Three findings, all WARNING:

    - `missing_adversarial_check` — absent from an `[outcomes.pass]` block.
    - `adversarial_check_tautology` — heuristic (a): contains a conjunct that is always true,
      so the check adds no strength.
    - `adversarial_check_same_column` — heuristic (b): every column it references also appears
      in `condition`. Tightening a threshold on the same variable is weak; a genuine adversarial
      check "would flip the outcome if the hypothesis were wrong", which typically needs a
      *different* observed variable.

    (b) is the one that catches the degenerate `condition = "metric < 5.0"` /
    `adversarial_check = "metric >= 5.0"` shape: as a conjunct that is a contradiction, so it
    would fire on every single pass.

    **This is a syntactic proxy and nothing more.** Full logical implication is undecidable in
    SQL, so a determined author can still satisfy every check here with a vacuous condition. A
    clean lint is not evidence the check strengthens the claim; only a human reading it is.

    Args:
        project_root: Root directory of the project.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    issues: list[LintIssue] = []

    # Find all .bth.toml files in the project
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            with open(sidecar_path, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            # Skip files that can't be parsed
            continue

        known_columns = list((data.get("result_schema") or {}).keys())
        outcomes = data.get("outcomes", {})
        for label, outcome in outcomes.items():
            if not isinstance(outcome, dict):
                continue

            check = outcome.get("adversarial_check")
            if label == "pass" and not check:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="missing_adversarial_check",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"outcomes.{label} missing adversarial_check — "
                            "add a condition designed to falsify the hypothesis "
                            "(syntactic proxy only; verify it actually strengthens the claim)"
                        ),
                    )
                )
            if not check or not isinstance(check, str):
                continue

            # (a) tautological conjuncts
            if any(rx.search(check) for rx in _TAUTOLOGY_RES):
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="adversarial_check_tautology",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"outcomes.{label}.adversarial_check contains an always-true "
                            f"conjunct ({check!r}) — it cannot strengthen the outcome"
                        ),
                    )
                )

            # (b) distinct-column preference
            condition = outcome.get("condition")
            if known_columns and isinstance(condition, str):
                check_cols = _columns_referenced(check, known_columns)
                cond_cols = _columns_referenced(condition, known_columns)
                if check_cols and not (check_cols - cond_cols):
                    issues.append(
                        LintIssue(
                            path=sidecar_path,
                            directory="sidecar",
                            issue="adversarial_check_same_column",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"outcomes.{label}.adversarial_check references only column(s) "
                                f"already in condition ({', '.join(sorted(check_cols))}) — "
                                "tightening the same variable is weak, and a check that simply "
                                "negates condition is a contradiction that would fire on every "
                                f"{label}. Reference a different observed variable."
                            ),
                        )
                    )

    return issues


def check_threshold_basis(project_root: Path) -> list[LintIssue]:
    """Tier-2: Warn when numeric thresholds lack justification.

    Scans all .bth.toml files in the project. For each numeric literal found in:
    - outcome.condition (experiment, validation, debug sidecars)
    - benchmark.regression_threshold (if set and non-zero)

    Returns WARNING if numeric found AND corresponding justification field is empty.

    Consistent with check_adversarial_checks: both scan via iter_project_sidecars,
    which excludes nested git boundaries (submodules, worktrees) and dependency/
    cache directories such as .venv.

    Args:
        project_root: Root directory of the project.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    issues: list[LintIssue] = []

    # Find all .bth.toml files in the project
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            with open(sidecar_path, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            # Skip files that can't be parsed (consistent with check_adversarial_checks)
            continue

        # Check outcome conditions for numeric literals
        outcomes = data.get("outcomes", {})
        for label, outcome in outcomes.items():
            condition = outcome.get("condition", "")
            source = outcome.get("source", "")

            # Check if condition contains numeric literal
            if condition and _NUMERIC_LITERAL_RE.search(condition) and not source:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="unjustified_threshold",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"outcomes.{label}.condition contains numeric literal without justification — "
                            "add source = 'explanation' field to document the threshold basis"
                        ),
                    )
                )

        # Check benchmark regression_threshold
        benchmark = data.get("benchmark", {})
        if benchmark:
            regression_threshold = benchmark.get("regression_threshold", 0.0)
            regression_threshold_basis = benchmark.get("regression_threshold_basis", "")

            # Warn if threshold is set (non-zero) but has no basis
            if regression_threshold > 0 and not regression_threshold_basis:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="unjustified_threshold",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"[benchmark] regression_threshold = {regression_threshold} "
                            "without justification — add regression_threshold_basis field to document the threshold basis"
                        ),
                    )
                )

    return issues


def check_epistemic_sidecars(project_root: Path) -> list[LintIssue]:
    """Tier-1/Tier-2 lint for the epistemic-class contract (spec §3.1, §3.2 source grammar).

    - ERROR: a declared `stage_name` that is not canonical (a typo fails closed as confirmatory).
    - WARNING: `exploration`/`calibration` declared without its `[observe]`/`[calibrate]` block.
      Lint does not know prior runs, so it warns unconditionally; the validator decides error vs.
      legacy at run time.
    - WARNING: a `source` on a confirmatory/legacy branch that `parse_source` rejects.
    """
    from bathos.sidecar import (
        CANONICAL_STAGES,
        SidecarKind,
        parse_sidecar,
        parse_source,
        resolve_epistemic_class,
    )

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            # Unparseable sidecars are reported by the other sidecar checks.
            continue
        if sidecar.kind != SidecarKind.EXPERIMENT:
            continue
        if not sidecar.stage_name_declared:
            # Legacy (spec 261015 §3.1 row 1): behaviour unchanged, but a sidecar that carries
            # [outcomes] with no stage_name gets a Tier-2 nudge to declare one explicitly.
            if sidecar.outcomes:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="declare_stage_name",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "no stage_name declared; treated as legacy. "
                            "declare stage_name explicitly (exploration | calibration | "
                            "validation | ablation | production)"
                        ),
                    )
                )
            continue

        raw = sidecar.stage_name_raw
        if raw not in CANONICAL_STAGES:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="sidecar",
                    issue="non_canonical_stage_name",
                    severity=IssueSeverity.ERROR,
                    detail=(
                        f"non-canonical stage_name {raw!r}; treated as confirmatory; "
                        f"must be one of {sorted(CANONICAL_STAGES)}"
                    ),
                )
            )
            continue

        if (raw == "exploration" and sidecar.observe is None) or (
            raw == "calibration" and sidecar.calibrate is None
        ):
            block = "[observe]" if raw == "exploration" else "[calibrate]"
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="sidecar",
                    issue="restage",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"stage_name {raw!r} without {block} block; "
                        "restage: add [observe]/[calibrate] or choose a confirmatory stage"
                    ),
                )
            )

        cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=True)
        if cls in ("confirmatory", "legacy"):
            for label, spec in sidecar.outcomes.items():
                if spec.source and parse_source(spec.source) is None:
                    issues.append(
                        LintIssue(
                            path=sidecar_path,
                            directory="sidecar",
                            issue="malformed_source",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"outcomes.{label}.source {spec.source!r} is not in the closed grammar "
                                "(lit:<ref> | run:<id>:<field> | sesoi:<value>:<why> | "
                                "provisional:<why> | card:<id>)"
                            ),
                        )
                    )
    return issues


def _companion_script_sha256(sidecar_path: Path) -> str:
    """Return SHA256 hex digest of `<stem>.py` adjacent to `<stem>.bth.toml`, or ''."""
    import hashlib

    if not sidecar_path.name.endswith(_SIDECAR_SUFFIX):
        return ""
    stem = sidecar_path.name[: -len(_SIDECAR_SUFFIX)]
    script_path = sidecar_path.parent / f"{stem}.py"
    if not script_path.is_file():
        return ""
    try:
        return hashlib.sha256(script_path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _finite_float(val: object) -> float | None:
    import math

    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


_MDE_FIELD_NAMES = frozenset(
    {
        "mde",
        "min_detectable_effect",
        "minimum_detectable_effect",
        "noise_floor",
        "detectable_effect",
    }
)


def check_calibration_sources(
    project_root: Path,
    catalog_dir: Path | None = None,
) -> list[LintIssue]:
    """Tier-1/Tier-2 lint for `run:<id>:<field>` calibration sources & SESOI-vs-MDE (spec §3.5, S5).

    Checks:
    - ERROR (`calibration_run_not_found`, `non_calibrating_run_source`, `calibration_run_unusable`,
      `calibration_field_missing`): every `run:<id>:<field>` must resolve to an existing
      `epistemic_class='calibrating'` run that exited 0 with non-error/non-invalid_measurement
      outcome and carries the named field. Also rejects exploratory self-sourcing (§3.4).
    - WARNING (`underpowered_vs_sesoi`): if a sidecar declares both a `sesoi:<value>:<why>`
      source and a calibration run whose MDE/noise_floor exceeds the SESOI value (C21).
    """
    from bathos.calibration_probe import evaluate_calibration_gate
    from bathos.observations import get_observation
    from bathos.sidecar import SidecarKind, parse_sidecar, parse_source, resolve_sidecar_for_run
    from bathos.validate import check_calibration_source_ref

    cd = catalog_dir or _resolve_project_catalog_dir(project_root)

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue

        cg_errors, cg_warnings = evaluate_calibration_gate(
            sidecar,
            catalog_dir=cd,
            workspace_root=project_root,
            gate_ready=False,
        )
        for cg_field, cg_msg in cg_errors:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="calibration_gate_unmet",
                    severity=IssueSeverity.ERROR,
                    detail=f"{cg_field}: {cg_msg}",
                )
            )
        for cg_warn in cg_warnings:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="calibration_uncertain",
                    severity=IssueSeverity.WARNING,
                    detail=cg_warn,
                )
            )

        if cd is None or sidecar.kind != SidecarKind.EXPERIMENT:
            continue

        obs_run_id = ""
        if sidecar.derived_from_observation:
            with suppress(Exception):
                obs = get_observation(sidecar.derived_from_observation, catalog_dir=cd)
                if obs is not None:
                    obs_run_id = obs.run_id

        sesoi_sources: list[tuple[str, float]] = []
        resolved_cals: list[tuple[str, str, object, dict]] = []

        for label, spec in sidecar.outcomes.items():
            if not spec.source or "${" in spec.source:
                continue
            src = parse_source(spec.source)
            if src is None:
                continue
            if src.kind == "sesoi" and src.value is not None and src.value > 0:
                sesoi_sources.append((label, float(src.value)))
                continue
            if src.kind != "run":
                continue

            issue_code, issue_msg, run_obj, res_dict = check_calibration_source_ref(spec.source, cd)
            if issue_code is not None and issue_msg:
                if (
                    issue_code == "non_calibrating_run_source"
                    and obs_run_id
                    and run_obj is not None
                    and run_obj.id == obs_run_id
                ):
                    issue_msg += (
                        " — exploratory observation source run cannot source a threshold (§3.4)"
                    )
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory=sidecar_path.parent.name,
                        issue=issue_code,
                        severity=IssueSeverity.ERROR,
                        detail=f"outcomes.{label}.source: {issue_msg}",
                    )
                )
            elif run_obj is not None:
                resolved_cals.append((label, src.field, run_obj, res_dict))

        if sesoi_sources and resolved_cals:
            db = None
            if catalog_readable(cd):
                with suppress(Exception):
                    db = connect_read(cd, read_only=True)
            try:
                for _cal_label, cal_field, cal_run, cal_res in resolved_cals:
                    mde_candidates: list[tuple[str, float]] = []
                    cal_quantity = ""
                    with suppress(Exception):
                        cal_sc = resolve_sidecar_for_run(
                            getattr(cal_run, "sidecar_path", None),
                            catalog_dir=cd,
                            sidecar_sha256=getattr(cal_run, "sidecar_sha256", "") or "",
                            run_id=getattr(cal_run, "id", "") or "",
                            db=db,
                        )
                        if cal_sc is not None and cal_sc.calibrate is not None:
                            cal_quantity = cal_sc.calibrate.quantity.lower()

                    field_lower = cal_field.lower()
                    is_mde_field = (
                        field_lower in _MDE_FIELD_NAMES
                        or field_lower.endswith("_mde")
                        or "mde" in cal_quantity
                        or "detectable" in cal_quantity
                        or "noise floor" in cal_quantity
                    )
                    if is_mde_field:
                        v = _finite_float(cal_res.get(cal_field))
                        if v is not None:
                            mde_candidates.append((cal_field, v))

                    for extra_k in ("mde", "min_detectable_effect", "minimum_detectable_effect"):
                        if extra_k == cal_field and any(k == extra_k for k, _ in mde_candidates):
                            continue
                        ev = _finite_float(cal_res.get(extra_k))
                        if ev is not None:
                            mde_candidates.append((extra_k, ev))

                    for sesoi_label, sesoi_val in sesoi_sources:
                        for mde_name, mde_val in mde_candidates:
                            if mde_val > sesoi_val:
                                issues.append(
                                    LintIssue(
                                        path=sidecar_path,
                                        directory=sidecar_path.parent.name,
                                        issue="underpowered_vs_sesoi",
                                        severity=IssueSeverity.WARNING,
                                        detail=(
                                            f"outcomes.{sesoi_label} SESOI ({sesoi_val:g}) is smaller than "
                                            f"calibration {mde_name} ({mde_val:g}) from run "
                                            f"{getattr(cal_run, 'id', '')[:8]} — design is underpowered "
                                            "by construction (C21)"
                                        ),
                                    )
                                )
            finally:
                if db is not None:
                    db.close()

    return issues


def check_holdout_and_observation_lint(
    project_root: Path,
    catalog_dir: Path | None = None,
) -> list[LintIssue]:
    """Tier-1/Tier-2 lint for `[holdout]`, observation promotion, C3 laundering, & same-argv (S4)."""
    from bathos.observations import get_observation
    from bathos.query import get_run, list_runs
    from bathos.sidecar import (
        SidecarKind,
        canonical_outcomes_signature,
        parse_sidecar,
        resolve_epistemic_class,
        resolve_sidecar_for_run,
    )
    from bathos.validate import (
        ValidationError,
        read_run_result_metadata,
        validate_holdout_and_observation,
    )

    cd = catalog_dir or _resolve_project_catalog_dir(project_root)
    issues: list[LintIssue] = []

    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if sidecar.kind != SidecarKind.EXPERIMENT:
            continue
        cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=True)
        errs: list[ValidationError] = []
        validate_holdout_and_observation(
            sidecar,
            sidecar_path,
            cls,
            catalog_dir=cd,
            project_root=project_root,
            errors=errs,
        )
        for err in errs:
            # Skip unfilled scaffold placeholders and run: self-sourcing (reported by check_calibration_sources).
            if "${" in err.message:
                continue
            if (
                cd is not None
                and err.field.startswith("outcomes.")
                and err.field.endswith(".source")
            ):
                continue
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="holdout_or_observation_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )

    if cd is None:
        return issues

    project_slug = ""
    bth_toml = project_root / ".bth.toml"
    if bth_toml.is_file():
        with suppress(Exception):
            from bathos.config import load_project_config

            project_slug = load_project_config(bth_toml).slug

    try:
        all_runs = list_runs(cd, project=project_slug or None, limit=10_000)
    except Exception:
        all_runs = []

    # Laundering tripwire (C3): match confirmatory sidecars with no [holdout] against prior exploratory runs.
    exp_by_sha: dict[str, object] = {}
    exp_by_outcomes: dict[str, object] = {}
    db = None
    if catalog_readable(cd):
        with suppress(Exception):
            db = connect_read(cd, read_only=True)
    try:
        for r in all_runs:
            if r.epistemic_class != "exploratory":
                continue
            if r.script_sha256 and r.script_sha256 not in exp_by_sha:
                exp_by_sha[r.script_sha256] = r
            with suppress(Exception):
                raw_sp = r.sidecar_path
                if raw_sp and not Path(raw_sp).is_absolute() and not Path(raw_sp).is_file():
                    cand_sp = project_root / raw_sp
                    if cand_sp.is_file():
                        raw_sp = str(cand_sp)
                sc = resolve_sidecar_for_run(
                    raw_sp,
                    catalog_dir=cd,
                    sidecar_sha256=r.sidecar_sha256 or "",
                    run_id=r.id,
                    db=db,
                )
                if sc is not None and sc.outcomes:
                    sig = canonical_outcomes_signature(sc.outcomes)
                    if sig and sig not in exp_by_outcomes:
                        exp_by_outcomes[sig] = r
    finally:
        if db is not None:
            db.close()

    if exp_by_sha or exp_by_outcomes:
        for sidecar_path in iter_project_sidecars(project_root):
            try:
                sidecar = parse_sidecar(sidecar_path)
            except Exception:
                continue
            if sidecar.kind != SidecarKind.EXPERIMENT:
                continue
            cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=False)
            if cls not in ("confirmatory", "legacy"):
                continue
            if sidecar.holdout is not None or sidecar.derived_from_observation:
                continue

            reasons: list[str] = []
            matched_run = None
            script_sha = _companion_script_sha256(sidecar_path)
            if script_sha and script_sha in exp_by_sha:
                matched_run = exp_by_sha[script_sha]
                reasons.append("script_sha256")
            sig = canonical_outcomes_signature(sidecar.outcomes)
            if sig and sig in exp_by_outcomes:
                if matched_run is None:
                    matched_run = exp_by_outcomes[sig]
                reasons.append("canonicalized [outcomes]")

            if matched_run is not None:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory=sidecar_path.parent.name,
                        issue="laundering_tripwire",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"confirmatory sidecar has no [holdout] and matches prior exploratory run "
                            f"{getattr(matched_run, 'id', '')[:8]} ({', '.join(reasons)}) — possible "
                            "rename-and-retune without holdout (C3)"
                        ),
                    )
                )

    # Same-argv warning (§3.4): confirmatory run argv matches observation source run argv.
    for r in all_runs:
        if r.epistemic_class not in ("confirmatory", "legacy"):
            continue
        meta = read_run_result_metadata(r, cd)
        obs_id = str(meta.get("derived_from_observation") or "")
        if not obs_id:
            continue
        with suppress(Exception):
            obs = get_observation(obs_id, catalog_dir=cd)
            if obs is None or not obs.run_id:
                continue
            src_run = get_run(obs.run_id, cd, allow_cool_fallback=True, include_superseded=True)
            if src_run is not None and list(r.argv or []) == list(src_run.argv or []):
                issues.append(
                    LintIssue(
                        path=cd,
                        directory="catalog",
                        issue="holdout_same_argv",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"confirmatory run {r.id[:8]} has identical argv to observation {obs.id} "
                            f"source run {src_run.id[:8]} ({r.argv}) — verify test data is held out"
                        ),
                    )
                )

    return issues


def check_stale_scripts_without_reason(project_root: Path) -> list[LintIssue]:
    """Tier-2: Warn when [status] stale=true lacks a stale_reason (debt: archival design).

    Scans all .bth.toml files in the project. A stale flag with no reason is exactly as
    unjustified as a numeric threshold with no source -- see check_threshold_basis -- and
    it also degrades the pre-registration gate's deny message (prereg.gate_check) into
    something un-actionable for whoever hits it.

    Args:
        project_root: Root directory of the project.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    issues: list[LintIssue] = []

    for sidecar_path in iter_project_sidecars(project_root):
        try:
            with open(sidecar_path, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            continue

        status = data.get("status", {})
        if not isinstance(status, dict) or not status.get("stale"):
            continue

        if not str(status.get("stale_reason", "")).strip():
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="sidecar",
                    issue="stale_without_reason",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        "[status] stale=true but stale_reason is empty — add a reason so "
                        "the pre-registration gate's deny message is actionable"
                    ),
                )
            )

    return issues


def check_archival_candidates(
    project_root: Path, catalog_dir: Path, project_slug: str | None = None
) -> list[LintIssue]:
    """Tier-2: propose (never act on) stale scripts that have not yet been archived.

    Deliberately narrow v1 scope: flags any sidecar with [status] stale=true (see
    check_stale_scripts_without_reason / prereg.gate_check) that has no corresponding
    archived_items record. This is lint's role in the archival design -- PROPOSE a
    candidate; only an explicit `bth archive-artifact` call (bathos.artifact_archive)
    actually mutates the tree.

    A sidecar counts as "already archived" only if the LATEST archived_items event for
    the covering item is "archived" (not "restored") -- a restored-then-still-stale
    sidecar is a fresh candidate again, not permanently exempt.

    project_slug scopes the archived_items query, mirroring
    artifact_archive._tracked_output_paths_for_script. catalog_dir is commonly one shared
    ~/.bth/catalog/ across all of a researcher's projects (bathos.config), and this repo's
    own scripts/ directory convention (scripts/experiments/verb_noun.py) makes identical
    relative paths across projects likely -- without this filter, an archived record in
    ANY project would silently suppress the warning for a same-path stale script in every
    other project. When project_slug is not available to the caller, the check falls back
    to unscoped (pre-fix) behavior rather than erroring.
    """
    from bathos.sidecar import parse_sidecar

    issues: list[LintIssue] = []

    archived_rel_paths: set[str] = set()
    if catalog_readable(catalog_dir):
        import json

        try:
            con = connect_read(catalog_dir, read_only=True)
            try:
                if project_slug is not None:
                    rows = con.execute(
                        "SELECT id, paths, event, recorded_at FROM archived_items "
                        "WHERE project_slug = ? ORDER BY recorded_at ASC",
                        [project_slug],
                    ).fetchall()
                else:
                    rows = con.execute(
                        "SELECT id, paths, event, recorded_at FROM archived_items "
                        "ORDER BY recorded_at ASC"
                    ).fetchall()
            finally:
                con.close()
            latest_by_id: dict[str, tuple[str, str]] = {}
            for item_id, paths_json, event_name, _recorded_at in rows:
                latest_by_id[item_id] = (event_name, paths_json)  # ASC order -> last wins
            for event_name, paths_json in latest_by_id.values():
                if event_name != "archived":
                    continue
                try:
                    paths = json.loads(paths_json) if paths_json else []
                except (TypeError, ValueError):
                    paths = []
                archived_rel_paths.update(paths)
        except Exception as exc:
            logger.debug("Could not query archived_items table: %s", exc)

    for sidecar_path in iter_project_sidecars(project_root):
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not (sidecar.status and sidecar.status.stale):
            continue

        try:
            rel = str(sidecar_path.relative_to(project_root))
        except ValueError:
            rel = str(sidecar_path)
        if rel in archived_rel_paths:
            continue

        issues.append(
            LintIssue(
                path=sidecar_path,
                directory="sidecar",
                issue="unarchived_stale_script",
                severity=IssueSeverity.WARNING,
                detail=(
                    "[status] stale=true but no archived_items record covers this sidecar — "
                    "run `bth archive-artifact` to migrate it out of working-tree visibility"
                ),
            )
        )

    return issues


def check_claim_opaque_labels(project_root: Path) -> list[LintIssue]:
    """Tier-1: Warn on opaque claim IDs with missing or placeholder labels.

    Scans `.bth/claims/**/*.toml` for hypothesis/confound entries matching
    the same opaque-id rule used by validate_claim (AC-03/AC-14).
    """
    from bathos.claim import _OPAQUE_ID_RE, is_placeholder_label

    issues: list[LintIssue] = []
    claims_dir = project_root / ".bth" / "claims"
    if not claims_dir.exists():
        return issues

    for claim_path in sorted(claims_dir.rglob("*.toml")):
        try:
            with open(claim_path, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:
            issues.append(
                LintIssue(
                    path=claim_path,
                    directory="claims",
                    issue="claim_parse_error",
                    severity=IssueSeverity.WARNING,
                    detail=f"failed to parse claim TOML: {exc}",
                )
            )
            continue

        for section, entity_kind in (("hypotheses", "hypothesis"), ("confounds", "confound")):
            for entity in data.get(section, []):
                entity_id = str(entity.get("id", "")).strip()
                if not entity_id or not _OPAQUE_ID_RE.match(entity_id):
                    continue
                label = str(entity.get("label", "")).strip()
                if not label:
                    issues.append(
                        LintIssue(
                            path=claim_path,
                            directory="claims",
                            issue=f"opaque_{entity_kind}_label",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"opaque {entity_kind} id '{entity_id}' missing descriptive label "
                                "(bth claim validate will error at register/conclude)"
                            ),
                        )
                    )
                elif is_placeholder_label(entity_id, label):
                    issues.append(
                        LintIssue(
                            path=claim_path,
                            directory="claims",
                            issue=f"placeholder_{entity_kind}_label",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"opaque {entity_kind} id '{entity_id}' still has placeholder label "
                                f"'{label}'"
                            ),
                        )
                    )

    return issues


def check_todo_strings_in_scaffold(project_root: Path) -> list[LintIssue]:
    """Tier-2: Warn when sidecar hypothesis or outcome decisions contain TODO placeholders.

    Scans all .bth.toml files in the project for remnants of the scaffold template.
    Checks:
    - [experiment].hypothesis for "TODO" substring
    - Each [outcomes.*].decision for "TODO" substring

    Returns WARNING if TODO found in either location.

    Args:
        project_root: Root directory of the project.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    issues: list[LintIssue] = []

    # Find all .bth.toml files in the project
    for sidecar_path in iter_project_sidecars(project_root):
        try:
            with open(sidecar_path, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            # Skip files that can't be parsed
            continue

        # Check hypothesis field
        experiment = data.get("experiment", {})
        hypothesis = experiment.get("hypothesis", "")
        if hypothesis and "TODO" in hypothesis:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="sidecar",
                    issue="todo_in_scaffold",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        "hypothesis contains TODO placeholder — replace with actual hypothesis"
                    ),
                )
            )

        # Check decision fields in outcomes
        outcomes = data.get("outcomes", {})
        for label, outcome in outcomes.items():
            if not isinstance(outcome, dict):
                continue
            decision = outcome.get("decision", "")
            if decision and "TODO" in decision:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory="sidecar",
                        issue="todo_in_scaffold",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"outcome '{label}' decision contains TODO placeholder — "
                            "replace with actual next step"
                        ),
                    )
                )

    return issues


def check_ephemeral_output_paths(catalog_dir: Path) -> list[LintIssue]:
    """Check for runs that registered ephemeral output paths.

    Scans the warm catalog for runs where output_paths contains paths under
    /tmp, /var/tmp, or the system temp directory.

    Args:
        catalog_dir: Path to catalog directory.

    Returns:
        List of LintIssue objects with severity WARNING.
    """
    import tempfile

    if not catalog_readable(catalog_dir):
        return []

    temp_root = str(Path(tempfile.gettempdir()).resolve())
    temp_patterns = list({"/tmp/%", "/var/tmp/%", temp_root + "/%"})

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        like_clauses = " OR ".join(f"p LIKE '{pat}'" for pat in temp_patterns)
        query = f"""
            SELECT id, command
            FROM runs
            WHERE output_paths IS NOT NULL
              AND len(output_paths) > 0
              AND EXISTS (
                  SELECT 1 FROM UNNEST(output_paths) AS t(p)
                  WHERE {like_clauses}
              )
            LIMIT 50
        """
        try:
            rows = db.execute(query).fetchall()
        except Exception:
            db.close()
            return []

        issues: list[LintIssue] = []
        for run_id, command in rows:
            issues.append(
                LintIssue(
                    path=catalog_dir / "bathos.db",
                    directory="catalog",
                    issue="ephemeral_output_path",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"Run {run_id[:8]} ({command[:40]!r}) registered a temp-dir output — "
                        "outputs in /tmp are lost on reboot; use a persistent project path"
                    ),
                )
            )

        db.close()
        return issues
    except Exception:
        return []


# argv flags that name a directory a script writes into (output tiering spec 261023, section 9 row 10).
RESUME_DIR_FLAGS = ("--resume-dir", "--out-dir")


def _flag_values(argv: list[str]) -> list[tuple[str, str]]:
    """``(flag, value)`` for every RESUME_DIR_FLAGS occurrence in ``argv``, both ``--flag v`` and ``--flag=v``."""
    out: list[tuple[str, str]] = []
    for i, tok in enumerate(argv):
        for flag in RESUME_DIR_FLAGS:
            if tok == flag and i + 1 < len(argv):
                out.append((flag, argv[i + 1]))
            elif tok.startswith(flag + "="):
                out.append((flag, tok[len(flag) + 1 :]))
    return out


def _as_relpath(value: str, worktree_root: str | None) -> str:
    """POSIX path of ``value`` relative to the run's worktree root when it is under it, else as given (lexical)."""
    import os

    if os.path.isabs(value):
        if worktree_root:
            rel = os.path.relpath(os.path.normpath(value), os.path.normpath(worktree_root))
            if not rel.startswith(".."):
                return Path(rel).as_posix()
        return Path(os.path.normpath(value)).as_posix()
    return Path(os.path.normpath(value)).as_posix()


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _json_list(value: object) -> list:
    import json

    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return list(value) if isinstance(value, list) else []


def check_undeclared_resume_dirs(catalog_dir: Path, project_slug: str = "") -> list[LintIssue]:
    """Flag runs whose argv passes ``--resume-dir`` / ``--out-dir`` a directory outside every declared root.

    Reads only the run record (``argv``, the ``run.started`` sidecar declaration, ``adopted_outputs``), so it works
    whether or not the directory still exists. A directory is covered when it lies under one of the run's declared
    ``[outputs] roots``, or when ``bth outputs adopt`` recorded files under it. Anything else gets no reference hashes,
    so ``bth cold`` cannot copy it and the worktree cannot be removed without losing it (the r6/r7 ``*_cells/``
    case). A relative value is read against the run's worktree root. ``project_slug`` limits the check to that
    project's runs (the catalog is commonly shared); empty checks every run.
    """
    if not catalog_readable(catalog_dir):
        return []
    try:
        db = connect_read(catalog_dir, read_only=True)
    except Exception:
        return []
    try:
        where = (
            "("
            + " OR ".join(f"CAST(argv AS VARCHAR) LIKE '%{flag}%'" for flag in RESUME_DIR_FLAGS)
            + ")"
        )
        params: list[str] = []
        if project_slug:
            where += " AND project_slug = ?"
            params.append(project_slug)
        try:
            rows = db.execute(
                f"SELECT id, command, argv, adopted_outputs FROM runs WHERE {where} ORDER BY id",
                params,
            ).fetchall()
        except duckdb.Error:  # a legacy warm catalog has no adopted_outputs column
            rows = [
                (rid, cmd, argv, None)
                for rid, cmd, argv in db.execute(
                    f"SELECT id, command, argv FROM runs WHERE {where} ORDER BY id", params
                ).fetchall()
            ]
        started: dict[str, tuple[str | None, list]] = {}
        with suppress(duckdb.Error):  # no events table before the run-log cut-over
            for key, wroot, roots in db.execute(
                "SELECT entity_key, worktree_root, json_extract(data, '$.sidecar.outputs.roots') "
                "FROM events WHERE kind = 'run.started'"
            ).fetchall():
                ids = _json_list(key)
                if ids:
                    started[str(ids[0])] = (wroot, _json_list(roots))
    finally:
        db.close()

    issues: list[LintIssue] = []
    for run_id, command, argv, adopted in rows:
        wroot, roots = started.get(run_id, (None, []))
        declared = [_as_relpath(str(r), wroot) for r in roots]
        adopted_rels = [
            str(e.get("relpath", "")) for e in _json_list(adopted) if isinstance(e, dict)
        ]
        for flag, value in _flag_values([str(t) for t in _json_list(argv)]):
            rel = _as_relpath(value, wroot)
            if any(_under(rel, r) for r in declared) or any(
                _under(a, rel) for a in adopted_rels if a
            ):
                continue
            issues.append(
                LintIssue(
                    path=catalog_dir,
                    directory="catalog",
                    issue="undeclared_resume_dir",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"Run {run_id[:8]} ({(command or '')[:40]!r}) passed {flag} {value}, which is under no "
                        "declared [outputs] root: its files get no reference hashes and bth cold cannot copy "
                        "them. Declare the directory in the sidecar's [outputs] roots, or `bth outputs adopt` "
                        "it for a run that predates the standard"
                    ),
                )
            )
            if len(issues) >= 50:
                return issues
    return issues


def check_canonical_stage_names(catalog_dir: Path) -> list[LintIssue]:
    """ADVISORY: warn on non-canonical stage_name values in runs.

    Scans the warm catalog for runs where stage_name does not match the
    canonical set (exploration, calibration, validation, ablation, production).
    This is an ADVISORY-only lint that ALWAYS exits 0 — never blocks runs or builds.

    Canonical set is maintained as lint config (not schema), allowing the vocabulary
    to evolve independently of the schema and supporting future tightening to an enum
    once real stage data exists (see ops-systematization spec, decision (c)-FREEFORM-NOW).

    Args:
        catalog_dir: Path to catalog directory.

    Returns:
        List of LintIssue objects with severity WARNING for non-canonical stage_name values.
        Returns empty list if no runs or no non-canonical stages found.
        Always returns (never raises), so lint can continue even if DB unreachable.
    """

    from bathos.schema import STAGE_NAME_REGEX

    if not catalog_readable(catalog_dir):
        return []

    # Canonical set: the advisory vocabulary for stage_name values.
    # These are best-practice values discovered from real stage_name usage.
    # Not enforced in the schema — only advisory in CI lint.
    # Promotion to enforced enum deferred until real data reveals true vocabulary.
    CANONICAL_STAGES = {
        "exploration",
        "calibration",
        "validation",
        "ablation",
        "production",
    }

    try:
        db = connect_read(catalog_dir, read_only=True)
        db.execute("SET TimeZone='UTC'")

        try:
            rows = db.execute(
                """
                SELECT id, stage_name, command
                FROM runs
                WHERE stage_name IS NOT NULL AND stage_name != ''
                LIMIT 1000
            """
            ).fetchall()
        except Exception:
            db.close()
            return []

        issues: list[LintIssue] = []
        for run_id, stage_name, command in rows:
            # First: validate format against STAGE_NAME_REGEX (single source of truth)
            if not STAGE_NAME_REGEX.match(stage_name):
                issues.append(
                    LintIssue(
                        path=catalog_dir / "bathos.db",
                        directory="catalog",
                        issue="invalid_stage_name_format",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Run {run_id[:8]} has stage_name='{stage_name}' — "
                            f"does not match required format: lowercase letters, digits, hyphens only. "
                            f"Must start with a letter (e.g., 'exploration', 'my-stage'). "
                            f"This is advisory only and does not block runs."
                        ),
                    )
                )
            # Second: check if stage_name is NOT in canonical set (advisory)
            elif stage_name not in CANONICAL_STAGES:
                issues.append(
                    LintIssue(
                        path=catalog_dir / "bathos.db",
                        directory="catalog",
                        issue="non_canonical_stage_name",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Run {run_id[:8]} has stage_name='{stage_name}' — "
                            f"not in canonical set {CANONICAL_STAGES}. "
                            f"This is advisory only and does not block runs. "
                            f"Consider using one of the canonical stages, or this value will be "
                            f"proposed for canonicalization after real data accumulates."
                        ),
                    )
                )

        db.close()
        return issues
    except Exception:
        # Always return (never raise), so lint continues
        return []


def check_baseline_ref_exists(
    project_root: Path,
    db_path: Path,
) -> list[LintIssue]:
    """Tier-2: Validate that baseline_ref values exist in the warm catalog.

    Scans all benchmark sidecars in scripts/benchmarks/ for baseline_ref fields.
    For each non-empty baseline_ref, queries the warm-tier DuckDB catalog using:
      SELECT outcome, started_at FROM runs WHERE id = ? OR id LIKE ? LIMIT 1

    Supports both full UUIDs and short prefixes (e.g., "abc12345%").

    If baseline_ref not found: WARNING
    If baseline_ref found: returns issue with baseline outcome info for audit purposes

    Args:
        project_root: Path to project root.
        db_path: Path to bathos.db warm catalog.

    Returns:
        List of LintIssue objects with severity WARNING (not found) or informational details.
    """

    if not catalog_readable(db_path.parent):
        return []

    scripts_dir = project_root / "scripts" / "benchmarks"
    if not scripts_dir.exists():
        return []

    issues: list[LintIssue] = []

    for sidecar_path in iter_project_sidecars(scripts_dir):
        try:
            data = tomllib.loads(sidecar_path.read_text())
        except Exception:
            continue

        # Only process sidecars with [benchmark] block
        if "benchmark" not in data:
            continue

        benchmark_section = data.get("benchmark", {})
        baseline_ref = benchmark_section.get("baseline_ref", "") or ""

        if not baseline_ref:
            continue

        # Query warm DuckDB for the baseline run
        try:
            db = connect_read(db_path.parent, read_only=True)
            db.execute("SET TimeZone='UTC'")

            row = db.execute(
                "SELECT outcome, timestamp FROM runs WHERE id = ? OR id LIKE ? LIMIT 1",
                [baseline_ref, baseline_ref + "%"],
            ).fetchone()

            db.close()
        except Exception:
            # Database error, skip
            continue

        if row is None:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="benchmarks",
                    issue="baseline_ref_not_found",
                    severity=IssueSeverity.WARNING,
                    detail=f"baseline_ref {baseline_ref!r} not found in warm-tier catalog",
                )
            )
        else:
            outcome, started_at = row
            # Emit informational issue showing the baseline was found
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="benchmarks",
                    issue="baseline_ref_ok",
                    severity=IssueSeverity.INFO,
                    detail=f"baseline_ref {baseline_ref!r}: outcome={outcome}, started_at={started_at}",
                )
            )

    return issues


def check_single_cell_gate(
    # Deliberately unused. AC-06 is specified as a campaign-wide "did you vary
    # anything" smell test over the runs' own grid parameter values, deliberately
    # NOT scoped to the claim's discriminability matrix — that is AC-04/AC-05's
    # job, and those two do consume this data (see claim.py). The parameter is
    # accepted only for signature symmetry across the three gates.
    claim_discriminability: list[dict],  # noqa: ARG001
    campaign_id: str,
    db: duckdb.DuckDBPyConnection,
) -> list[LintIssue]:
    """AC-06: warn if all confirmatory runs in a campaign share identical metadata values.

    Reads ``runs.metadata`` via ``campaign_runs``; it does not read
    ``claim_discriminates``. Not currently wired into any command — ``bth lint
    --campaign`` is post-MVP, so this is exercised by tests only.

    Args:
        claim_discriminability: Discriminability entries from the claim. Accepted
            for signature symmetry with the AC-04/AC-05 gates and intentionally
            unused; see the comment on the parameter.
        campaign_id: Campaign ID to check
        db: DuckDB connection

    Returns:
        List of LintIssue objects with severity WARNING if single-cell pattern detected
    """
    import json

    issues = []
    try:
        rows = db.execute(
            "SELECT r.metadata FROM runs r JOIN campaign_runs cr ON r.id = cr.run_id WHERE cr.campaign_id = ? AND r.metadata IS NOT NULL",
            [campaign_id],
        ).fetchall()
    except Exception:
        return issues  # DB not available or table missing — skip silently

    if len(rows) < 2:
        return issues  # need >= 2 runs to detect single-cell

    # Parse all metadata blobs
    metas = []
    for (meta_str,) in rows:
        with suppress(json.JSONDecodeError, TypeError):
            metas.append(json.loads(meta_str))

    if len(metas) < 2:
        return issues

    # Find keys present in ALL runs
    common_keys = set(metas[0].keys())
    for m in metas[1:]:
        common_keys &= set(m.keys())

    if not common_keys:
        return issues

    # Check if all runs have the same value for every common key
    uniform_keys = [k for k in common_keys if len({str(m.get(k)) for m in metas}) == 1]

    if uniform_keys and len(uniform_keys) == len(common_keys):
        issues.append(
            LintIssue(
                path=Path(campaign_id),
                directory="campaign",
                issue="single-cell-gate smell",
                severity=IssueSeverity.WARNING,
                detail=f"all {len(metas)} confirmatory runs use identical values for: {sorted(uniform_keys)[:5]}; claim.regime may not be covered",
            )
        )
    return issues


def _resolve_project_catalog_dir(project_root: Path) -> Path | None:
    """Resolve a project-scoped catalog directory without leaking ~/.bth/catalog."""
    import os

    env_cat = os.environ.get("BTH_CATALOG_DIR")
    if env_cat:
        p = Path(env_cat)
        return p if p.exists() else None
    local_cat = project_root / ".bth" / "catalog"
    if local_cat.exists():
        return local_cat
    bth_toml = project_root / ".bth.toml"
    if bth_toml.is_file():
        with suppress(Exception):
            from bathos.config import load_project_config

            cfg = load_project_config(bth_toml)
            if cfg.catalog_dir and cfg.catalog_dir.exists():
                return cfg.catalog_dir
    return None


def _lint_single_cell_campaigns(project_root: Path) -> list[LintIssue]:
    """Run `check_single_cell_gate` over confirmatory/sequential campaigns in the project catalog."""
    catalog_dir = _resolve_project_catalog_dir(project_root)
    if catalog_dir is None or not catalog_readable(catalog_dir):
        return []

    issues: list[LintIssue] = []
    try:
        db = connect_read(catalog_dir, read_only=True)
        try:
            rows = db.execute(
                "SELECT id FROM campaigns WHERE mode IN ('confirmation', 'sequential')"
            ).fetchall()
            for (campaign_id,) in rows:
                issues.extend(check_single_cell_gate([], campaign_id, db))
        finally:
            db.close()
    except Exception:
        return []
    return issues


def check_invariants_declared(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory: warn when confirmatory/benchmark sidecars declare no `[invariants]` (spec 260707 §9)."""
    from bathos.sidecar import SidecarKind, parse_sidecar

    issues: list[LintIssue] = []
    for dir_name in ("experiments", "benchmarks"):
        target_dir = project_root / "scripts" / dir_name
        if not target_dir.exists():
            continue
        for sidecar_path in iter_project_sidecars(target_dir):
            if sidecar_path.name == ".bth.toml":
                continue
            try:
                sidecar = parse_sidecar(sidecar_path)
            except Exception:
                continue
            if sidecar.kind not in (SidecarKind.EXPERIMENT, SidecarKind.BENCHMARK):
                continue
            if sidecar.kind == SidecarKind.EXPERIMENT and sidecar.observe is not None:
                continue
            if sidecar.kind == SidecarKind.EXPERIMENT and sidecar.calibrate is not None:
                continue
            if not sidecar.invariants:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory=dir_name,
                        issue="missing_invariants",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "sidecar declares no [invariants] assertions — consider adding numeric "
                            "or differential invariants to fail closed on silent measurement bugs"
                        ),
                    )
                )
    return issues


def check_unmeasured_data_quality_claims(project_root: Path) -> list[LintIssue]:
    """Flag sidecars making prose data-quality/filtering claims without measured counts + invariants (#2662)."""
    from bathos.sidecar import parse_sidecar
    from bathos.validate import validate_prose_data_quality_claims

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        if sidecar_path.name == ".bth.toml":
            continue
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        for err in validate_prose_data_quality_claims(sidecar):
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="unmeasured_data_quality_claim",
                    severity=IssueSeverity.ERROR,
                    detail=err.message,
                )
            )
    return issues


def check_factor_coverage_lint(project_root: Path) -> list[LintIssue]:
    """Lint sidecars for factor coverage / exclusion declarations and `n_units_informative` (#2200)."""
    from bathos.sidecar import parse_sidecar
    from bathos.validate import validate_factor_declarations

    issues: list[LintIssue] = []
    for sidecar_path in iter_project_sidecars(project_root):
        if sidecar_path.name == ".bth.toml":
            continue
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        warnings: list[str] = []
        errors = validate_factor_declarations(sidecar, warnings=warnings)
        for err in errors:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="factor_declaration_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=err.message,
                )
            )
        for warn in warnings:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="missing_n_units_informative",
                    severity=IssueSeverity.WARNING,
                    detail=warn,
                )
            )
        if sidecar.declared_levels and sidecar.result_schema:
            schema_keys = set(sidecar.result_schema.keys())
            for factor, levels in sidecar.declared_levels.items():
                plural = factor if factor.endswith("s") else f"{factor}s"
                coverage_keys = {
                    "analyzed_levels",
                    "covered_levels",
                    factor,
                    plural,
                    f"{factor}_analyzed",
                    f"analyzed_{factor}",
                    f"per_{factor}",
                }
                all_excluded = all(
                    (
                        f"{factor}.{lv}" in sidecar.excluded_levels
                        and sidecar.excluded_levels[f"{factor}.{lv}"].strip()
                    )
                    or (lv in sidecar.excluded_levels and sidecar.excluded_levels[lv].strip())
                    for lv in levels
                )
                if not (schema_keys & coverage_keys) and not all_excluded:
                    issues.append(
                        LintIssue(
                            path=sidecar_path,
                            directory=sidecar_path.parent.name,
                            issue="declared_levels_untracked",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"declared_levels.{factor} has no matching coverage field in "
                                "[result_schema] (e.g. analyzed_levels / per_<factor>)"
                            ),
                        )
                    )
    return issues


def check_anti_dilution_and_decomposition(project_root: Path) -> list[LintIssue]:
    """Read-only anti-dilution & orthogonal component-decomposition advisories (#4024)."""
    from bathos.invariants.seams import propose_orthogonal_axes
    from bathos.sidecar import parse_sidecar
    from bathos.validate import validate_composite_sidecar_advisories

    issues: list[LintIssue] = []
    composite_sidecars: list[tuple[Path, Any]] = []
    for sidecar_path in iter_project_sidecars(project_root):
        if sidecar_path.name == ".bth.toml":
            continue
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        advisories = validate_composite_sidecar_advisories(sidecar, sidecar_path)
        for msg in advisories:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=sidecar_path.parent.name,
                    issue="anti_dilution_decomposition_advisory",
                    severity=IssueSeverity.WARNING,
                    detail=msg,
                )
            )
        n_factors = len(sidecar.declared_levels)
        n_aggs = len(sidecar.breakdown.aggregates) if sidecar.breakdown is not None else 0
        has_per_factor = any(k.startswith("per_") for k in sidecar.result_schema)
        if ((n_factors >= 2 and not has_per_factor) or n_aggs >= 2) and not sidecar.claim_isolates:
            composite_sidecars.append((sidecar_path, sidecar))

    if composite_sidecars:
        scan_root = project_root / "src" if (project_root / "src").is_dir() else project_root
        axes = propose_orthogonal_axes(scan_root, target_package=project_root.name or "project")
        distinct_categories = {
            a["category"] for a in axes if a.get("category") != "coupling_warning"
        }
        if len(axes) >= 2 and len(distinct_categories) >= 2:
            axis_names = ", ".join(f"{a['axis']} ({a['category']})" for a in axes[:5])
            for sidecar_path, _sidecar in composite_sidecars:
                issues.append(
                    LintIssue(
                        path=sidecar_path,
                        directory=sidecar_path.parent.name,
                        issue="orthogonal_seam_decomposition_advisory",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Candidate orthogonal seams discovered across {scan_root.name}: "
                            f"{axis_names}; consider isolating axes in [experiment].claim_isolates or per-factor outputs"
                        ),
                    )
                )
    return issues


def _resolve_lint_catalog_dir(project_root: Path) -> Path | None:
    import os

    env_cat = os.environ.get("BTH_CATALOG_DIR")
    if env_cat:
        return Path(env_cat)
    cfg = project_root / ".bth.toml"
    if cfg.is_file():
        try:
            raw = tomllib.loads(cfg.read_text(encoding="utf-8"))
            proj = raw.get("project")
            if isinstance(proj, dict) and proj.get("catalog_dir"):
                return Path(str(proj["catalog_dir"])).expanduser()
        except Exception as exc:
            logger.debug("Could not read catalog_dir from %s: %s", cfg, exc)
    local_cat = project_root / ".bth" / "catalog"
    if local_cat.is_dir():
        return local_cat
    return None


def check_direction_checks(project_root: Path, catalog_dir: Path | None = None) -> list[LintIssue]:
    """Lint `.bth.toml [direction]`, sidecar `[direction]` blocks, and catalog direction health (#3353)."""
    from bathos.artifact_archive import parse_stub
    from bathos.config import parse_direction_config
    from bathos.direction import (
        _has_catalog_content,
        list_avenue_rollups,
        scan_unrun_arms_and_stale_campaigns,
    )
    from bathos.errors import DirectionConfigError
    from bathos.sidecar import SidecarError, is_parity_or_discrepancy_toml, parse_sidecar
    from bathos.stoichiometry import (
        NON_SIDECAR_ARTIFACT_TABLES,
        PROJECT_CONFIG_TABLES,
        SIDECAR_KIND_TABLES,
        SUBMIT_CONFIG_SIDECAR_TABLES,
    )
    from bathos.validate import validate_direction_block
    from bathos.walk import iter_project_files

    issues: list[LintIssue] = []
    cat_dir = catalog_dir if catalog_dir is not None else _resolve_lint_catalog_dir(project_root)
    readable_cat = cat_dir if _has_catalog_content(cat_dir) else None

    seen_paths: set[Path] = set()
    candidates: list[Path] = list(iter_project_sidecars(project_root))
    for extra in iter_project_files(
        project_root, _SIDECAR_SUFFIX, event_name="lint.boundary_pruned"
    ):
        if extra not in candidates:
            candidates.append(extra)
    root_cfg = project_root / ".bth.toml"
    if root_cfg.is_file() and root_cfg not in candidates:
        candidates.insert(0, root_cfg)

    for toml_path in candidates:
        resolved = toml_path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        top_keys = set(data)
        has_kind = any(k in data for k in SIDECAR_KIND_TABLES)
        is_named_non_sidecar = (
            is_parity_or_discrepancy_toml(toml_path)
            or toml_path.name in {"claim.bth.toml", "parity.bth.toml"}
            or toml_path.name.endswith((".attestation.bth.toml", ".bth.lock.toml"))
        )
        is_project_cfg = toml_path.name == ".bth.toml" and (
            "project" in data or (not has_kind and bool(top_keys & PROJECT_CONFIG_TABLES))
        )
        is_artifact = is_named_non_sidecar or (
            bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES) and not has_kind
        )
        is_archive_stub = (
            toml_path.name != ".bth.toml" and not data and parse_stub(toml_path) is not None
        )
        is_submit_config = (
            toml_path.name != ".bth.toml"
            and bool(data)
            and top_keys <= SUBMIT_CONFIG_SIDECAR_TABLES
        )

        if is_project_cfg:
            if "direction" in data:
                try:
                    parse_direction_config(data["direction"])
                except DirectionConfigError as exc:
                    issues.append(
                        LintIssue(
                            path=toml_path,
                            directory=toml_path.parent.name,
                            issue="direction_config_invalid",
                            severity=IssueSeverity.ERROR,
                            detail=str(exc),
                        )
                    )
            continue

        if is_artifact or is_archive_stub or is_submit_config:
            if "direction" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="direction_invalid_location",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"{toml_path.name} cannot declare [direction]; "
                            "declare [direction] only in experiment/benchmark/validation sidecars"
                        ),
                    )
                )
            continue

        if not has_kind:
            continue

        try:
            sidecar = parse_sidecar(toml_path)
        except SidecarError as exc:
            if "direction" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="direction_invalid",
                        severity=IssueSeverity.ERROR,
                        detail=str(exc),
                    )
                )
            continue

        if sidecar.direction is None:
            continue

        dir_warnings: list[str] = []
        dir_errors = validate_direction_block(
            sidecar,
            sidecar_path=toml_path,
            warnings=dir_warnings,
            catalog_dir=readable_cat,
            workspace_root=project_root,
        )
        for err in dir_errors:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="direction_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for warn in dir_warnings:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="direction_headroom_waived",
                    severity=IssueSeverity.WARNING,
                    detail=warn,
                )
            )

    if readable_cat is not None:
        try:
            scan = scan_unrun_arms_and_stale_campaigns(project_root, readable_cat)
            for arm in scan["project_wide"]["unrun_arms"]:
                arm_path = (
                    project_root / arm["sidecar_path"]
                    if arm.get("sidecar_path")
                    else project_root / (arm.get("claim_path") or ".bth.toml")
                )
                issues.append(
                    LintIssue(
                        path=arm_path,
                        directory=arm_path.parent.name,
                        issue="direction_unrun_arm",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Built arm {arm['arm_id']!r} has 0 outcome-bearing runs "
                            f"(total_runs={arm['total_runs']})"
                        ),
                    )
                )
            for sib in scan["project_wide"]["stale_open_campaigns"]:
                issues.append(
                    LintIssue(
                        path=project_root / ".bth.toml",
                        directory=project_root.name,
                        issue="direction_stale_campaign",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Open campaign {sib['campaign_id'][:8]} ({sib['name']}) is stale "
                            f"(open_age={sib['open_age_days']}d, idle={sib['idle_days']}d)"
                        ),
                    )
                )
            for rollup in list_avenue_rollups(project_root, readable_cat):
                if rollup.get("circling_detected"):
                    issues.append(
                        LintIssue(
                            path=project_root / ".bth" / "closures.toml",
                            directory=".bth",
                            issue="direction_circling",
                            severity=IssueSeverity.WARNING,
                            detail=rollup.get("circling_diagnostic") or "Avenue circling detected",
                        )
                    )
        except Exception as exc:
            logger.debug("Could not compute direction catalog checks: %s", exc)

    return issues


def check_ratchet_checks(project_root: Path, catalog_dir: Path | None = None) -> list[LintIssue]:
    """Lint `.bth.toml [ratchet]`, sidecar `[ratchet]` blocks, and missing optimization baselines (#4023)."""
    from bathos.artifact_archive import parse_stub
    from bathos.config import parse_ratchet_config
    from bathos.direction import _has_catalog_content
    from bathos.errors import RatchetConfigError
    from bathos.ratchet import effective_ratchet_block
    from bathos.sidecar import (
        SidecarError,
        SidecarKind,
        expand_breakdown_aggregates,
        is_parity_or_discrepancy_toml,
        parse_sidecar,
    )
    from bathos.stoichiometry import (
        NON_SIDECAR_ARTIFACT_TABLES,
        PROJECT_CONFIG_TABLES,
        SIDECAR_KIND_TABLES,
        SUBMIT_CONFIG_SIDECAR_TABLES,
    )
    from bathos.validate import validate_ratchet_block
    from bathos.walk import iter_project_files

    issues: list[LintIssue] = []
    cat_dir = catalog_dir if catalog_dir is not None else _resolve_lint_catalog_dir(project_root)
    readable_cat = cat_dir if _has_catalog_content(cat_dir) else None

    seen_paths: set[Path] = set()
    candidates: list[Path] = list(iter_project_sidecars(project_root))
    for extra in iter_project_files(
        project_root, _SIDECAR_SUFFIX, event_name="lint.boundary_pruned"
    ):
        if extra not in candidates:
            candidates.append(extra)
    root_cfg = project_root / ".bth.toml"
    if root_cfg.is_file() and root_cfg not in candidates:
        candidates.insert(0, root_cfg)

    for toml_path in candidates:
        resolved = toml_path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        top_keys = set(data)
        has_kind = any(k in data for k in SIDECAR_KIND_TABLES)
        is_named_non_sidecar = (
            is_parity_or_discrepancy_toml(toml_path)
            or toml_path.name in {"claim.bth.toml", "parity.bth.toml"}
            or toml_path.name.endswith((".attestation.bth.toml", ".bth.lock.toml"))
        )
        is_project_cfg = toml_path.name == ".bth.toml" and (
            "project" in data or (not has_kind and bool(top_keys & PROJECT_CONFIG_TABLES))
        )
        is_artifact = is_named_non_sidecar or (
            bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES) and not has_kind
        )
        is_archive_stub = (
            toml_path.name != ".bth.toml" and not data and parse_stub(toml_path) is not None
        )
        is_submit_config = (
            toml_path.name != ".bth.toml"
            and bool(data)
            and top_keys <= SUBMIT_CONFIG_SIDECAR_TABLES
        )

        if is_project_cfg:
            if "ratchet" in data:
                try:
                    parse_ratchet_config(data["ratchet"])
                except RatchetConfigError as exc:
                    issues.append(
                        LintIssue(
                            path=toml_path,
                            directory=toml_path.parent.name,
                            issue="ratchet_config_invalid",
                            severity=IssueSeverity.ERROR,
                            detail=str(exc),
                        )
                    )
            continue

        if is_artifact or is_archive_stub or is_submit_config:
            if "ratchet" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="ratchet_invalid_location",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"{toml_path.name} cannot declare [ratchet]; "
                            "declare [ratchet] only in experiment/benchmark/validation sidecars "
                            "or project .bth.toml"
                        ),
                    )
                )
            continue

        if not has_kind:
            continue

        try:
            sidecar = parse_sidecar(toml_path)
        except SidecarError as exc:
            if "ratchet" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="ratchet_invalid",
                        severity=IssueSeverity.ERROR,
                        detail=str(exc),
                    )
                )
            continue

        if sidecar.ratchet is not None:
            rb_errors = validate_ratchet_block(
                sidecar,
                sidecar_path=toml_path,
                catalog_dir=readable_cat,
                workspace_root=project_root,
            )
            for err in rb_errors:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="ratchet_invalid",
                        severity=IssueSeverity.ERROR,
                        detail=f"{err.field}: {err.message}",
                    )
                )

            eff = effective_ratchet_block(sidecar)
            if eff is not None and eff.objective and eff.gates and not eff.baseline_ref:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="ratchet_baseline_missing",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Optimization objective {eff.objective!r} with ratchet gates omits "
                            "baseline_ref; margin burn cannot be computed against a baseline"
                        ),
                    )
                )
        elif sidecar.kind == SidecarKind.BENCHMARK:
            has_bounds = any(
                agg.bound is not None for agg in expand_breakdown_aggregates(sidecar)[0].values()
            )
            if sidecar.metric.strip() and has_bounds and not sidecar.baseline_ref.strip():
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="ratchet_baseline_missing",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"Benchmark metric {sidecar.metric!r} with [breakdown] bounds omits "
                            "baseline_ref; add baseline_ref and [ratchet] to track margin burn"
                        ),
                    )
                )

    return issues


def check_scope_premises(project_root: Path) -> list[LintIssue]:
    """Lint sidecars and config files for `[premises]`/`[[premises]]` provenance and gating (#3711)."""
    from bathos.artifact_archive import parse_stub
    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.stoichiometry import (
        NON_SIDECAR_ARTIFACT_TABLES,
        PROJECT_CONFIG_TABLES,
        SIDECAR_KIND_TABLES,
        SUBMIT_CONFIG_SIDECAR_TABLES,
    )
    from bathos.validate import _evaluate_static_premises

    issues: list[LintIssue] = []
    cat_dir = _resolve_lint_catalog_dir(project_root)

    seen_paths: set[Path] = set()
    candidates: list[Path] = list(iter_project_sidecars(project_root))
    root_cfg = project_root / ".bth.toml"
    if root_cfg.is_file() and root_cfg not in candidates:
        candidates.insert(0, root_cfg)

    for toml_path in candidates:
        resolved = toml_path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception:
            continue

        top_keys = set(data)
        has_kind = any(k in data for k in SIDECAR_KIND_TABLES)
        is_project_cfg = toml_path.name == ".bth.toml" and (
            "project" in data or (not has_kind and bool(top_keys & PROJECT_CONFIG_TABLES))
        )
        is_artifact = bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES) and not has_kind
        is_archive_stub = (
            toml_path.name != ".bth.toml" and not data and parse_stub(toml_path) is not None
        )
        is_submit_config = (
            toml_path.name != ".bth.toml"
            and bool(data)
            and top_keys <= SUBMIT_CONFIG_SIDECAR_TABLES
        )

        if is_project_cfg or is_artifact or is_archive_stub or is_submit_config:
            if "premises" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="scope_premise_invalid",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"{toml_path.name} cannot declare [premises]/[[premises]]; "
                            "declare scope premises only in script sidecars"
                        ),
                    )
                )
            continue

        if not has_kind:
            continue

        try:
            sidecar = parse_sidecar(toml_path)
        except SidecarError as exc:
            if "premises" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="scope_premise_invalid",
                        severity=IssueSeverity.ERROR,
                        detail=str(exc),
                    )
                )
            continue

        if not sidecar.premises and not sidecar.excluded_levels:
            # Still check if outcome/invariant references unknown premise IDs
            has_outcome_inv_refs = any(
                getattr(s, "premises", ()) for s in sidecar.outcomes.values()
            ) or any(getattr(i, "premises", ()) for i in sidecar.invariants.values())
            if not has_outcome_inv_refs:
                continue

        errors, findings, _evaluated = _evaluate_static_premises(
            sidecar,
            sidecar_path=toml_path,
            workspace_root=project_root,
            catalog_dir=cat_dir,
        )
        for err in errors:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="scope_premise_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for f in findings:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue=f["kind"],
                    severity=IssueSeverity.WARNING,
                    detail=f["message"],
                )
            )

    return issues


def check_measure_provenance(
    project_root: Path,
    *,
    strict_measures: bool = False,
) -> list[LintIssue]:
    """Lint sidecars and config files for `[result_schema_meta]` provenance & `PREREG-010` (#3096)."""
    import tomllib

    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.stoichiometry import NON_SIDECAR_ARTIFACT_TABLES, SIDECAR_KIND_TABLES
    from bathos.validate import validate_measure_provenance_alignment, validate_result_schema_meta
    from bathos.walk import iter_project_files

    issues: list[LintIssue] = []
    seen: set[Path] = set()
    candidates: list[Path] = []
    for p in iter_project_sidecars(project_root):
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            candidates.append(p)
    for p in iter_project_files(project_root, ".bth.toml", event_name="lint.boundary_pruned"):
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            candidates.append(p)

    for toml_path in candidates:
        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        top_keys = set(data)
        has_kind = bool(top_keys & set(SIDECAR_KIND_TABLES))
        is_artifact = bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES) and not has_kind
        is_project_cfg = toml_path.name == ".bth.toml" and "project" in data and not has_kind
        if is_project_cfg or is_artifact:
            if "result_schema_meta" in data:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="measure_provenance",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"{toml_path.name} cannot declare [result_schema_meta]; "
                            "declare measure provenance only in script sidecars"
                        ),
                    )
                )
            continue

        if not has_kind:
            continue

        try:
            sidecar = parse_sidecar(toml_path)
        except SidecarError:
            continue

        rsm_errs, rsm_warns = validate_result_schema_meta(sidecar, toml_path)
        for err in rsm_errs:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="measure_provenance",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for w in rsm_warns:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="measure_provenance",
                    severity=IssueSeverity.WARNING,
                    detail=w,
                )
            )

        mp_errs, mp_warns = validate_measure_provenance_alignment(
            sidecar,
            toml_path,
            gate_ready=False,
            strict_measures=strict_measures,
        )
        for err in mp_errs:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="measure_provenance",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for w in mp_warns:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="measure_provenance",
                    severity=IssueSeverity.WARNING,
                    detail=w,
                )
            )

    return issues


def check_estimand_nulls_assumptions(
    project_root: Path,
    catalog_dir: Path | None = None,
) -> list[LintIssue]:
    """Lint sidecars & configs for `[estimand]`, `[[nulls]]`, `[[assumptions]]`, `[calibration_gate]` (#2677)."""
    import tomllib

    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.stoichiometry import NON_SIDECAR_ARTIFACT_TABLES, SIDECAR_KIND_TABLES
    from bathos.validate import validate_assumptions_block, validate_estimand_and_nulls
    from bathos.walk import iter_project_files

    cat_dir = catalog_dir or _resolve_project_catalog_dir(project_root)
    issues: list[LintIssue] = []
    seen: set[Path] = set()
    candidates: list[Path] = []
    for p in iter_project_sidecars(project_root):
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            candidates.append(p)
    for p in iter_project_files(project_root, ".bth.toml", event_name="lint.boundary_pruned"):
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            candidates.append(p)

    for toml_path in candidates:
        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        top_keys = set(data)
        has_kind = bool(top_keys & set(SIDECAR_KIND_TABLES))
        is_artifact = bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES) and not has_kind
        is_project_cfg = toml_path.name == ".bth.toml" and "project" in data and not has_kind
        if is_project_cfg or is_artifact:
            bad = [
                t
                for t in ("estimand", "nulls", "assumptions", "calibration_gate")
                if t in data
                and not (
                    t == "assumptions"
                    and not is_project_cfg
                    and ("claim" in data or toml_path.name == "claim.bth.toml")
                )
            ]
            if bad:
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="estimand_contract",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"{toml_path.name} cannot declare {', '.join(bad)}; "
                            "declare them only in script sidecars"
                        ),
                    )
                )
            continue

        if not has_kind:
            continue

        try:
            sidecar = parse_sidecar(toml_path)
        except SidecarError as exc:
            if any(k in data for k in ("estimand", "nulls", "assumptions", "calibration_gate")):
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=toml_path.parent.name,
                        issue="estimand_contract",
                        severity=IssueSeverity.ERROR,
                        detail=str(exc),
                    )
                )
            continue

        en_errs, en_warns = validate_estimand_and_nulls(
            sidecar,
            gate_ready=False,
            catalog_dir=cat_dir,
            workspace_root=project_root,
        )
        for err in en_errs:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="estimand_contract",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for w in en_warns:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="estimand_contract",
                    severity=IssueSeverity.WARNING,
                    detail=w,
                )
            )

        a_errs, a_warns = validate_assumptions_block(
            sidecar,
            gate_ready=False,
            catalog_dir=cat_dir,
        )
        for err in a_errs:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="unverified_assumption",
                    severity=IssueSeverity.ERROR,
                    detail=f"{err.field}: {err.message}",
                )
            )
        for w in a_warns:
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=toml_path.parent.name,
                    issue="unverified_assumption",
                    severity=IssueSeverity.WARNING,
                    detail=w,
                )
            )

    return issues


def check_stepback_reviews(project_root: Path) -> list[LintIssue]:
    """Check stepback review files and sidecar [stepback] sections in project.

    Checks:
    - Review records in .bth/stepback/reviews/: validates JSON syntax, schema compliance,
      and evidence citations count.
    """
    import json

    issues: list[LintIssue] = []
    stepback_reviews_dir = project_root / ".bth" / "stepback" / "reviews"
    if stepback_reviews_dir.exists():
        for p in stepback_reviews_dir.rglob("*.json"):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(
                    LintIssue(
                        path=p,
                        directory=".bth/stepback/reviews",
                        issue="stepback_invalid_json",
                        severity=IssueSeverity.ERROR,
                        detail=f"Invalid JSON: {e}",
                    )
                )
                continue

            rec = data.get("recommendation")
            valid_recs = {"CONTINUE", "PIVOT", "HOLD", "ESCALATE", "CONCLUDE_ABANDON"}
            if rec not in valid_recs:
                issues.append(
                    LintIssue(
                        path=p,
                        directory=".bth/stepback/reviews",
                        issue="stepback_invalid_recommendation",
                        severity=IssueSeverity.ERROR,
                        detail=f"Recommendation {rec!r} not in {valid_recs}",
                    )
                )

            evidence = data.get("cited_evidence", [])
            if not isinstance(evidence, list) or len(evidence) < 2:
                issues.append(
                    LintIssue(
                        path=p,
                        directory=".bth/stepback/reviews",
                        issue="stepback_insufficient_evidence",
                        severity=IssueSeverity.WARNING,
                        detail=f"Review has {len(evidence) if isinstance(evidence, list) else 0} cited evidence items, expected >= 2",
                    )
                )

    return issues


def _iter_parsed_toml_sidecars(project_root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield ``(sidecar_path, data)`` for every parseable ``*.bth.toml`` under ``project_root``."""
    for sidecar_path in iter_project_sidecars(project_root):
        if sidecar_path.name == ".bth.toml":
            continue
        try:
            data = tomllib.loads(sidecar_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            yield sidecar_path, data


def _collect_schema_keys(schema: Any, prefix: str = "") -> set[str]:
    """Collect top-level and dotted leaf names from a raw ``[result_schema]`` dict."""
    if not isinstance(schema, dict):
        return set()
    keys: set[str] = set()
    for key, val in schema.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        keys.add(dotted)
        if isinstance(val, dict):
            keys.update(_collect_schema_keys(val, dotted))
    return keys


def _collect_sidecar_expressions(data: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect ``(location, sql_condition)`` pairs from outcomes, invariants, and sanity."""
    exprs: list[tuple[str, str]] = []
    outcomes = data.get("outcomes")
    if isinstance(outcomes, dict):
        for label, spec in outcomes.items():
            if not isinstance(spec, dict):
                continue
            cond = spec.get("condition")
            if isinstance(cond, str) and cond.strip():
                exprs.append((f"outcomes.{label}.condition", cond))
            adv = spec.get("adversarial_check")
            if isinstance(adv, str) and adv.strip():
                exprs.append((f"outcomes.{label}.adversarial_check", adv))

    invariants = data.get("invariants")
    if isinstance(invariants, dict):
        for name, spec in invariants.items():
            if isinstance(spec, dict) and isinstance(spec.get("condition"), str):
                exprs.append((f"invariants.{name}.condition", spec["condition"]))

    sanity = data.get("sanity")
    if isinstance(sanity, dict):
        assertions = sanity.get("assertions")
        if isinstance(assertions, dict):
            for name, spec in assertions.items():
                if isinstance(spec, dict) and isinstance(spec.get("condition"), str):
                    exprs.append((f"sanity.assertions.{name}.condition", spec["condition"]))
        for name, spec in sanity.items():
            if name in ("argv_suffix", "assertions"):
                continue
            if isinstance(spec, dict) and isinstance(spec.get("condition"), str):
                exprs.append((f"sanity.{name}.condition", spec["condition"]))

    observe = data.get("observe")
    if isinstance(observe, dict):
        obs_sanity = observe.get("sanity")
        if isinstance(obs_sanity, list):
            for idx, item in enumerate(obs_sanity):
                if isinstance(item, str) and item.strip():
                    exprs.append((f"observe.sanity[{idx}]", item))
    return exprs


def _collect_sidecar_prose(data: dict[str, Any]) -> str:
    """Concatenate prose fields (excluding ``outcomes.*.source`` citation metadata)."""
    parts: list[str] = []
    for section_name in ("experiment", "benchmark", "validation", "debug"):
        sec = data.get(section_name)
        if isinstance(sec, dict):
            for field_name in (
                "hypothesis",
                "question",
                "property",
                "reference",
                "symptom",
                "suspected_cause",
                "verification",
            ):
                val = sec.get(field_name)
                if isinstance(val, str) and val.strip():
                    parts.append(val)
    outcomes = data.get("outcomes")
    if isinstance(outcomes, dict):
        for spec in outcomes.values():
            if isinstance(spec, dict):
                for field_name in ("decision", "reasoning"):
                    val = spec.get(field_name)
                    if isinstance(val, str) and val.strip():
                        parts.append(val)
    return " \n ".join(parts)


# ── #3094: Unit of independence ──────────────────────────────────────────────

_REPLICA_UNIT_RE = re.compile(
    r"\b(?:n_?replicas?|replicas?|n_?seeds?|seeds?|pooled_\w+)\b",
    re.IGNORECASE,
)
_REPLICA_PROSE_RE = re.compile(
    r"\b(?:replicas?|replicates?|n_replicas|n_seeds|seed\s+replicates?|"
    r"pool(?:ed|ing)\s+(?:across|replicas?|trajectories|seeds?))\b",
    re.IGNORECASE,
)
_PER_REPLICA_CONVERGENCE_RE = re.compile(
    r"\b(?:per_replica_converg\w*|within_replica_converg\w*|replica_converg\w*|"
    r"all_replicas_converg\w*|every_replica_converg\w*|min_replica_converg\w*|"
    r"per_seed_converg\w*|within_seed_converg\w*|seed_converg\w*|all_seeds_converg\w*)\b",
    re.IGNORECASE,
)
_PER_REPLICA_CONVERGENCE_PROSE_RE = re.compile(
    r"\b(?:per[- ]replica\s+convergence|within[- ]replica\s+convergence|"
    r"each\s+replica\s+(?:must\s+)?converge)\b",
    re.IGNORECASE,
)
_GENERIC_CONVERGED_RE = re.compile(r"\b(?:is_)?converged\b", re.IGNORECASE)
_REPLICA_SPLIT_NULL_RE = re.compile(
    r"\b(?:replica_split_null\w*|split_replica_null\w*|per_replica_null\w*|within_replica_null\w*|"
    r"replica_shuffle_null\w*|within_replica_shuffle\w*|slip_shift_null\w*)\b",
    re.IGNORECASE,
)
_REPLICA_SPLIT_NULL_PROSE_RE = re.compile(
    r"\b(?:replica[- ]split\s+null|per[- ]replica\s+null|within[- ]replica\s+(?:null|shuffle))\b",
    re.IGNORECASE,
)
_REPLICA_SPREAD_RE = re.compile(
    r"\b(?:replica_spread|between_replica_spread|between_replica_std|between_replica_sem|"
    r"replica_std|replica_sem|replica_se|replica_err|replica_ci|"
    r"seed_spread|between_seed_std|seed_std|seed_sem|seed_se)\b",
    re.IGNORECASE,
)
_SEEDS_AS_N_RE = re.compile(
    r"(?:sqrt\s*\(\s*n_(?:seeds|replicas)\s*\)|"
    r"\bn_(?:seeds|replicas)\s*(?:>=|>|<=|<|==|=)\s*\d+|"
    r"\bn_eff\s*=\s*n_(?:seeds|replicas)\b)",
    re.IGNORECASE,
)
_NEGATED_ANTI_PATTERN_RE = re.compile(
    r"\b(?:avoid|no|not|without|drop|dropped|never|instead\s+of)\s+[^.;\n]{0,40}$",
    re.IGNORECASE,
)
_POOLED_CONV_METRIC_RE = re.compile(
    r"\b(?:pooled_\w+|block_bootstrap\w*|ensemble_\w+)\b",
    re.IGNORECASE,
)
_STAT007_WAIVE_RE = re.compile(
    r"\b(?:stat[-_]?007|unit[-_ ]of[-_ ]independence)\b",
    re.IGNORECASE,
)
_STAT008_WAIVE_RE = re.compile(
    r"\b(?:stat[-_]?008|source[-_/ ]batch[-_ ]confound)\b",
    re.IGNORECASE,
)


def _breakdown_waives_rule(tbl: dict[str, Any], rule_re: re.Pattern[str], flag_key: str) -> bool:
    """Return True only if ``[breakdown]`` explicitly waives the given STAT rule."""
    flag_val = tbl.get(flag_key)
    if flag_val is True or (isinstance(flag_val, str) and bool(flag_val.strip())):
        return True
    waive_rules = tbl.get("waive_rules")
    if isinstance(waive_rules, str) and rule_re.search(waive_rules):
        return True
    if isinstance(waive_rules, list) and any(
        isinstance(item, str) and rule_re.search(item) for item in waive_rules
    ):
        return True
    waive = tbl.get("waive")
    return isinstance(waive, str) and bool(rule_re.search(waive))


def _has_unnegated_prose_match(prose: str, pattern: re.Pattern[str]) -> bool:
    for m in pattern.finditer(prose):
        prefix = prose[max(0, m.start() - 48) : m.start()]
        if not _NEGATED_ANTI_PATTERN_RE.search(prefix):
            return True
    return False


def _extract_unit_of_independence(
    data: dict[str, Any], schema_keys: set[str], prose: str
) -> tuple[str, bool]:
    """Return ``(declared_unit, explicitly_waived)`` from sidecar tables."""
    for tbl_name in ("independence", "pooling", "units"):
        tbl = data.get(tbl_name)
        if isinstance(tbl, dict):
            waive = tbl.get("waive")
            if isinstance(waive, str) and waive.strip():
                return "", True
    breakdown_tbl = data.get("breakdown")
    if isinstance(breakdown_tbl, dict) and _breakdown_waives_rule(
        breakdown_tbl, _STAT007_WAIVE_RE, "waive_independence"
    ):
        return "", True

    for tbl_name in ("independence", "pooling", "units", "breakdown", "holdout"):
        tbl = data.get(tbl_name)
        if isinstance(tbl, dict):
            for key in ("unit", "unit_of_independence", "pooling_unit", "bootstrap_unit"):
                val = tbl.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip(), False

    exp = data.get("experiment")
    if isinstance(exp, dict):
        for key in ("unit_of_independence", "pooling_unit", "bootstrap_unit"):
            val = exp.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip(), False

    schema_lower = {k.lower() for k in schema_keys}
    if any(
        "block_bootstrap" in k or "bootstrap_unit" in k or "pooling_unit" in k for k in schema_lower
    ):
        return "block_bootstrap", False
    if re.search(r"\bblock[- ]bootstrap\b", prose, re.IGNORECASE):
        return "block_bootstrap", False
    return "", False


def _non_exchangeable_justified(data: dict[str, Any], prose: str) -> bool:
    for tbl_name in ("independence", "pooling", "units", "experiment"):
        tbl = data.get(tbl_name)
        if isinstance(tbl, dict) and tbl.get("exchangeable") is False:
            return True
    return bool(
        re.search(
            r"\b(?:non[- ]exchangeable|distinct\s+starting|different\s+starting)\b",
            prose,
            re.IGNORECASE,
        )
    )


def assess_unit_of_independence_sidecar(
    data: dict[str, Any], sidecar_path: Path
) -> list[LintIssue]:
    """Evaluate one parsed sidecar dict for STAT-007 unit-of-independence risks (#3094)."""
    schema_keys = _collect_schema_keys(data.get("result_schema"))
    exprs = _collect_sidecar_expressions(data)
    prose = _collect_sidecar_prose(data)
    declared_unit, waived = _extract_unit_of_independence(data, schema_keys, prose)
    if waived:
        return []

    directory = sidecar_path.parent.name or "sidecar"
    schema_joined = " ".join(sorted(schema_keys))
    expr_joined = " ".join(expr for _, expr in exprs)
    has_replica_context = bool(
        _REPLICA_UNIT_RE.search(schema_joined)
        or _REPLICA_UNIT_RE.search(expr_joined)
        or _REPLICA_PROSE_RE.search(prose)
    )

    issues: list[LintIssue] = []

    # 1. Per-replica convergence gates
    conv_hit = _PER_REPLICA_CONVERGENCE_RE.search(
        schema_joined
    ) or _PER_REPLICA_CONVERGENCE_RE.search(expr_joined)
    has_pooled_unit = bool(declared_unit) and declared_unit.lower() not in {
        "replica",
        "replicas",
        "seed",
        "seeds",
    }
    has_pooled_conv_expr = has_pooled_unit and any(
        _POOLED_CONV_METRIC_RE.search(expr) for _, expr in exprs
    )
    expr_generic_conv_hit = any(
        _GENERIC_CONVERGED_RE.search(expr)
        and not (has_pooled_unit and _POOLED_CONV_METRIC_RE.search(expr))
        for _, expr in exprs
    )
    schema_generic_conv_hit = (not has_pooled_conv_expr) and any(
        _GENERIC_CONVERGED_RE.search(k) and "pooled" not in k.lower() for k in schema_keys
    )
    generic_conv_hit = bool(
        has_replica_context and (expr_generic_conv_hit or schema_generic_conv_hit)
    )
    if (
        conv_hit
        or generic_conv_hit
        or _has_unnegated_prose_match(prose, _PER_REPLICA_CONVERGENCE_PROSE_RE)
    ):
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="per_replica_convergence_gate",
                severity=IssueSeverity.WARNING,
                detail=(
                    "sidecar gates on per-replica convergence; simulation replicates are partial "
                    "samples of one ensemble and should be pooled rather than gated individually "
                    "(rule STAT-007)"
                ),
            )
        )

    # 2. Replica-split nulls
    if (
        _REPLICA_SPLIT_NULL_RE.search(schema_joined)
        or _REPLICA_SPLIT_NULL_RE.search(expr_joined)
        or _has_unnegated_prose_match(prose, _REPLICA_SPLIT_NULL_PROSE_RE)
    ):
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="replica_split_null",
                severity=IssueSeverity.WARNING,
                detail=(
                    "sidecar uses a replica-split / within-replica shuffle null; pool exchangeable "
                    "replicas at the true unit of independence or waive with non-exchangeability "
                    "reason (rule STAT-007)"
                ),
            )
        )

    # 3. Replica-spread error bars / seeds treated as n
    has_pooled_se_and_unit = bool(
        declared_unit
        and any("pooled_se" in k.lower() or "block_bootstrap" in k.lower() for k in schema_keys)
        and not _REPLICA_SPREAD_RE.search(expr_joined)
    )
    spread_hit = _REPLICA_SPREAD_RE.search(expr_joined) or (
        _REPLICA_SPREAD_RE.search(schema_joined) and not has_pooled_se_and_unit
    )
    seeds_as_n = bool(
        _SEEDS_AS_N_RE.search(expr_joined)
        and declared_unit.lower() in {"", "seed", "seeds", "replica", "replicas"}
    )
    if spread_hit or seeds_as_n:
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="replica_spread_error_bar",
                severity=IssueSeverity.WARNING,
                detail=(
                    "sidecar uses between-replica/seed spread or seed count as uncertainty/n; "
                    "estimate uncertainty via pooled estimator / block bootstrap at the true "
                    "unit of independence (rule STAT-007)"
                ),
            )
        )

    # 4. Undeclared or non-independent unit when replica/seed units are present
    if has_replica_context and not declared_unit:
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="missing_unit_of_independence",
                severity=IssueSeverity.WARNING,
                detail=(
                    "replica/seed units are present without a declared unit of independence; "
                    "declare [breakdown] unit = '<unit>' (e.g. 'build', 'system') or "
                    "[independence] unit / waive (rule STAT-007)"
                ),
            )
        )
    elif (
        has_replica_context
        and declared_unit.lower() in {"replica", "replicas", "seed", "seeds"}
        and not _non_exchangeable_justified(data, prose)
    ):
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="non_independent_unit",
                severity=IssueSeverity.WARNING,
                detail=(
                    f"declared unit {declared_unit!r} treats replicas/seeds as independent units "
                    "without stating non-exchangeable starting structures (rule STAT-007)"
                ),
            )
        )

    return issues


def check_unit_of_independence(project_root: Path) -> list[LintIssue]:
    """Tier-2 lint for per-replica convergence gates, replica-split nulls, and replica-spread error bars (#3094)."""
    issues: list[LintIssue] = []
    for sidecar_path, data in _iter_parsed_toml_sidecars(project_root):
        issues.extend(assess_unit_of_independence_sidecar(data, sidecar_path))
    return issues


# ── #3095: Source/batch confound check ───────────────────────────────────────

_PROJECTION_OR_CLF_RE = re.compile(
    r"\b(?:pc1|pc2|pca|umap|t_?sne|t-sne|projection|embedding|reduced_space|"
    r"latent_axis|leading_axis|main_axis|origin_collapse|"
    r"auroc|roc_auc|pr_auc|auprc|routing_auroc|classifier|classification)\b",
    re.IGNORECASE,
)
_COVARIATE_RE = re.compile(
    r"\b(?:data_source|source_id|dataset_id|dataset_identity|source_batch|"
    r"batch_id|batch|coverage|missing_residues|pdb_vs_md|sim_vs_pdb|origin_collapse|"
    r"within_source\w*|within_batch\w*|per_source\w*|per_batch\w*|"
    r"pc1_source\w*|pc1_batch\w*|pc1_coverage\w*|axis_source\w*|axis_batch\w*|axis_coverage\w*|"
    r"source_r2|batch_r2|coverage_r2|source_auroc|batch_auroc|sources?)\b",
    re.IGNORECASE,
)
_COVARIATE_PROSE_RE = re.compile(
    r"\b(?:data_source|source_id|dataset_id|dataset_identity|source_batch|"
    r"batch_id|batch|coverage|missing_residues|pdb_vs_md|sim_vs_pdb|origin_collapse|"
    r"within_source\w*|within_batch\w*|per_source\w*|per_batch\w*|"
    r"pc1_source\w*|pc1_batch\w*|pc1_coverage\w*|axis_source\w*|axis_batch\w*|axis_coverage\w*|"
    r"source_r2|batch_r2|coverage_r2|source_auroc|batch_auroc|"
    r"data\s+sources?|multiple\s+sources?|different\s+sources?|across\s+sources?|"
    r"between\s+sources?|source[- ]specific|"
    r"source\s+(?:confound\w*|bias\w*|effect\w*|leakage|label\w*|group\w*|shift\w*|stratifi\w*))\b",
    re.IGNORECASE,
)
_CONFOUND_DIAGNOSTIC_COL_RE = re.compile(
    r"^(?:pc\d+_(?:source|batch|coverage)\w*|axis_(?:source|batch|coverage)\w*|"
    r"(?:source|batch|coverage)_(?:r2|corr|auroc|variance)|"
    r"within_(?:source|batch)_\w+|stratified_\w+|origin_collapse\w*)$",
    re.IGNORECASE,
)
_STRATIFIED_OR_CONFOUND_MITIGATION_RE = re.compile(
    r"\b(?:within_source\w*|within_batch\w*|stratified\w*|per_source\w*|per_batch\w*|"
    r"batch_corrected\w*|harmonized\w*|pc\d+_(?:source|batch|coverage)\w*|"
    r"axis_(?:source|batch|coverage)\w*|origin_collapse\w*|source_auroc|batch_auroc)\b",
    re.IGNORECASE,
)


def assess_source_batch_confound_sidecar(
    data: dict[str, Any], sidecar_path: Path
) -> list[LintIssue]:
    """Evaluate one parsed sidecar dict for STAT-008 source/batch/coverage confounds (#3095)."""
    confounds_tbl = data.get("confounds")
    if isinstance(confounds_tbl, dict):
        waive = confounds_tbl.get("waive")
        if isinstance(waive, str) and waive.strip():
            return []
    breakdown_tbl = data.get("breakdown")
    if isinstance(breakdown_tbl, dict) and _breakdown_waives_rule(
        breakdown_tbl, _STAT008_WAIVE_RE, "waive_confounds"
    ):
        return []

    schema_keys = _collect_schema_keys(data.get("result_schema"))
    exprs = _collect_sidecar_expressions(data)
    prose = _collect_sidecar_prose(data)
    factors = data.get("factors")
    factor_keys = (
        set(factors["declared_levels"].keys())
        if isinstance(factors, dict) and isinstance(factors.get("declared_levels"), dict)
        else set()
    )

    schema_joined = " ".join(sorted(schema_keys))
    expr_joined = " ".join(expr for _, expr in exprs)
    factor_joined = " ".join(sorted(str(k) for k in factor_keys))

    has_proj_or_clf = bool(
        _PROJECTION_OR_CLF_RE.search(schema_joined)
        or _PROJECTION_OR_CLF_RE.search(expr_joined)
        or _PROJECTION_OR_CLF_RE.search(prose)
    )
    if not has_proj_or_clf:
        return []

    has_confounds_tbl = isinstance(confounds_tbl, dict) and bool(confounds_tbl)
    has_covariates = bool(
        has_confounds_tbl
        or _COVARIATE_RE.search(schema_joined)
        or _COVARIATE_RE.search(expr_joined)
        or _COVARIATE_RE.search(factor_joined)
        or _COVARIATE_PROSE_RE.search(prose)
    )
    if not has_covariates:
        return []

    directory = sidecar_path.parent.name or "sidecar"
    issues: list[LintIssue] = []

    # 1. Any confound diagnostic declared in result_schema must be gated in outcomes/invariants/sanity
    diag_cols = sorted(k for k in schema_keys if _CONFOUND_DIAGNOSTIC_COL_RE.match(k))
    if diag_cols:
        referenced_in_gates: set[str] = set()
        for _, expr in exprs:
            referenced_in_gates.update(columns_referenced(expr, diag_cols))
        ungated = [c for c in diag_cols if c not in referenced_in_gates]
        if ungated:
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory=directory,
                    issue="confound_diagnostic_ungated",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"[result_schema] declares confound/stratification metric(s) {ungated} "
                        "that are never gated in [outcomes], [invariants], or [sanity] "
                        "(rule STAT-008)"
                    ),
                )
            )

    # 2. Projection or classifier with source/batch/coverage covariates must stratify or bound axis confounds
    confound_adjusted = isinstance(confounds_tbl, dict) and bool(
        confounds_tbl.get("stratified_by") or confounds_tbl.get("covariate_adjusted")
    )
    has_mitigation = bool(
        confound_adjusted
        or _STRATIFIED_OR_CONFOUND_MITIGATION_RE.search(expr_joined)
        or _STRATIFIED_OR_CONFOUND_MITIGATION_RE.search(schema_joined)
    )
    if not has_mitigation:
        issues.append(
            LintIssue(
                path=sidecar_path,
                directory=directory,
                issue="unstratified_projection_or_classifier",
                severity=IssueSeverity.WARNING,
                detail=(
                    "projection/classifier sidecar declares source, batch, or coverage context "
                    "without within-stratum metrics (e.g. within_source_auroc) or axis-confound "
                    "gates (e.g. pc1_source_r2, origin_collapse_fraction) (rule STAT-008)"
                ),
            )
        )

    return issues


def check_source_batch_confound(project_root: Path) -> list[LintIssue]:
    """Tier-2 lint for projections or classifiers tracking data source, batch, or coverage (#3095)."""
    issues: list[LintIssue] = []
    for sidecar_path, data in _iter_parsed_toml_sidecars(project_root):
        issues.extend(assess_source_batch_confound_sidecar(data, sidecar_path))
    return issues


def _validate_finite_floats(values: Sequence[float], name: str) -> None:
    for idx, val in enumerate(values):
        if isinstance(val, bool):
            raise ValueError(f"{name}[{idx}] must be a finite number, got {val!r}")
        try:
            finite = math.isfinite(val)
        except TypeError as exc:
            raise ValueError(f"{name}[{idx}] must be a finite number, got {val!r}") from exc
        if not finite:
            raise ValueError(f"{name}[{idx}] must be a finite number, got {val!r}")


def _categorical_eta_squared(values: Sequence[float], labels: Sequence[str]) -> float | None:
    if len(values) != len(labels):
        raise ValueError("values and labels length must match")
    _validate_finite_floats(values, "values")
    if len(values) < 2:
        return None
    mean_all = sum(values) / len(values)
    ss_total = sum((v - mean_all) ** 2 for v in values)
    if ss_total <= 0.0:
        return 0.0
    groups: dict[str, list[float]] = {}
    for v, lbl in zip(values, labels):
        groups.setdefault(lbl, []).append(v)
    if len(groups) < 2:
        return 0.0
    ss_between = sum(len(g) * ((sum(g) / len(g)) - mean_all) ** 2 for g in groups.values())
    return min(1.0, max(0.0, ss_between / ss_total))


def _pearson_r2(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys):
        raise ValueError("xs and ys length must match")
    _validate_finite_floats(xs, "xs")
    _validate_finite_floats(ys, "ys")
    if len(xs) < 2:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0.0 or syy <= 0.0:
        return 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    r = sxy / math.sqrt(sxx * syy)
    return min(1.0, max(0.0, r * r))


def diagnose_projection_axis_confound(
    axis_values: Sequence[float],
    *,
    source: Sequence[str] | None = None,
    batch: Sequence[str] | None = None,
    coverage: Sequence[float] | None = None,
    secondary_axis: Sequence[float] | None = None,
    r2_threshold: float = 0.25,
    origin_eps: float = 1e-3,
    origin_collapse_fraction: float = 0.8,
) -> dict[str, Any]:
    """Diagnose whether a projection axis or classifier score tracks source, batch, or coverage (#3095)."""
    _validate_finite_floats(axis_values, "axis_values")
    if secondary_axis is not None:
        if len(secondary_axis) != len(axis_values):
            raise ValueError("secondary_axis length must match axis_values length")
        _validate_finite_floats(secondary_axis, "secondary_axis")
    if source is not None and len(source) != len(axis_values):
        raise ValueError("source length must match axis_values length")
    if batch is not None and len(batch) != len(axis_values):
        raise ValueError("batch length must match axis_values length")
    if coverage is not None:
        if len(coverage) != len(axis_values):
            raise ValueError("coverage length must match axis_values length")
        _validate_finite_floats(coverage, "coverage")

    reasons: list[str] = []
    source_r2 = _categorical_eta_squared(axis_values, source) if source is not None else None
    batch_r2 = _categorical_eta_squared(axis_values, batch) if batch is not None else None
    coverage_r2 = _pearson_r2(axis_values, coverage) if coverage is not None else None

    if source_r2 is not None and source_r2 >= r2_threshold:
        reasons.append(f"main axis tracks data source (R^2={source_r2:.3f} >= {r2_threshold:.3f})")
    if batch_r2 is not None and batch_r2 >= r2_threshold:
        reasons.append(f"main axis tracks batch (R^2={batch_r2:.3f} >= {r2_threshold:.3f})")
    if coverage_r2 is not None and coverage_r2 >= r2_threshold:
        reasons.append(f"main axis tracks coverage (R^2={coverage_r2:.3f} >= {r2_threshold:.3f})")

    collapsed_groups: list[str] = []
    if axis_values:
        mean_all = sum(axis_values) / len(axis_values)
        spread_all = math.sqrt(sum((v - mean_all) ** 2 for v in axis_values) / len(axis_values))
        if spread_all > origin_eps:
            for cov_name, labels in (("source", source), ("batch", batch)):
                if labels is None or len(labels) != len(axis_values):
                    continue
                grouped_idx: dict[str, list[int]] = {}
                for idx, lbl in enumerate(labels):
                    grouped_idx.setdefault(lbl, []).append(idx)
                for lbl, idxs in sorted(grouped_idx.items()):
                    if not idxs:
                        continue
                    near_zero = 0
                    for idx in idxs:
                        dist = (
                            math.hypot(axis_values[idx], secondary_axis[idx])
                            if secondary_axis is not None
                            else abs(axis_values[idx])
                        )
                        if dist <= origin_eps:
                            near_zero += 1
                    frac = near_zero / len(idxs)
                    if frac >= origin_collapse_fraction:
                        tag = f"{cov_name}:{lbl}"
                        collapsed_groups.append(tag)
                        reasons.append(
                            f"subset {tag!r} collapsed to origin ({near_zero}/{len(idxs)} <= {origin_eps})"
                        )

    return {
        "confounded": bool(reasons),
        "reasons": reasons,
        "source_r2": source_r2,
        "batch_r2": batch_r2,
        "coverage_r2": coverage_r2,
        "collapsed_groups": collapsed_groups,
    }


# ── #3099: Correction sweep ──────────────────────────────────────────────────


def check_correction_sweep(project_root: Path) -> list[LintIssue]:
    """Sweep active sidecars, claims, and specs for stale assumptions from landed corrections (#3099)."""
    from bathos.correction_sweep import sweep_corrections

    report = sweep_corrections(project_root)
    severity_map = {
        "error": IssueSeverity.ERROR,
        "warning": IssueSeverity.WARNING,
        "info": IssueSeverity.INFO,
    }
    issues: list[LintIssue] = []
    for err in report.errors:
        issues.append(
            LintIssue(
                path=project_root / ".bth",
                directory="corrections",
                issue="invalid_correction_registry",
                severity=IssueSeverity.WARNING,
                detail=err,
            )
        )
    for hit in report.hits:
        hint = f" — replace with: {hit.replacement}" if hit.replacement else ""
        issues.append(
            LintIssue(
                path=hit.artifact_path,
                directory=hit.artifact_kind,
                issue="stale_correction_assumption",
                severity=severity_map.get(hit.severity, IssueSeverity.WARNING),
                detail=(
                    f"[{hit.correction_id}] stale assumption {hit.matched_term!r} at "
                    f"{hit.location} ({hit.correction_summary}){hint}"
                ),
            )
        )
    return issues


# ── #3097: Epistemic Outcomes, Escalation Packets, & Step-Back Drift ─────────


def check_epistemic_outcomes(
    project_root: Path, catalog_dir: Path | None = None
) -> list[LintIssue]:
    """Check reserved epistemic labels, epistemic run metadata, and downstream non-building (#3097)."""
    from bathos.direction import _has_catalog_content
    from bathos.epistemic import (
        _iter_catalog_runs,
        _resolve_sidecar_hypothesis,
        _run_sort_key,
        _stopped_line_is_active_for_run,
        discover_active_epistemic_blockers,
        scope_matches_target,
        validate_epistemic_outcome_payload,
    )
    from bathos.errors import EpistemicOutcomeInvalidError
    from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS

    issues: list[LintIssue] = []

    # 1. Reject reserved epistemic outcome labels declared in user sidecars
    for sc_path in iter_project_sidecars(project_root):
        try:
            raw = tomllib.loads(sc_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        outcomes = raw.get("outcomes")
        if isinstance(outcomes, dict):
            for lbl in sorted(outcomes):
                if lbl in EPISTEMIC_OUTCOME_LABELS:
                    issues.append(
                        LintIssue(
                            path=sc_path,
                            directory=sc_path.parent.name,
                            issue="epistemic_reserved_label",
                            severity=IssueSeverity.ERROR,
                            detail=f"Reserved epistemic outcome label {lbl!r} cannot be declared in [outcomes.{lbl}]",
                        )
                    )

    cat_dir = catalog_dir if catalog_dir is not None else _resolve_lint_catalog_dir(project_root)
    readable_cat = cat_dir if _has_catalog_content(cat_dir) else None
    if readable_cat is None:
        return issues

    runs = _iter_catalog_runs(readable_cat, workspace_root=project_root)
    blockers = discover_active_epistemic_blockers(project_root, catalog_dir=readable_cat)
    resolved_ids = {str(p["id"]) for p in blockers.get("resolved_escalation_packets", [])}

    # 2. Validate structural metadata on recorded epistemic runs
    for r in runs:
        out = str(r.get("outcome") or "").strip()
        if out not in EPISTEMIC_OUTCOME_LABELS:
            continue
        ep_meta = (r.get("metadata") or {}).get("epistemic_outcome")
        if not isinstance(ep_meta, dict):
            issues.append(
                LintIssue(
                    path=readable_cat,
                    directory="catalog",
                    issue="epistemic_outcome_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"Run {r['id'][:8]} has outcome {out!r} without epistemic_outcome metadata",
                )
            )
            continue
        if (
            out == "escalated"
            and str(ep_meta.get("escalation_packet_id") or "").strip() in resolved_ids
        ):
            continue
        try:
            validate_epistemic_outcome_payload(out, ep_meta, workspace_root=project_root)
        except EpistemicOutcomeInvalidError as exc:
            issues.append(
                LintIssue(
                    path=readable_cat,
                    directory="catalog",
                    issue="epistemic_outcome_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"Run {r['id'][:8]} ({out}): {exc}",
                )
            )

    # 3. Downstream non-building audit across subsequent runs, claims, and verdicts
    for pkt in blockers.get("open_escalation_packets", []):
        pkt_ts = str(pkt.get("created_at") or "")
        pkt_rids = set(pkt.get("run_ids") or [])
        for r in runs:
            if r["id"] in pkt_rids:
                continue
            r_ts = _run_sort_key(r)[0]
            if pkt_ts and r_ts and r_ts <= pkt_ts:
                continue
            reasons = scope_matches_target(
                pkt["effective_blocked_scope"],
                campaign_id=str(r.get("campaign_id") or ""),
                stem=str(r.get("stem") or ""),
                paths=[str(r.get("sidecar_path") or "")],
                run_ids=[str(r.get("parent_run_id") or "")],
            )
            if reasons:
                issues.append(
                    LintIssue(
                        path=Path(str(pkt.get("_path") or project_root / ".bth" / "escalations")),
                        directory=".bth/escalations",
                        issue="epistemic_downstream_violation",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"Run {r['id'][:8]} executed inside open escalation packet {pkt['id']!r} "
                            f"blocked_scope ({', '.join(reasons)})"
                        ),
                    )
                )

    for undec in blockers.get("unresolved_undecidable_runs", []):
        ur = undec["run"]
        ur_key = _run_sort_key(ur)
        for r in runs:
            if _run_sort_key(r) <= ur_key:
                continue
            dec_for = str((r.get("metadata") or {}).get("deciding_check_for") or "").strip()
            if dec_for and (dec_for == ur["id"] or ur["id"].startswith(dec_for)):
                continue
            reasons = scope_matches_target(
                undec["blocked_scope"],
                campaign_id=str(r.get("campaign_id") or ""),
                stem=str(r.get("stem") or ""),
                paths=[str(r.get("sidecar_path") or "")],
                run_ids=[str(r.get("parent_run_id") or "")],
            )
            if reasons:
                issues.append(
                    LintIssue(
                        path=readable_cat,
                        directory="catalog",
                        issue="epistemic_downstream_violation",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"Run {r['id'][:8]} silently built on unresolved undecidable_with_this_data "
                            f"run {ur['id'][:8]} ({', '.join(reasons)}) without --deciding-check-for"
                        ),
                    )
                )

    for stp in blockers.get("active_stopped_runs", []):
        sr = stp["run"]
        sr_key = _run_sort_key(sr)
        for r in runs:
            if _run_sort_key(r) <= sr_key:
                continue
            r_hyp = _resolve_sidecar_hypothesis(
                str(r.get("sidecar_path") or ""),
                project_root,
                catalog_dir=readable_cat,
                sidecar_sha256=str(r.get("sidecar_sha256") or ""),
                run_id=str(r.get("id") or ""),
            )
            if _stopped_line_is_active_for_run(
                stp,
                campaign_id=str(r.get("campaign_id") or ""),
                stem=str(r.get("stem") or ""),
                sidecar_sha256=str(r.get("sidecar_sha256") or ""),
                hypothesis=r_hyp,
            ):
                issues.append(
                    LintIssue(
                        path=readable_cat,
                        directory="catalog",
                        issue="epistemic_downstream_violation",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"Run {r['id'][:8]} re-ran active stopped_no_decision_change line from "
                            f"{sr['id'][:8]} without revising hypothesis/sidecar"
                        ),
                    )
                )

    # Check registered/local claim files and verdicts
    claims_dir = project_root / ".bth" / "claims"
    if claims_dir.is_dir():
        from bathos.claim import parse_claim
        from bathos.epistemic import check_epistemic_blockers_for_claim
        from bathos.errors import EpistemicError

        for cp in sorted(claims_dir.glob("*.toml")):
            with suppress(Exception):
                cf = parse_claim(cp)
                try:
                    check_epistemic_blockers_for_claim(
                        claim_path=cp,
                        claim_obj=cf,
                        workspace_root=project_root,
                        catalog_dir=readable_cat,
                    )
                except EpistemicError as exc:
                    issues.append(
                        LintIssue(
                            path=cp,
                            directory=".bth/claims",
                            issue="epistemic_downstream_violation",
                            severity=IssueSeverity.ERROR,
                            detail=str(exc),
                        )
                    )

    verdicts_dir = project_root / ".bth" / "verdicts"
    if verdicts_dir.is_dir():
        for vp in sorted(verdicts_dir.glob("*.toml")):
            with suppress(Exception):
                vdata = tomllib.loads(vp.read_text(encoding="utf-8"))
                v_cids = [str(c) for c in (vdata.get("campaign_ids") or []) if str(c).strip()]
                v_rids = [str(r) for r in (vdata.get("run_ids") or []) if str(r).strip()]
                for pkt in blockers.get("open_escalation_packets", []):
                    for cid in v_cids:
                        if scope_matches_target(
                            pkt["effective_blocked_scope"], campaign_id=cid, run_ids=v_rids
                        ):
                            issues.append(
                                LintIssue(
                                    path=vp,
                                    directory=".bth/verdicts",
                                    issue="epistemic_downstream_violation",
                                    severity=IssueSeverity.ERROR,
                                    detail=f"Verdict {vp.name} references open escalation packet {pkt['id']!r}",
                                )
                            )
                            break
                for undec in blockers.get("unresolved_undecidable_runs", []):
                    if any(
                        scope_matches_target(
                            undec["blocked_scope"], campaign_id=cid, run_ids=v_rids
                        )
                        for cid in (v_cids or [""])
                    ):
                        issues.append(
                            LintIssue(
                                path=vp,
                                directory=".bth/verdicts",
                                issue="epistemic_downstream_violation",
                                severity=IssueSeverity.ERROR,
                                detail=f"Verdict {vp.name} builds on unresolved undecidable run {undec['run']['id'][:8]}",
                            )
                        )

    return issues


def check_escalation_packets(
    project_root: Path, catalog_dir: Path | None = None
) -> list[LintIssue]:
    """Validate `.bth/escalations/*.toml` packets and verify `escalated` runs reference valid packets (#3097)."""
    from bathos.direction import _has_catalog_content
    from bathos.epistemic import (
        _iter_catalog_runs,
        escalations_dir,
        list_escalation_packets,
    )

    issues: list[LintIssue] = []
    esc_dir = escalations_dir(project_root)
    packets = list_escalation_packets(project_root)
    valid_ids: set[str] = set()

    for pkt in packets:
        p_path = Path(str(pkt.get("_path") or esc_dir))
        if pkt.get("_parse_error"):
            issues.append(
                LintIssue(
                    path=p_path,
                    directory=".bth/escalations",
                    issue="escalation_packet_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=f"Failed to parse escalation packet: {pkt['_parse_error']}",
                )
            )
            continue
        if pkt.get("_validation_errors"):
            issues.append(
                LintIssue(
                    path=p_path,
                    directory=".bth/escalations",
                    issue="escalation_packet_invalid",
                    severity=IssueSeverity.ERROR,
                    detail="; ".join(pkt["_validation_errors"]),
                )
            )
            continue
        valid_ids.add(str(pkt.get("id") or ""))

    cat_dir = catalog_dir if catalog_dir is not None else _resolve_lint_catalog_dir(project_root)
    if _has_catalog_content(cat_dir):
        for r in _iter_catalog_runs(cat_dir, workspace_root=project_root):
            if str(r.get("outcome") or "").strip() != "escalated":
                continue
            ep = (r.get("metadata") or {}).get("epistemic_outcome") or {}
            pid = str(ep.get("escalation_packet_id") or "").strip() if isinstance(ep, dict) else ""
            if not pid or pid not in valid_ids:
                issues.append(
                    LintIssue(
                        path=esc_dir,
                        directory=".bth/escalations",
                        issue="escalation_packet_missing",
                        severity=IssueSeverity.ERROR,
                        detail=f"Escalated run {r['id'][:8]} references missing or invalid packet {pid!r}",
                    )
                )

    return issues


def check_stepback_drift(project_root: Path, catalog_dir: Path | None = None) -> list[LintIssue]:
    """Detect unaddressed S3/S8 step-back drift across open campaigns (#3097)."""
    from bathos.campaigns import connect_catalog_db, list_campaigns, union_campaign_member_ids
    from bathos.direction import _has_catalog_content
    from bathos.stepback.catalog import get_escalation_state
    from bathos.stepback.engine import member_runs_chronological
    from bathos.stepback.triggers import (
        evaluate_grind_no_hypothesis,
        evaluate_no_decision_change,
        evaluate_threshold_edit,
    )

    issues: list[LintIssue] = []
    cat_dir = catalog_dir if catalog_dir is not None else _resolve_lint_catalog_dir(project_root)
    if cat_dir is None or not _has_catalog_content(cat_dir):
        return issues

    db = None
    try:
        db = connect_catalog_db(cat_dir, read_only=True)
        for camp in list_campaigns(db, status="open", catalog_dir=cat_dir):
            members = union_campaign_member_ids(db, camp.id, cat_dir)
            if not members:
                continue
            runs = member_runs_chronological(db, members, cat_dir)
            if not runs:
                continue
            state = get_escalation_state(camp.id, catalog_dir=cat_dir, db=db)
            anchor = getattr(state, "pivot_anchor_run_id", None)
            for res in (
                evaluate_no_decision_change(runs, anchor_run_id=anchor, mode=camp.mode),
                evaluate_grind_no_hypothesis(runs, mode=camp.mode, anchor_run_id=anchor),
                evaluate_threshold_edit(runs, anchor_run_id=anchor),
            ):
                if res.get("fired"):
                    issues.append(
                        LintIssue(
                            path=cat_dir,
                            directory="campaigns",
                            issue="stepback_drift_detected",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                f"Campaign {camp.id[:8]} ({camp.name}): {res['trigger']} fired "
                                f"({res.get('reason', 'drift')})"
                            ),
                        )
                    )
    except Exception:
        return issues
    finally:
        if db is not None:
            with suppress(Exception):
                db.close()

    return issues


# ── #3832: Parity rule cards (PRTY-001..PRTY-003) ────────────────────────────

_FULL_SEQ_SCORING_RE = re.compile(
    r"\b(?:full[-_ ]?sequence\s*(?:nll|log[-_ ]?likelihood|logp|log_prob|scoring|loss|perplexity)|"
    r"full[-_ ]?support|fixed[-_ ]?boundary|teacher[-_ ]?forc(?:ed|ing)|"
    r"ar_nll|sequence_nll|full_nll|conditional_nll)\b",
    re.IGNORECASE,
)
_DESIGNABLE_OR_SAMPLING_ONLY_RE = re.compile(
    r"\b(?:designable[-_ ]?only|sampling[-_ ]?only|marginal[-_ ]?only|"
    r"marginal_kl|sampling_kl|sample_jsd)\b",
    re.IGNORECASE,
)
_SCORING_REGIME_KEYS = frozenset({"scored_scope", "decoding_order", "multichain"})
_EXPLICIT_DECODING_ORDERS = frozenset({"explicit", "fixed", "deterministic", "all", "any"})
_ARBITRARY_DECODING_ORDERS = frozenset({"arbitrary", "random", "unconstrained"})
_PREENCODER_DIFF_RE = re.compile(
    r"(?:\bpre[-_ ]?encoder\b|\bpreencoder\b|\bfeature[-_ ]?(?:tensor[-_ ]?)?diff\b|"
    r"\btensor[-_ ]?diff\b|\bE_idx\b|\bE\s*,\s*V\s*,\s*E_idx\b|"
    r"\b(?:e|v|e_idx)_(?:max_diff|diff|mismatch)\b|\bPRTY-002\b)",
    re.IGNORECASE,
)
_CONSTRUCT_ASSEMBLY_RE = re.compile(
    r"\b(?:golden[-_ ]?gate|overhangs?|flanking(?:[-_ ](?:codons?|sequences?|regions?|sites?))?|"
    r"cloning|plasmid|dna[-_ ]?assembly|sequence[-_ ]?assembly|gene[-_ ]?assembly|"
    r"construct[-_ ]?assembly|assembled[-_ ]?(?:construct|sequence|dna|orf)|"
    r"restriction[-_ ]?sites?|bbsi|bsai|bsmbi)\b",
    re.IGNORECASE,
)
_FULL_BOUNDARY_VERIFY_RE = re.compile(
    r"(?:\bfull[-_ ]?boundary\b|\bfull[-_ ]?construct\b|\bfull[-_ ]?length\b|"
    r"\bentire[-_ ]?construct\b|\bend[-_ ]?to[-_ ]?end[-_ ]?(?:construct|sequence|orf)\b|"
    r"\bflank(?:s|ing)?\s*(?:\+|and)\s*interior\b|\binterior\s*(?:\+|and)\s*flank\b|"
    r"\boverhangs?\s*(?:\+|and)\s*interior\b|\bfull_construct_\w+|\bconstruct_boundary_\w+|"
    r"\bassembled_(?:construct|sequence)_verified\b|\bfull_sequence_verified\b|\bPRTY-003\b)",
    re.IGNORECASE,
)


def _iter_parity_and_sidecar_tomls(project_root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield ``(path, data)`` for script sidecars plus parity TOML manifests (excluding `.bth.toml`)."""
    seen: set[Path] = set()
    for path, data in _iter_parsed_toml_sidecars(project_root):
        seen.add(path.resolve())
        yield path, data

    for path in iter_project_files(
        project_root, _SIDECAR_SUFFIX, event_name="lint.boundary_pruned"
    ):
        resolved = path.resolve()
        if resolved in seen or path.name == ".bth.toml":
            continue
        if path.name != "parity.bth.toml" and not path.name.endswith(".parity.bth.toml"):
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            seen.add(resolved)
            yield path, data


def _toml_has_parity_tag(obj: object) -> bool:
    """Return True if parsed TOML declares `[parity]` / `[parity.regime]` or `literature_parity`."""
    if isinstance(obj, dict):
        if "parity" in obj:
            return True
        return any(
            (isinstance(k, str) and "literature_parity" in k.lower()) or _toml_has_parity_tag(v)
            for k, v in obj.items()
        )
    if isinstance(obj, list):
        return any(_toml_has_parity_tag(v) for v in obj)
    if isinstance(obj, str):
        return "literature_parity" in obj.lower()
    return False


def _collect_string_fragments(obj: object) -> list[str]:
    """Collect string leaves from nested dicts/lists for keyword checks."""
    out: list[str] = []
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_collect_string_fragments(item))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.strip():
                out.append(k)
            out.extend(_collect_string_fragments(v))
    return out


def _collect_parity_text(data: dict[str, Any]) -> str:
    """Collect text across prose, schema keys, expressions, notes, verification, and assumptions."""
    parts: list[str] = []
    prose = _collect_sidecar_prose(data)
    if prose:
        parts.append(prose)
    schema_keys = _collect_schema_keys(data.get("result_schema"))
    if schema_keys:
        parts.append(" ".join(sorted(schema_keys)))
    for _, expr in _collect_sidecar_expressions(data):
        parts.append(expr)

    for key in (
        "notes",
        "verification",
        "description",
        "assumptions",
        "invariants",
        "params",
        "parity",
    ):
        val = data.get(key)
        if val is not None:
            parts.extend(_collect_string_fragments(val))

    for sec_name in ("experiment", "validation", "benchmark", "debug"):
        sec = data.get(sec_name)
        if isinstance(sec, dict):
            for f_name in (
                "notes",
                "verification",
                "description",
                "target",
                "tags",
                "run_type",
                "parity_run_type",
            ):
                val = sec.get(f_name)
                if val is not None:
                    parts.extend(_collect_string_fragments(val))

    return " \n ".join(parts)


def _collect_verification_notes_assumptions_text(data: dict[str, Any]) -> str:
    """Collect text from verification, notes, assumptions, invariants, outcomes, and schema keys."""
    parts: list[str] = []
    for key in ("verification", "notes", "assumptions", "invariants", "outcomes", "result_schema"):
        val = data.get(key)
        if val is not None:
            parts.extend(_collect_string_fragments(val))

    for sec_name in ("experiment", "validation", "benchmark", "debug", "parity"):
        sec = data.get(sec_name)
        if isinstance(sec, dict):
            for f_name in (
                "verification",
                "notes",
                "hypothesis",
                "property",
                "reference",
                "hypotheses",
                "citation_note",
            ):
                val = sec.get(f_name)
                if val is not None:
                    parts.extend(_collect_string_fragments(val))

    return " \n ".join(parts)


def _has_explicit_decoding_order(regime: dict[str, Any]) -> bool:
    """Return True if `decoding_order` explicitly covers deterministic/explicit order."""
    raw = regime.get("decoding_order")
    if isinstance(raw, str):
        tok = raw.strip().lower()
        return tok in _EXPLICIT_DECODING_ORDERS
    if isinstance(raw, list) and raw:
        tokens = [
            str(item).strip().lower() for item in raw if isinstance(item, str) and item.strip()
        ]
        if not tokens:
            return False
        return any(t in _EXPLICIT_DECODING_ORDERS for t in tokens) and not all(
            t in _ARBITRARY_DECODING_ORDERS for t in tokens
        )
    return False


def _iter_claim_tomls(project_root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield `(claim_path, data)` for `.bth/claims/**/*.toml` and root `claim.bth.toml`."""
    seen: set[Path] = set()
    candidates: list[Path] = []
    claims_dir = project_root / ".bth" / "claims"
    if claims_dir.is_dir():
        candidates.extend(sorted(claims_dir.rglob("*.toml")))
    root_claim = project_root / "claim.bth.toml"
    if root_claim.is_file():
        candidates.append(root_claim)

    for claim_path in candidates:
        resolved = claim_path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            data = tomllib.loads(claim_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            yield claim_path, data


def check_parity_full_support_regime(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory (`PRTY-001`): full-sequence scoring requires full-support teacher-forced parity.

    Scans parity sidecars, `[confounds.reference_parity]` in claim TOMLs, and experiment/validation
    sidecars declaring `[parity.regime]` or full-sequence scoring (`scored_scope`, `decoding_order`,
    `multichain`). Emits WARNING referencing `PRTY-001` if a full-sequence scoring or parity regime
    sidecar/claim declares `scored_scope = "designable_only"`, sampling-only parity, or lacks
    explicit `decoding_order` / `[parity.regime]`.
    """
    issues: list[LintIssue] = []

    for toml_path, data in _iter_parity_and_sidecar_tomls(project_root):
        parity_tbl = data.get("parity")
        regime = (
            parity_tbl.get("regime")
            if isinstance(parity_tbl, dict) and isinstance(parity_tbl.get("regime"), dict)
            else None
        )
        full_text = _collect_parity_text(data)
        schema_keys = _collect_schema_keys(data.get("result_schema"))
        is_parity = _toml_has_parity_tag(data) or "parity" in toml_path.stem.lower()
        has_full_seq_signal = bool(_FULL_SEQ_SCORING_RE.search(full_text))
        has_designable_or_sampling = bool(_DESIGNABLE_OR_SAMPLING_ONLY_RE.search(full_text))
        has_scoring_keys = bool(schema_keys & _SCORING_REGIME_KEYS)
        directory = toml_path.parent.name or "sidecar"

        if regime is not None:
            scored_scope = str(regime.get("scored_scope", "") or "").strip().lower()
            if scored_scope == "designable_only":
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=directory,
                        issue="parity_full_support_regime",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "[parity.regime] declares scored_scope = 'designable_only'; full-sequence "
                            "NLL / fixed-boundary conditioning requires full-support teacher-forced "
                            "log p(s_i | s_{<i}, X) with scored_scope = 'all' (rule PRTY-001)"
                        ),
                    )
                )
            elif not _has_explicit_decoding_order(regime):
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=directory,
                        issue="parity_full_support_regime",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "[parity.regime] lacks explicit decoding_order (e.g. 'explicit', 'fixed', "
                            "'deterministic') required for teacher-forced autoregressive parity (rule PRTY-001)"
                        ),
                    )
                )
            elif has_designable_or_sampling and scored_scope != "all":
                issues.append(
                    LintIssue(
                        path=toml_path,
                        directory=directory,
                        issue="parity_full_support_regime",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "parity sidecar references designable-only or sampling-only checks without "
                            "scored_scope = 'all' in [parity.regime] (rule PRTY-001)"
                        ),
                    )
                )
        elif (
            is_parity and (has_full_seq_signal or has_designable_or_sampling or has_scoring_keys)
        ) or (has_full_seq_signal and (has_scoring_keys or has_designable_or_sampling)):
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=directory,
                    issue="parity_full_support_regime",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        "full-sequence scoring / parity sidecar lacks [parity.regime] declaring "
                        "scored_scope = 'all' and explicit decoding_order for teacher-forced parity "
                        "(rule PRTY-001)"
                    ),
                )
            )

    for claim_path, data in _iter_claim_tomls(project_root):
        confounds = data.get("confounds")
        if not isinstance(confounds, list):
            continue
        claim_tbl = data.get("claim")
        claim_prose = (
            " ".join(_collect_string_fragments(claim_tbl)) if isinstance(claim_tbl, dict) else ""
        )
        for confound in confounds:
            if not isinstance(confound, dict):
                continue
            rp = confound.get("reference_parity")
            if not isinstance(rp, dict):
                continue
            rp_regime = rp.get("regime")
            rp_text = " ".join(
                [claim_prose, str(confound.get("label", "")), *_collect_string_fragments(rp)]
            )
            if isinstance(rp_regime, dict):
                scored_scope = str(rp_regime.get("scored_scope", "") or "").strip().lower()
                if scored_scope == "designable_only":
                    issues.append(
                        LintIssue(
                            path=claim_path,
                            directory=claim_path.parent.name or "claims",
                            issue="parity_full_support_regime",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                "[confounds.reference_parity.regime] declares scored_scope = 'designable_only'; "
                                "full-sequence scoring requires scored_scope = 'all' (rule PRTY-001)"
                            ),
                        )
                    )
                elif not _has_explicit_decoding_order(rp_regime):
                    issues.append(
                        LintIssue(
                            path=claim_path,
                            directory=claim_path.parent.name or "claims",
                            issue="parity_full_support_regime",
                            severity=IssueSeverity.WARNING,
                            detail=(
                                "[confounds.reference_parity.regime] lacks explicit decoding_order "
                                "(rule PRTY-001)"
                            ),
                        )
                    )
            elif _FULL_SEQ_SCORING_RE.search(rp_text) or _DESIGNABLE_OR_SAMPLING_ONLY_RE.search(
                rp_text
            ):
                issues.append(
                    LintIssue(
                        path=claim_path,
                        directory=claim_path.parent.name or "claims",
                        issue="parity_full_support_regime",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            "[confounds.reference_parity] references full-sequence / designable-only / "
                            "sampling-only parity without [confounds.reference_parity.regime] "
                            "(scored_scope = 'all', explicit decoding_order) (rule PRTY-001)"
                        ),
                    )
                )

    return issues


def check_parity_preencoder_feature_diff(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory (`PRTY-002`): check that parity-tagged sidecars note Step 0 pre-encoder tensor diff.

    Emits INFO advisory citing `PRTY-002` when a parity-tagged script sidecar lacks a pre-encoder
    feature-diff note or check reference (`E, V, E_idx`) in `verification` / `notes` / `assumptions`
    / `invariants` (lesson #805).
    """
    issues: list[LintIssue] = []

    for toml_path, data in _iter_parity_and_sidecar_tomls(project_root):
        if not _toml_has_parity_tag(data):
            continue
        verify_text = _collect_verification_notes_assumptions_text(data)
        if _PREENCODER_DIFF_RE.search(verify_text):
            continue
        issues.append(
            LintIssue(
                path=toml_path,
                directory=toml_path.parent.name or "sidecar",
                issue="parity_missing_preencoder_feature_diff",
                severity=IssueSeverity.INFO,
                detail=(
                    "parity-tagged sidecar has no pre-encoder feature tensor diff (E, V, E_idx) check "
                    "in verification, notes, or assumptions — compare pre-encoder features as Step 0 "
                    "before downstream activations or sampling KL/JSD (rule PRTY-002)"
                ),
            )
        )

    return issues


def check_parity_full_boundary_deliverable(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory (`PRTY-003`): require full-construct boundary verification for cloning/assembly deliverables.

    Checks validation and experiment sidecars referencing assembly/overhang/flanking/cloning
    keywords without full-boundary verification notes or assertions (`flanking codons + linkers +
    Golden Gate overhangs + interior`, lesson #778), emitting WARNING citing `PRTY-003`.
    """
    issues: list[LintIssue] = []

    for toml_path, data in _iter_parsed_toml_sidecars(project_root):
        if "experiment" not in data and "validation" not in data:
            continue
        full_text = _collect_parity_text(data)
        if not _CONSTRUCT_ASSEMBLY_RE.search(full_text):
            continue
        verify_text = _collect_verification_notes_assumptions_text(data)
        if _FULL_BOUNDARY_VERIFY_RE.search(verify_text):
            continue
        issues.append(
            LintIssue(
                path=toml_path,
                directory=toml_path.parent.name or "sidecar",
                issue="parity_unverified_full_boundary_deliverable",
                severity=IssueSeverity.WARNING,
                detail=(
                    "sidecar references cloning/overhang/flanking assembly without full-boundary "
                    "construct verification (flanking codons, linkers, Golden Gate overhangs + interior) "
                    "in verification, notes, invariants, or assumptions (rule PRTY-003)"
                ),
            )
        )

    return issues


_BROAD_LAYER_SCOPE_RE = re.compile(
    r"\b(?:cli|pipeline|runner|end[- ]to[- ]end|campaign|workflow)\b",
    re.IGNORECASE,
)


def check_parity_layer_scope(project_root: Path) -> list[LintIssue]:
    """Tier-2 advisory (`#2322`): warn when parity sidecar/claim scope exceeds `layer_under_test`.

    A parity number is only as wide as the layer it called: if `[parity].layer_under_test`
    names a narrow unit (`kernel`, `module`, or `model`) while the sidecar's claims/decision/
    hypothesis prose (or a claim's `code_paths` / `reference_parity`) asserts CLI, runner,
    pipeline, or campaign equivalence, emit a WARNING.
    """
    narrow_layers = {"kernel", "module", "model"}
    broad_layers = {"cli", "pipeline"}
    issues: list[LintIssue] = []
    layers_seen: set[str] = set()

    for toml_path, data in _iter_parsed_toml_sidecars(project_root):
        parity_tbl = data.get("parity")
        if not isinstance(parity_tbl, dict):
            continue
        raw_layer = parity_tbl.get("layer_under_test")
        if not isinstance(raw_layer, str) or not raw_layer.strip():
            continue
        layer = raw_layer.strip().lower()
        layers_seen.add(layer)
        if layer not in narrow_layers:
            continue
        directory = toml_path.parent.name or "sidecar"
        broad_text = _collect_verification_notes_assumptions_text(data)
        for sec_name in ("experiment", "validation", "benchmark"):
            sec = data.get(sec_name)
            if isinstance(sec, dict):
                broad_text += " " + " ".join(_collect_string_fragments(sec))
        outcomes = data.get("outcomes")
        if isinstance(outcomes, dict):
            broad_text += " " + " ".join(_collect_string_fragments(outcomes))
        if _BROAD_LAYER_SCOPE_RE.search(broad_text):
            issues.append(
                LintIssue(
                    path=toml_path,
                    directory=directory,
                    issue="parity_layer_scope_mismatch",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"[parity].layer_under_test is {layer!r}, but sidecar references broader "
                        "CLI/runner/pipeline/campaign scope — a parity number is only as wide as the layer it called (#2322)"
                    ),
                )
            )

    if layers_seen and layers_seen <= narrow_layers:
        for claim_path, data in _iter_claim_tomls(project_root):
            confounds = data.get("confounds")
            has_ref_parity = isinstance(confounds, list) and any(
                isinstance(c, dict) and isinstance(c.get("reference_parity"), dict)
                for c in confounds
            )
            if not has_ref_parity:
                continue
            claim_tbl = data.get("claim")
            code_paths = claim_tbl.get("code_paths") if isinstance(claim_tbl, dict) else None
            path_text = " ".join(str(p) for p in code_paths) if isinstance(code_paths, list) else ""
            if _BROAD_LAYER_SCOPE_RE.search(path_text) and not (layers_seen & broad_layers):
                issues.append(
                    LintIssue(
                        path=claim_path,
                        directory=claim_path.parent.name or "claims",
                        issue="parity_layer_scope_mismatch",
                        severity=IssueSeverity.WARNING,
                        detail=(
                            f"claim code_paths reference broader CLI/runner/pipeline scope than parity "
                            f"layer_under_test={sorted(layers_seen)!r} — a parity number is only as wide as the layer it called (#2322)"
                        ),
                    )
                )

    return issues


def _collect_parity_declaration_provenance(
    project_root: Path,
) -> dict[str, list[tuple[Path, dict[str, Any]]]]:
    """Collect `[provenance]` module entries from all `*.parity.bth.toml` files under *project_root*."""
    from bathos.parity.schema import _iter_provenance_modules

    by_module: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for decl_path in iter_project_files(
        project_root, ".parity.bth.toml", event_name="lint.boundary_pruned"
    ):
        try:
            parsed = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        prov = parsed.get("provenance")
        if not isinstance(prov, dict):
            continue
        for mod_path, entry in _iter_provenance_modules(prov):
            if not isinstance(entry, dict):
                continue
            mod_name = str(entry.get("module") or "").strip()
            if not mod_name and mod_path.startswith("provenance.modules."):
                mod_name = mod_path.removeprefix("provenance.modules.")
            elif not mod_name and mod_path.startswith("provenance."):
                mod_name = mod_path.removeprefix("provenance.")
            if mod_name:
                by_module.setdefault(mod_name, []).append((decl_path, dict(entry)))
    return by_module


def _matching_declared_entries(
    module_name: str,
    rel_posix: str,
    declared: dict[str, list[tuple[Path, dict[str, Any]]]],
) -> list[tuple[Path, dict[str, Any]]]:
    if module_name in declared:
        return declared[module_name]
    rel_no_ext = rel_posix.removesuffix(".py").removesuffix(".rs")
    if rel_no_ext in declared:
        return declared[rel_no_ext]
    for key, entries in declared.items():
        if key == module_name or module_name.endswith(f".{key}") or key.endswith(f".{module_name}"):
            return entries
    return []


def check_port_provenance(
    project_root: Path,
    *,
    extensions: Sequence[str] = (".py",),
) -> list[LintIssue]:
    """Audit ``__provenance__``, ``[port_provenance]``, and clean-room consistency (WP22, #2314)."""
    from bathos.parity.provenance import (
        _is_excluded_scan_path,
        _module_name_for_path,
        detect_undeclared_port_cues,
        find_cleanroom_source_contradictions,
        scan_repo_provenance,
    )
    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.validate import validate_port_provenance_block

    issues: list[LintIssue] = []
    declared_by_module = _collect_parity_declaration_provenance(project_root)

    # Index sidecar [port_provenance] declarations and validate them.
    sidecar_by_script: dict[Path, tuple[Path, list[dict[str, Any]]]] = {}
    sidecar_by_module: dict[str, list[tuple[Path, dict[str, Any]]]] = {}

    for sc_path in iter_project_sidecars(project_root):
        try:
            sc = parse_sidecar(sc_path)
        except (SidecarError, ValueError, OSError):
            continue
        pp = getattr(sc, "port_provenance", None)
        if pp is None:
            continue
        dir_label = sc_path.parent.name or "sidecar"
        for err in validate_port_provenance_block(sc, sc_path):
            issues.append(
                LintIssue(
                    path=sc_path,
                    directory=dir_label,
                    issue="port_provenance_invalid",
                    severity=IssueSeverity.ERROR,
                    detail=err.message,
                )
            )
        entries: list[dict[str, Any]] = []
        if pp.upstream or pp.relationship:
            entries.append(
                {
                    "module": pp.module,
                    "upstream": pp.upstream,
                    "relationship": pp.relationship,
                    "revision": pp.revision,
                    "licence": pp.licence,
                    "read_upstream_source": pp.read_upstream_source,
                }
            )
        for mod in pp.modules:
            entries.append(
                {
                    "module": mod.module,
                    "upstream": mod.upstream,
                    "relationship": mod.relationship,
                    "revision": mod.revision,
                    "licence": mod.licence,
                    "read_upstream_source": mod.read_upstream_source,
                }
            )
        script_stem = sc_path.name.removesuffix(_SIDECAR_SUFFIX)
        script_py = (sc_path.parent / f"{script_stem}.py").resolve()
        sidecar_by_script[script_py] = (sc_path, entries)
        for entry in entries:
            mname = str(entry.get("module") or "").strip()
            if mname:
                sidecar_by_module.setdefault(mname, []).append((sc_path, entry))

        # Cross-check [port_provenance] against linked [parity].declaration if present.
        if sc.parity_declaration and not Path(sc.parity_declaration).is_absolute():
            decl_path = (sc_path.parent / sc.parity_declaration).resolve()
            if decl_path.is_file():
                try:
                    decl_data = tomllib.loads(decl_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                    decl_data = {}
                from bathos.parity.schema import _iter_provenance_modules

                decl_prov = decl_data.get("provenance")
                if isinstance(decl_prov, dict):
                    decl_entries = [
                        e for _p, e in _iter_provenance_modules(decl_prov) if isinstance(e, dict)
                    ]
                    for pp_e in entries:
                        for d_e in decl_entries:
                            if pp_e.get("upstream") and d_e.get("upstream") == pp_e.get("upstream"):
                                d_rev = str(d_e.get("revision") or "").strip()
                                p_rev = str(pp_e.get("revision") or "").strip()
                                if d_rev and p_rev and d_rev != p_rev:
                                    issues.append(
                                        LintIssue(
                                            path=sc_path,
                                            directory=dir_label,
                                            issue="port_provenance_revision_mismatch",
                                            severity=IssueSeverity.ERROR,
                                            detail=(
                                                f"[port_provenance] revision {p_rev!r} differs from "
                                                f"linked parity declaration revision {d_rev!r}"
                                            ),
                                        )
                                    )
                                d_rel = str(d_e.get("relationship") or "").strip()
                                p_rel = str(pp_e.get("relationship") or "").strip()
                                if d_rel and p_rel and d_rel != p_rel:
                                    issues.append(
                                        LintIssue(
                                            path=sc_path,
                                            directory=dir_label,
                                            issue="clean_room_contradiction"
                                            if "clean_room" in (d_rel, p_rel)
                                            else "port_provenance_contradiction",
                                            severity=IssueSeverity.ERROR,
                                            detail=(
                                                f"[port_provenance] relationship {p_rel!r} contradicts "
                                                f"linked parity declaration relationship {d_rel!r}"
                                            ),
                                        )
                                    )

    ext_tuple = tuple(extensions)
    scanned_records, scan_errors = scan_repo_provenance(
        project_root, exclude_tests=True, extensions=ext_tuple
    )
    for bad_path, msg in scan_errors:
        issues.append(
            LintIssue(
                path=bad_path,
                directory=bad_path.parent.name or "src",
                issue="port_provenance_invalid",
                severity=IssueSeverity.ERROR,
                detail=f"invalid __provenance__ declaration: {msg}",
            )
        )

    scanned_paths: set[Path] = set()
    for rec in scanned_records:
        resolved_rec = rec.path.resolve()
        scanned_paths.add(resolved_rec)
        dir_label = rec.path.parent.name or "src"
        try:
            rel_posix = rec.path.relative_to(project_root).as_posix()
        except ValueError:
            rel_posix = rec.path.name

        matched_decl = _matching_declared_entries(rec.module_name, rel_posix, declared_by_module)
        matched_sc = sidecar_by_module.get(rec.module_name, [])
        if not matched_sc and resolved_rec in sidecar_by_script:
            sc_p, sc_entries = sidecar_by_script[resolved_rec]
            matched_sc = [(sc_p, e) for e in sc_entries]

        if not matched_decl and not matched_sc:
            issues.append(
                LintIssue(
                    path=rec.path,
                    directory=dir_label,
                    issue="port_provenance_undeclared",
                    severity=IssueSeverity.ERROR,
                    detail=(
                        f"module {rec.module_name!r} declares __provenance__ "
                        f"(relationship={rec.relationship!r}, upstream={rec.upstream!r}) "
                        "but is missing from any *.parity.bth.toml [provenance] or [port_provenance] sidecar"
                    ),
                )
            )
        else:
            for src_path, entry in [*matched_decl, *matched_sc]:
                d_rel = str(entry.get("relationship") or "").strip()
                if d_rel and d_rel != rec.relationship:
                    code = (
                        "clean_room_contradiction"
                        if "clean_room" in (d_rel, rec.relationship)
                        else "port_provenance_contradiction"
                    )
                    issues.append(
                        LintIssue(
                            path=rec.path,
                            directory=dir_label,
                            issue=code,
                            severity=IssueSeverity.ERROR,
                            detail=(
                                f"__provenance__ relationship={rec.relationship!r} contradicts "
                                f"{src_path.name} relationship={d_rel!r}"
                            ),
                        )
                    )
                d_rev = str(entry.get("revision") or "").strip()
                if d_rev and rec.revision and d_rev != rec.revision:
                    issues.append(
                        LintIssue(
                            path=rec.path,
                            directory=dir_label,
                            issue="port_provenance_revision_mismatch",
                            severity=IssueSeverity.ERROR,
                            detail=(
                                f"__provenance__ revision={rec.revision!r} differs from "
                                f"{src_path.name} revision={d_rev!r}"
                            ),
                        )
                    )
                if rec.relationship == "clean_room" and entry.get("read_upstream_source") is True:
                    issues.append(
                        LintIssue(
                            path=rec.path,
                            directory=dir_label,
                            issue="clean_room_contradiction",
                            severity=IssueSeverity.ERROR,
                            detail=f"__provenance__ claims clean_room but {src_path.name} sets read_upstream_source=true",
                        )
                    )

        if rec.relationship == "clean_room":
            try:
                source = rec.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                source = ""
            for lineno, cue in find_cleanroom_source_contradictions(source, path=rec.path):
                issues.append(
                    LintIssue(
                        path=rec.path,
                        directory=dir_label,
                        issue="clean_room_contradiction",
                        severity=IssueSeverity.ERROR,
                        detail=f"line {lineno}: clean_room module cites upstream implementation detail ({cue})",
                    )
                )

    for src_path in (
        iter_project_files(project_root, ext_tuple, event_name="lint.boundary_pruned")
        if ext_tuple
        else ()
    ):
        if _is_excluded_scan_path(project_root, src_path, exclude_tests=True):
            continue
        resolved_src = src_path.resolve()
        if resolved_src in scanned_paths or resolved_src in sidecar_by_script:
            continue
        mod_name = _module_name_for_path(project_root, src_path)
        try:
            rel_posix = src_path.relative_to(project_root).as_posix()
        except ValueError:
            rel_posix = src_path.name
        if _matching_declared_entries(mod_name, rel_posix, declared_by_module) or (
            mod_name in sidecar_by_module
        ):
            continue
        try:
            source = src_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        cues = detect_undeclared_port_cues(source, path=src_path)
        if cues:
            lineno, cue_desc = cues[0]
            issues.append(
                LintIssue(
                    path=src_path,
                    directory=src_path.parent.name or "src",
                    issue="port_provenance_missing",
                    severity=IssueSeverity.WARNING,
                    detail=(
                        f"line {lineno}: module looks ported/copied ({cue_desc}) without "
                        "__provenance__ or [port_provenance] / *.parity.bth.toml [provenance]"
                    ),
                )
            )

    return issues


def check_parity_guidance_example_blocks(project_root: Path) -> list[LintIssue]:
    """WP34 lint: fail if any parity guidance doc pairs a use to a metric outside an 'Example' block."""
    from bathos.parity.guidance_lint import discover_parity_guidance_files, lint_guidance_files

    files = discover_parity_guidance_files(project_root)
    if not files:
        return []
    result = lint_guidance_files(files, repo_root=project_root)
    return [
        LintIssue(
            path=Path(v.path),
            directory=Path(v.path).parent.name or "skills",
            issue="parity_guidance_unlabelled_pairing",
            severity=IssueSeverity.ERROR,
            detail=f"line {v.line} ({v.kind}): {v.message}",
        )
        for v in result.violations
    ]


_UMBRELLA_LOC_LINE_RE = re.compile(r"^(.*?):L?(\d+)(?:@.*)?$")
_UMBRELLA_TEXT_REF_RE = re.compile(
    r"\b([A-Za-z0-9_./-]+\.(?:py|pyi|pyx|c|cc|cpp|h|hpp|rs|js|ts|go|jl)):L?(\d+)\b"
)


def _has_non_adjacent_refs(
    locs: Sequence[Mapping[str, Any]],
    topic: str,
    reason: str,
) -> tuple[bool, str]:
    coords_by_file: dict[tuple[str, str], list[int | None]] = {}
    for loc in locs:
        src = str(loc.get("source") or "").strip()
        at_val = str(loc.get("at") or "").strip()
        if not at_val:
            continue
        m = _UMBRELLA_LOC_LINE_RE.match(at_val)
        if m:
            coords_by_file.setdefault((src, m.group(1).strip()), []).append(int(m.group(2)))
        else:
            coords_by_file.setdefault((src, at_val), []).append(None)

    if len(coords_by_file) >= 2:
        return True, f"distinct locations {sorted(k[1] for k in coords_by_file)}"
    for (_, fpath), lines in coords_by_file.items():
        nums = [n for n in lines if n is not None]
        if len(nums) >= 2 and (max(nums) - min(nums) > 10):
            return True, f"non-adjacent lines in {fpath} ({min(nums)}..{max(nums)}, gap > 10)"

    text_coords: dict[str, list[int]] = {}
    for m in _UMBRELLA_TEXT_REF_RE.finditer(f"{topic}\n{reason}"):
        text_coords.setdefault(m.group(1), []).append(int(m.group(2)))
    if len(text_coords) >= 2:
        return True, f"distinct file:line refs in prose {sorted(text_coords)}"
    for fpath, nums in text_coords.items():
        if len(nums) >= 2 and (max(nums) - min(nums) > 10):
            return (
                True,
                f"non-adjacent file:line refs in prose for {fpath} ({min(nums)}..{max(nums)})",
            )
    return False, ""


def check_umbrella_discrepancy(
    project_root: Path,
    *,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
) -> list[LintIssue]:
    """Fail if a ``code_defect`` lacks locations or spans non-adjacent locations without judgement (#4126)."""
    from bathos.config import default_catalog_dir
    from bathos.parity.discrepancy import (
        DISCREPANCY_SUFFIX,
        DiscrepancyError,
        load_discrepancies,
        normalize_locations,
    )
    from bathos.parity.g21 import resolve_test_run_actor
    from bathos.parity.judgement import (
        JudgementError,
        validate_recorded_judgement,
        validate_recorded_judgement_without_actor_check,
    )
    from bathos.parity.store import resolve_parity_store
    from bathos.query import get_run

    issues: list[LintIssue] = []
    if not project_root.is_dir():
        return issues

    store_path: Path | None = None
    try:
        res = resolve_parity_store(explicit=parity_store, start_dir=project_root)
        if res.path is not None and res.path.is_dir():
            store_path = res.path
    except Exception:
        store_path = Path(parity_store) if parity_store is not None else None

    cat_path = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    if not cat_path.is_dir():
        cat_path = None

    disc_files = sorted(iter_project_files(project_root, DISCREPANCY_SUFFIX))
    for dpath in disc_files:
        try:
            _, doc = load_discrepancies(dpath)
        except DiscrepancyError as exc:
            issues.append(
                LintIssue(
                    path=dpath,
                    directory="parity",
                    issue="discrepancy_parse_error",
                    severity=IssueSeverity.ERROR,
                    detail=str(exc),
                )
            )
            continue

        for entry in doc.get("discrepancy", ()):
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("kind") or "").strip() != "code_defect":
                continue
            did = str(entry.get("id") or "<unknown>").strip()
            locs = normalize_locations(entry.get("locations"))
            if not locs:
                issues.append(
                    LintIssue(
                        path=dpath,
                        directory="parity",
                        issue="code_defect_no_locations",
                        severity=IssueSeverity.ERROR,
                        detail=f"CODE_DEFECT_NO_LOCATIONS: discrepancy {did!r} (kind='code_defect') has no [[discrepancy.locations]]",
                    )
                )
                continue

            is_umbrella, reason_detail = _has_non_adjacent_refs(
                locs,
                str(entry.get("topic") or ""),
                str(entry.get("reason") or ""),
            )
            if not is_umbrella:
                continue

            jid = str(entry.get("judgement_id") or "").strip()
            waived = False
            if jid and store_path is not None:
                test_actor = None
                if cat_path is not None:
                    for rk in ("our_test_run_id", "reproduction_run_id"):
                        rid = str(entry.get(rk) or "").strip()
                        if not rid:
                            continue
                        with suppress(Exception):
                            r_obj = get_run(
                                rid,
                                catalog_dir=cat_path,
                                allow_cool_fallback=True,
                                include_superseded=True,
                            )
                            test_actor = resolve_test_run_actor(r_obj)
                            if test_actor is not None:
                                break
                try:
                    if test_actor is not None:
                        validate_recorded_judgement(
                            store_path,
                            jid,
                            "resolve_discrepancy",
                            not_actor=test_actor,
                        )
                    else:
                        validate_recorded_judgement_without_actor_check(
                            store_path,
                            jid,
                            "resolve_discrepancy",
                        )
                    waived = True
                except JudgementError:
                    waived = False
            if not waived:
                issues.append(
                    LintIssue(
                        path=dpath,
                        directory="parity",
                        issue="parity_umbrella_discrepancy",
                        severity=IssueSeverity.ERROR,
                        detail=(
                            f"PARITY_UMBRELLA_DISCREPANCY: discrepancy {did!r} combines {reason_detail}; "
                            "split into separate defect entries or waive with a resolve_discrepancy judgement"
                        ),
                    )
                )
    return issues


_COMPARATIVE_REF_COL_RE = re.compile(
    r"\b(?:ref|reference|baseline|contrast|delta|diff)_[a-zA-Z0-9_]*\b"
)
_NUMERIC_CMP_RE = re.compile(r"(?:<=|>=|<|>)\s*-?\d+(?:\.\d+)?")


def _is_comparative_or_stochastic_sidecar(sidecar: Any) -> bool:
    if getattr(sidecar, "deterministic", False):
        return False
    if getattr(sidecar, "differential", None) is not None:
        return True
    if getattr(sidecar, "stochastic", False):
        return True
    if getattr(sidecar, "kind", None) is None or sidecar.kind.value != "experiment":
        return False
    for spec in (getattr(sidecar, "outcomes", None) or {}).values():
        cond = str(getattr(spec, "condition", "") or "")
        if not cond or not _NUMERIC_CMP_RE.search(cond):
            continue
        if _COMPARATIVE_REF_COL_RE.search(cond):
            return True
    return False


def check_single_seed_contrast_scatter(project_root: Path) -> list[LintIssue]:
    """Fail if comparative/stochastic sidecars lack multi-seed or cited dispersion (#7096 P3)."""
    from bathos.sidecar import parse_sidecar

    issues: list[LintIssue] = []
    if not project_root.is_dir():
        return issues

    for sidecar_path in iter_project_sidecars(project_root):
        if sidecar_path.name == ".bth.toml":
            continue
        try:
            sidecar = parse_sidecar(sidecar_path)
        except Exception:
            continue
        if not _is_comparative_or_stochastic_sidecar(sidecar):
            continue

        n_seeds = getattr(sidecar, "provenance_n_seeds", None)
        has_multi_seed = isinstance(n_seeds, int) and not isinstance(n_seeds, bool) and n_seeds >= 2
        has_dispersion = bool(
            getattr(sidecar, "provenance_scatter_ref", "")
            or getattr(sidecar, "provenance_sigma_est", None) is not None
            or getattr(sidecar, "provenance_se_est", None) is not None
        )
        if not (has_multi_seed or has_dispersion):
            issues.append(
                LintIssue(
                    path=sidecar_path,
                    directory="design",
                    issue="single_seed_contrast_unscattered",
                    severity=IssueSeverity.ERROR,
                    detail=(
                        "SINGLE_SEED_CONTRAST_UNSCATTERED: comparative or stochastic sidecar "
                        "requires [provenance].n_seeds >= 2 or cited dispersion "
                        "(scatter_ref, sigma_est, or se_est), unless [experiment].deterministic = true"
                    ),
                )
            )
    return issues
