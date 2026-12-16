"""Repository `.bth/` exclude hygiene diagnostics and repair (`bth doctor`)."""

from __future__ import annotations

import dataclasses
import fcntl
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from bathos.errors import RESOLUTION_HINTS, BathosErrorCode, BthDoctorError
from bathos.git_pin import (
    _BOOKKEEPING_PROBES,
    BOOKKEEPING_IGNORE_LINES,
    BTH_PATH_ROLES,
    OUTPUTS_IGNORE_LINE,
    BthExcludeReport,
    IgnoredRuleHit,
    _run_check_ignore_verbose,
    ensure_bookkeeping_ignored,
    inspect_bth_excludes,
    repo_root,
)


def _format_rule_hit(hit: IgnoredRuleHit) -> dict[str, Any]:
    source_label = hit.raw_source_path or hit.source
    return {
        "probe_path": hit.probe_path,
        "source": hit.source,
        "raw_source_path": hit.raw_source_path,
        "line_number": hit.line_number,
        "pattern": hit.pattern,
        "rule": f"{source_label}:{hit.line_number}:{hit.pattern}",
    }


def _report_to_dict(
    report: BthExcludeReport,
    *,
    fix_ignores: bool,
    dry_run: bool,
    removed_rules: list[dict[str, Any]] | None = None,
    added_lines: list[str] | None = None,
    unfixable_rules: list[dict[str, Any]] | None = None,
    backup_path: str | None = None,
) -> dict[str, Any]:
    removed = removed_rules or []
    added = added_lines or []
    unfixable = unfixable_rules or []
    ok = report.ok and not unfixable
    payload: dict[str, Any] = {
        "ok": ok,
        "validation_ok": ok,
        "in_git_repo": report.repo_root is not None,
        "repo_root": str(report.repo_root) if report.repo_root is not None else None,
        "exclude_file": str(report.exclude_file) if report.exclude_file is not None else None,
        "fix_ignores": fix_ignores,
        "dry_run": dry_run,
        "ignored_provenance": [_format_rule_hit(h) for h in report.ignored_provenance],
        "missing_bookkeeping": list(report.missing_bookkeeping),
        "unignorable_bookkeeping": [_format_rule_hit(h) for h in report.unignorable_bookkeeping],
        "removed_rules": removed,
        "added_lines": added,
        "unfixable_rules": unfixable,
        "backup_path": backup_path,
    }
    if unfixable:
        payload["error_code"] = BathosErrorCode.BTH_DOCTOR_ERROR.value
        payload["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode.BTH_DOCTOR_ERROR]
    return payload


def _inspect_with_shadow_exclude(
    root: Path,
    exclude_lines: list[str],
    *,
    ignore_outputs: bool,
) -> BthExcludeReport:
    """Evaluate exclude rules against *root* using a shadow ``info/exclude`` in a temp git dir."""
    prov_specs = [
        spec
        for spec in BTH_PATH_ROLES
        if spec.role == "committed_provenance" and spec.probe_relpath is not None
    ]
    bookkeeping_lines = (
        *BOOKKEEPING_IGNORE_LINES,
        *((OUTPUTS_IGNORE_LINE,) if ignore_outputs else ()),
    )
    probes = [spec.probe_relpath for spec in prov_specs if spec.probe_relpath is not None] + [
        _BOOKKEEPING_PROBES[line] for line in bookkeeping_lines
    ]
    with tempfile.TemporaryDirectory(prefix="bth-doctor-dry-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
        shadow_git = tmp_path / ".git"
        shadow_exclude = shadow_git / "info" / "exclude"
        shadow_resolved = str(shadow_exclude.resolve())
        shadow_exclude.parent.mkdir(parents=True, exist_ok=True)
        shadow_text = "".join(f"{ln}\n" for ln in exclude_lines)
        shadow_exclude.write_text(shadow_text, encoding="utf-8")

        stdin_bytes = b"".join(p.encode("utf-8") + b"\x00" for p in probes)
        result = subprocess.run(
            [
                "git",
                "--git-dir",
                str(shadow_git),
                "--work-tree",
                str(root),
                "check-ignore",
                "-v",
                "-z",
                "--no-index",
                "--stdin",
            ],
            cwd=root,
            input=stdin_bytes,
            capture_output=True,
        )
        hits: dict[str, IgnoredRuleHit] = {}
        if result.returncode in (0, 1):
            parts = result.stdout.decode("utf-8", errors="replace").split("\x00")
            for i in range(0, len(parts) - 3, 4):
                raw_source, line_str, pattern, pathname = parts[i : i + 4]
                if not pathname:
                    continue
                try:
                    lineno = int(line_str)
                except ValueError:
                    lineno = 0
                if raw_source:
                    src_path = Path(raw_source)
                    resolved_source = str(
                        src_path.resolve()
                        if src_path.is_absolute()
                        else (root / src_path).resolve()
                    )
                else:
                    resolved_source = ""
                hits[pathname] = IgnoredRuleHit(
                    probe_path=pathname,
                    source=resolved_source,
                    line_number=lineno,
                    pattern=pattern,
                    raw_source_path=raw_source,
                )

    # Remap hits from the shadow exclude back to a sentinel marker so caller knows it is info/exclude.
    remapped: dict[str, IgnoredRuleHit] = {}
    for k, hit in hits.items():
        if hit.source == shadow_resolved:
            remapped[k] = dataclasses.replace(
                hit,
                source="__SHADOW_EXCLUDE__",
                raw_source_path=".git/info/exclude",
            )
        else:
            remapped[k] = hit

    ignored_prov = tuple(
        remapped[spec.probe_relpath]
        for spec in prov_specs
        if spec.probe_relpath is not None
        and spec.probe_relpath in remapped
        and not remapped[spec.probe_relpath].is_negation
    )
    missing_bk: list[str] = []
    unignorable_bk: list[IgnoredRuleHit] = []
    for line in bookkeeping_lines:
        probe = _BOOKKEEPING_PROBES[line]
        hit = remapped.get(probe)
        if hit is None:
            missing_bk.append(line)
        elif hit.is_negation:
            missing_bk.append(line)
            unignorable_bk.append(hit)

    return BthExcludeReport(
        repo_root=root,
        exclude_file=None,
        ignored_provenance=ignored_prov,
        missing_bookkeeping=tuple(missing_bk),
        unignorable_bookkeeping=tuple(unignorable_bk),
    )


def _atomic_write_lines(exclude: Path, lines: list[str]) -> None:
    exclude.parent.mkdir(parents=True, exist_ok=True)
    new_text = "".join(f"{ln}\n" for ln in lines)
    tmp = exclude.with_name(f".{exclude.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(new_text, encoding="utf-8")
        if exclude.exists():
            os.chmod(tmp, exclude.stat().st_mode & 0o7777)
        os.replace(tmp, exclude)
    finally:
        tmp.unlink(missing_ok=True)


def run_doctor(
    *,
    fix_ignores: bool = False,
    dry_run: bool = False,
    ignore_outputs: bool = False,
    project_root: Path | None = None,
    raise_on_unfixable: bool = False,
) -> dict[str, Any]:
    """Inspect `.bth/` ignore rules and optionally repair `.git/info/exclude`."""
    target = project_root or Path.cwd()
    root = repo_root(target)
    if root is None:
        return {
            "ok": True,
            "validation_ok": True,
            "in_git_repo": False,
            "repo_root": None,
            "exclude_file": None,
            "fix_ignores": fix_ignores,
            "dry_run": dry_run,
            "ignored_provenance": [],
            "missing_bookkeeping": [],
            "unignorable_bookkeeping": [],
            "removed_rules": [],
            "added_lines": [],
            "unfixable_rules": [],
            "backup_path": None,
        }

    initial = inspect_bth_excludes(root, ignore_outputs=ignore_outputs)
    if not fix_ignores:
        exclude_resolved = str(initial.exclude_file.resolve()) if initial.exclude_file else ""
        unfixable = [
            _format_rule_hit(h)
            for h in initial.ignored_provenance
            if not exclude_resolved or h.source != exclude_resolved
        ] + [_format_rule_hit(h) for h in initial.unignorable_bookkeeping]
        return _report_to_dict(
            initial,
            fix_ignores=False,
            dry_run=dry_run,
            unfixable_rules=unfixable,
        )

    exclude_file = initial.exclude_file
    if exclude_file is None:
        raise BthDoctorError(f"Could not resolve .git/info/exclude for repository at {root}")
    exclude_resolved = str(exclude_file.resolve())

    removed_rules: list[dict[str, Any]] = []
    added_lines: list[str] = []
    backup_path: str | None = None

    if dry_run:
        raw_lines = (
            exclude_file.read_text(encoding="utf-8").splitlines() if exclude_file.exists() else []
        )
        indexed: list[tuple[int, str]] = list(enumerate(raw_lines, start=1))
        max_iters = max(len(indexed) + 1, 1)
        for _ in range(max_iters):
            sim_report = _inspect_with_shadow_exclude(
                root, [text for _, text in indexed], ignore_outputs=ignore_outputs
            )
            exclude_hits = [
                h for h in sim_report.ignored_provenance if h.source == "__SHADOW_EXCLUDE__"
            ]
            if not exclude_hits:
                break
            hit_linenos = sorted(
                {h.line_number for h in exclude_hits if 1 <= h.line_number <= len(indexed)},
                reverse=True,
            )
            if not hit_linenos:
                break
            hit_by_lineno = {h.line_number: h for h in exclude_hits}
            for idx_1based in hit_linenos:
                orig_lineno, text = indexed.pop(idx_1based - 1)
                h = hit_by_lineno[idx_1based]
                removed_rules.append(
                    {
                        "source": exclude_resolved,
                        "raw_source_path": h.raw_source_path,
                        "line_number": orig_lineno,
                        "pattern": text,
                        "rule": f"{h.raw_source_path}:{orig_lineno}:{text}",
                    }
                )

        # Simulate adding missing bookkeeping lines in order (without touching disk).
        bookkeeping_lines = (
            *BOOKKEEPING_IGNORE_LINES,
            *((OUTPUTS_IGNORE_LINE,) if ignore_outputs else ()),
        )
        ordered = sorted(bookkeeping_lines, key=lambda ln: ln != OUTPUTS_IGNORE_LINE)
        sim_lines = [text for _, text in indexed]
        post_remove = _inspect_with_shadow_exclude(root, sim_lines, ignore_outputs=ignore_outputs)
        present_set = set(sim_lines)
        for line in ordered:
            if line in post_remove.missing_bookkeeping and line not in present_set:
                # Re-check whether an earlier added line (e.g. /outputs/) covers /outputs/provenance/.
                if line == "/outputs/provenance/" and OUTPUTS_IGNORE_LINE in added_lines:
                    continue
                sim_lines.append(line)
                present_set.add(line)
                added_lines.append(line)

        final_report = dataclasses.replace(
            _inspect_with_shadow_exclude(root, sim_lines, ignore_outputs=ignore_outputs),
            exclude_file=exclude_file,
        )
        unfixable = [
            _format_rule_hit(h)
            for h in final_report.ignored_provenance
            if h.source != "__SHADOW_EXCLUDE__"
        ] + [_format_rule_hit(h) for h in final_report.unignorable_bookkeeping]
        res = _report_to_dict(
            final_report,
            fix_ignores=True,
            dry_run=True,
            removed_rules=removed_rules,
            added_lines=added_lines,
            unfixable_rules=unfixable,
        )
        if raise_on_unfixable and unfixable:
            rules_str = "; ".join(u["rule"] for u in unfixable)
            raise BthDoctorError(
                f"Cannot auto-fix ignore rules outside {exclude_file}: {rules_str}"
            )
        return res

    # Real mutation path: flock + .bak backup + bounded iterative removal + atomic os.replace.
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    with open(exclude_file.with_name(exclude_file.name + ".bth-lock"), "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            raw_lines = (
                exclude_file.read_text(encoding="utf-8").splitlines()
                if exclude_file.exists()
                else []
            )
            indexed = list(enumerate(raw_lines, start=1))
            bak = exclude_file.with_name(exclude_file.name + ".bak")
            backed_up = False
            max_iters = max(len(indexed) + 1, 1)
            for _ in range(max_iters):
                cur_report = inspect_bth_excludes(root, ignore_outputs=ignore_outputs)
                exclude_hits = [
                    h for h in cur_report.ignored_provenance if h.source == exclude_resolved
                ]
                if not exclude_hits:
                    break
                hit_linenos = sorted(
                    {h.line_number for h in exclude_hits if 1 <= h.line_number <= len(indexed)},
                    reverse=True,
                )
                if not hit_linenos:
                    break
                if not backed_up and exclude_file.exists():
                    shutil.copy2(exclude_file, bak)
                    backup_path = str(bak)
                    backed_up = True
                hit_by_lineno = {h.line_number: h for h in exclude_hits}
                for idx_1based in hit_linenos:
                    orig_lineno, text = indexed.pop(idx_1based - 1)
                    h = hit_by_lineno[idx_1based]
                    removed_rules.append(
                        {
                            "source": exclude_resolved,
                            "raw_source_path": h.raw_source_path,
                            "line_number": orig_lineno,
                            "pattern": text,
                            "rule": f"{h.raw_source_path}:{orig_lineno}:{text}",
                        }
                    )
                _atomic_write_lines(exclude_file, [text for _, text in indexed])
        finally:
            fcntl.flock(guard, fcntl.LOCK_UN)

    before_lines = (
        exclude_file.read_text(encoding="utf-8").splitlines() if exclude_file.exists() else []
    )
    ensure_bookkeeping_ignored(root, ignore_outputs=ignore_outputs)
    after_lines = (
        exclude_file.read_text(encoding="utf-8").splitlines() if exclude_file.exists() else []
    )
    if len(after_lines) > len(before_lines):
        added_lines = after_lines[len(before_lines) :]

    final_report = inspect_bth_excludes(root, ignore_outputs=ignore_outputs)
    unfixable = [
        _format_rule_hit(h) for h in final_report.ignored_provenance if h.source != exclude_resolved
    ] + [_format_rule_hit(h) for h in final_report.unignorable_bookkeeping]
    # Include any remaining hits on info/exclude just in case.
    for h in final_report.ignored_provenance:
        if h.source == exclude_resolved:
            unfixable.append(_format_rule_hit(h))

    if raise_on_unfixable and unfixable:
        rules_str = "; ".join(u["rule"] for u in unfixable)
        raise BthDoctorError(f"Cannot auto-fix ignore rules outside {exclude_file}: {rules_str}")

    return _report_to_dict(
        final_report,
        fix_ignores=True,
        dry_run=False,
        removed_rules=removed_rules,
        added_lines=added_lines,
        unfixable_rules=unfixable,
        backup_path=backup_path,
    )


def check_claim_path_not_ignored(
    claim_path: Path,
    workspace_root: Path,
) -> IgnoredRuleHit | None:
    """Return the matching ``IgnoredRuleHit`` if *claim_path* is gitignored, else ``None``."""
    root = repo_root(workspace_root)
    if root is None:
        return None
    try:
        rel_claim = claim_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        try:
            rel_claim = claim_path.relative_to(root).as_posix()
        except ValueError:
            rel_claim = str(claim_path)
    hit = _run_check_ignore_verbose(root, [rel_claim]).get(rel_claim)
    if hit is not None and not hit.is_negation:
        return hit
    return None
