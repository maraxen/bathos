"""Durable git provenance -- thin shim over cisternal.provenance.durable.

The worktree-snapshot / durable-ref / tracked-manifest mechanism (design
rationale in the original module's docstring, preserved verbatim below)
moved to `cisternal.provenance.durable`, generalized so `provenance_paths`,
ref prefixes, and the manifest path are caller-supplied rather than
hardcoded. This module supplies bathos's own values for those and
re-exports everything with the exact same public names/signatures bathos's
own callers (`runner.py`, `cli.py`, this module's test suite) already use --
no behavior change.

---

Make a run's git provenance durable, not merely recorded.

`bathos.git` captures WHAT the repo looked like. This module makes that capture survive, which is a
separate problem and the one that actually fails in practice.

Motivating measurement (tev_design catalog, 2026-08-18): `git_hash` was populated on 345/345 runs --
capture is not the gap -- but only 40.6% of those hashes still resolved to a commit, and 92.2% of
runs executed on a DIRTY tree. So the median run recorded a clean-looking hash describing a tree that
never existed, and two runs in five cited a commit that is simply gone.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from cisternal.provenance.durable import (
    DEFAULT_MAX_SNAPSHOT_BYTES,
    SNAPSHOT_FULL,
    SNAPSHOT_METADATA_ONLY,
    SNAPSHOT_NONE,
    ImportReport,
    PinResult,
    SnapshotResult,
    pin_result_as_dict,  # re-exported unchanged
    ref_resolves,  # re-exported unchanged
    repo_root,  # re-exported unchanged
    snapshot_worktree,  # re-exported unchanged
    snapshot_worktree_detailed,  # re-exported unchanged
    update_ref,  # re-exported unchanged
)
from cisternal.provenance.durable import append_manifest as _append_manifest
from cisternal.provenance.durable import export_bundle as _export_bundle
from cisternal.provenance.durable import ignored_declared_paths as _ignored_declared_paths
from cisternal.provenance.durable import import_bundles as _import_bundles
from cisternal.provenance.durable import manifest_candidates as _manifest_candidates
from cisternal.provenance.durable import manifest_entry as _manifest_entry
from cisternal.provenance.durable import pin_run as _pin_run
from cisternal.provenance.durable import uncommitted_diff_for_run as _uncommitted_diff_for_run

RUN_REF_PREFIX = "refs/bathos/runs"
WIP_REF_PREFIX = "refs/bathos/wip"
MANIFEST_RELPATH = Path(".bth") / "refs" / "manifest.jsonl"

# The authored-document mutation ledger, kept separate from the run manifest above: they
# answer different questions (which tree did this RUN execute against, versus how did this
# DOCUMENT come to have these bytes) and are appended by different code paths at different
# times. Sharing one file would interleave them for no benefit and complicate both readers.
AUTHORING_RELPATH = Path(".bth") / "refs" / "authoring.jsonl"

# Paths whose contents a run's provenance may point at, and which are therefore useless if the
# repository is configured to ignore them. `.bth/claims/` holds claim-tier pre-registrations, whose
# sha256 is the tamper anchor the Union Gate evaluates against at `campaign conclude`.
PROVENANCE_PATHS = (".bth/claims", ".bth/refs")

# Debt #1943: `.bth/refs/manifest.jsonl` is the run manifest -- `pin_run` (below) appends to
# it on literally every `bth run`, before the script under provenance ever executes. Unlike
# `.bth/refs/authoring.jsonl` (deliberately KEPT in PROVENANCE_PATHS/tracked -- its git
# history is the tamper-evidence mechanism `bathos.authoring.ledger` depends on; see that
# module's docstring and `test_the_ledger_file_lands_where_provenance_paths_expects_it`),
# nothing in this module or cisternal.provenance.durable ever commits the manifest's
# appends. So treating it as "tracked" the way the durable.py module docstring frames the
# manifest mechanism ("reviewable, diffable, recoverable from any clone") means, in
# practice, "modified-and-uncommitted starting with the second run, forever" -- which
# poisons the exact `git_dirty` signal this whole mechanism exists to make trustworthy. The
# manifest's own durability need is already covered by the per-run ref
# (`refs/bathos/runs/<id>`), which lives in `.git` and cares nothing about `.gitignore`.
# `.bth/claims` is unaffected: it holds authored, reviewed content (claim-tier
# pre-registrations) with its own PROVENANCE_PATHS warning path, unchanged here.
# Spec 261026 P2 / Debt #4146: canonical registry of every project-local `.bth/*` subpath
# and its provenance role.
BthPathRole = Literal[
    "committed_provenance",
    "local_bookkeeping",
    "runtime_cache",
    "forbidden_in_repo",
]


@dataclasses.dataclass(frozen=True)
class BthPathSpec:
    relpath: str
    role: BthPathRole
    ignore_line: str | None
    probe_relpath: str | None
    legacy_note: str = ""


BTH_PATH_ROLES: tuple[BthPathSpec, ...] = (
    # committed_provenance (MUST NEVER be auto-ignored)
    BthPathSpec(
        relpath=".bth/claims",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/claims/probe.claim.toml",
    ),
    BthPathSpec(
        relpath=".bth/refs/authoring.jsonl",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/refs/authoring.jsonl",
    ),
    BthPathSpec(
        relpath=".bth/findings",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/findings/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/postmortems",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/postmortems/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/instruments",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/instruments/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/closures.toml",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/closures.toml",
    ),
    BthPathSpec(
        relpath=".bth/closures",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/closures/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/closure.toml",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/closure.toml",
        legacy_note="legacy alias",
    ),
    BthPathSpec(
        relpath=".bth/avenues",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/avenues/probe.toml",
        legacy_note="legacy alias",
    ),
    BthPathSpec(
        relpath=".bth/charter.toml",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/charter.toml",
    ),
    BthPathSpec(
        relpath=".bth/verdicts",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/verdicts/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/stepback/reviews",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/stepback/reviews/probe.json",
    ),
    BthPathSpec(
        relpath=".bth/corrections",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/corrections/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/corrections.toml",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/corrections.toml",
    ),
    BthPathSpec(
        relpath=".bth/attestations",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/attestations/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/escalations",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/escalations/probe.toml",
    ),
    BthPathSpec(
        relpath=".bth/docs",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/docs/probe.md",
    ),
    BthPathSpec(
        relpath=".bth/specs",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/specs/probe.md",
    ),
    BthPathSpec(
        relpath=".bth/synthetic_recovery_ledger.json",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/synthetic_recovery_ledger.json",
    ),
    BthPathSpec(
        relpath=".bth/hooks",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/hooks/pre-commit",
    ),
    BthPathSpec(
        relpath=".bth/ARCHIVE_INDEX.md",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/ARCHIVE_INDEX.md",
    ),
    BthPathSpec(
        relpath=".bth/alias_map.toml",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/alias_map.toml",
    ),
    BthPathSpec(
        relpath=".bth/registry",
        role="committed_provenance",
        ignore_line=None,
        probe_relpath=".bth/registry/alias_map.toml",
    ),
    # local_bookkeeping (auto-ignored in .git/info/exclude before capture_run_git_state)
    BthPathSpec(
        relpath=".bth/refs/manifest.jsonl",
        role="local_bookkeeping",
        ignore_line="/.bth/refs/manifest.jsonl",
        probe_relpath=".bth/refs/manifest.jsonl",
    ),
    BthPathSpec(
        relpath=".bth/refs/.manifest.lock",
        role="local_bookkeeping",
        ignore_line="/.bth/refs/.manifest.lock",
        probe_relpath=".bth/refs/.manifest.lock",
    ),
    BthPathSpec(
        relpath=".bth/log",
        role="local_bookkeeping",
        ignore_line="/.bth/log/",
        probe_relpath=".bth/log/runs/probe.jsonl",
    ),
    BthPathSpec(
        relpath=".bth/obligations",
        role="local_bookkeeping",
        ignore_line="/.bth/obligations/",
        probe_relpath=".bth/obligations/probe.json",
    ),
    BthPathSpec(
        relpath=".bth/catalog",
        role="local_bookkeeping",
        ignore_line="/.bth/catalog/",
        probe_relpath=".bth/catalog/probe.parquet",
    ),
    BthPathSpec(
        relpath=".bth/dispatches.jsonl",
        role="local_bookkeeping",
        ignore_line="/.bth/dispatches.jsonl",
        probe_relpath=".bth/dispatches.jsonl",
    ),
    BthPathSpec(
        relpath=".bth/remote_launch",
        role="local_bookkeeping",
        ignore_line="/.bth/remote_launch",
        probe_relpath=".bth/remote_launch",
    ),
    BthPathSpec(
        relpath=".bth/archive_proposals",
        role="local_bookkeeping",
        ignore_line="/.bth/archive_proposals/",
        probe_relpath=".bth/archive_proposals/probe.json",
    ),
    # runtime_cache (auto-ignored identically to local_bookkeeping)
    BthPathSpec(
        relpath=".bth/cache",
        role="runtime_cache",
        ignore_line="/.bth/cache/",
        probe_relpath=".bth/cache/session_start.json",
    ),
    BthPathSpec(
        relpath=".bth/charter.draft.toml",
        role="runtime_cache",
        ignore_line="/.bth/charter.draft.toml",
        probe_relpath=".bth/charter.draft.toml",
    ),
    # forbidden_in_repo (registered for AST completeness; never auto-ignored or created)
    BthPathSpec(
        relpath=".bth/telemetry",
        role="forbidden_in_repo",
        ignore_line=None,
        probe_relpath=None,
        legacy_note="forbidden [outputs].roots overlap; telemetry.py writes only under ~/.bth/",
    ),
    BthPathSpec(
        relpath=".bth/parity",
        role="forbidden_in_repo",
        ignore_line=None,
        probe_relpath=None,
        legacy_note="forbidden in-repo parity store path",
    ),
    BthPathSpec(
        relpath=".bth/parity_store",
        role="forbidden_in_repo",
        ignore_line=None,
        probe_relpath=None,
        legacy_note="forbidden in-repo parity store path",
    ),
)

MANIFEST_GITIGNORE_LINES = ("/.bth/refs/manifest.jsonl", "/.bth/refs/.manifest.lock")
MANIFEST_RELPATH_LINE = MANIFEST_GITIGNORE_LINES[0]

OUTPUTS_IGNORE_LINE = "/outputs/"
BOOKKEEPING_IGNORE_LINES: tuple[str, ...] = (
    *(
        spec.ignore_line
        for spec in BTH_PATH_ROLES
        if spec.role in ("local_bookkeeping", "runtime_cache") and spec.ignore_line is not None
    ),
    "/outputs/provenance/",
)
# One representative path per line, for `git check-ignore --no-index`.
_BOOKKEEPING_PROBES: dict[str, str] = {
    **{
        spec.ignore_line: spec.probe_relpath
        for spec in BTH_PATH_ROLES
        if spec.role in ("local_bookkeeping", "runtime_cache")
        and spec.ignore_line is not None
        and spec.probe_relpath is not None
    },
    "/outputs/provenance/": "outputs/provenance/probe.json",
    OUTPUTS_IGNORE_LINE: "outputs/probe/result.json",
}

EXPORT_DIRNAME = Path("outputs") / "provenance"

__all__ = [
    "AUTHORING_RELPATH",
    "BOOKKEEPING_IGNORE_LINES",
    "BTH_PATH_ROLES",
    "BthExcludeReport",
    "BthPathRole",
    "BthPathSpec",
    "DEFAULT_MAX_SNAPSHOT_BYTES",
    "EXPORT_DIRNAME",
    "IgnoredRuleHit",
    "MANIFEST_GITIGNORE_LINES",
    "MANIFEST_RELPATH",
    "OUTPUTS_IGNORE_LINE",
    "PROVENANCE_PATHS",
    "RUN_REF_PREFIX",
    "SNAPSHOT_FULL",
    "SNAPSHOT_METADATA_ONLY",
    "SNAPSHOT_NONE",
    "WIP_REF_PREFIX",
    "ImportReport",
    "PinResult",
    "SnapshotResult",
    "append_authoring_manifest",
    "append_manifest",
    "ensure_bookkeeping_ignored",
    "ensure_manifest_ignored",
    "export_bundle",
    "ignored_committed_provenance_paths",
    "ignored_declared_paths",
    "ignored_provenance_paths",
    "import_bundles",
    "inspect_bth_excludes",
    "manifest_candidates",
    "manifest_entry",
    "pin_result_as_dict",
    "pin_run",
    "ref_resolves",
    "repo_root",
    "snapshot_worktree",
    "snapshot_worktree_detailed",
    "uncommitted_diff_for_run",
    "update_ref",
]


@dataclasses.dataclass(frozen=True)
class IgnoredRuleHit:
    """One rule match returned by ``git check-ignore -v --no-index``."""

    probe_path: str
    source: str
    line_number: int
    pattern: str
    raw_source_path: str

    @property
    def is_negation(self) -> bool:
        return self.pattern.startswith("!")


@dataclasses.dataclass(frozen=True)
class BthExcludeReport:
    """Result of inspecting ``committed_provenance`` and bookkeeping exclude rules."""

    repo_root: Path | None
    exclude_file: Path | None
    ignored_provenance: tuple[IgnoredRuleHit, ...]
    missing_bookkeeping: tuple[str, ...]
    unignorable_bookkeeping: tuple[IgnoredRuleHit, ...]

    @property
    def ok(self) -> bool:
        return (
            not self.ignored_provenance
            and not self.missing_bookkeeping
            and not self.unignorable_bookkeeping
        )


def _resolve_exclude_file(root: Path) -> Path | None:
    try:
        git_path = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if git_path.returncode != 0 or not git_path.stdout.strip():
        return None
    exclude = Path(git_path.stdout.strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    return exclude


def _run_check_ignore_verbose(root: Path, probes: Sequence[str]) -> dict[str, IgnoredRuleHit]:
    """Run one batched ``git check-ignore -v -z --no-index --stdin`` over *probes*."""
    if not probes:
        return {}
    stdin_bytes = b"".join(p.encode("utf-8") + b"\x00" for p in probes)
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-v", "-z", "--no-index", "--stdin"],
            cwd=root,
            input=stdin_bytes,
            capture_output=True,
        )
    except OSError:
        return {}
    if result.returncode not in (0, 1):
        return {}
    parts = result.stdout.decode("utf-8", errors="replace").split("\x00")
    hits: dict[str, IgnoredRuleHit] = {}
    # Each matched record is 4 NUL-terminated fields: source, linenum, pattern, pathname.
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
                src_path.resolve() if src_path.is_absolute() else (root / src_path).resolve()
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
    return hits


def inspect_bth_excludes(repo_root_path: Path, *, ignore_outputs: bool = False) -> BthExcludeReport:
    """Inspect ``.bth/`` provenance and bookkeeping exclude state in one batched git call."""
    root = repo_root(repo_root_path)
    if root is None:
        return BthExcludeReport(
            repo_root=None,
            exclude_file=None,
            ignored_provenance=(),
            missing_bookkeeping=(),
            unignorable_bookkeeping=(),
        )
    exclude_file = _resolve_exclude_file(root)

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
    hits = _run_check_ignore_verbose(root, probes)

    ignored_prov: list[IgnoredRuleHit] = []
    for spec in prov_specs:
        assert spec.probe_relpath is not None
        hit = hits.get(spec.probe_relpath)
        if hit is not None and not hit.is_negation:
            ignored_prov.append(hit)

    missing_bk: list[str] = []
    unignorable_bk: list[IgnoredRuleHit] = []
    for line in bookkeeping_lines:
        probe = _BOOKKEEPING_PROBES[line]
        hit = hits.get(probe)
        if hit is None:
            missing_bk.append(line)
        elif hit.is_negation:
            missing_bk.append(line)
            unignorable_bk.append(hit)

    return BthExcludeReport(
        repo_root=root,
        exclude_file=exclude_file,
        ignored_provenance=tuple(ignored_prov),
        missing_bookkeeping=tuple(missing_bk),
        unignorable_bookkeeping=tuple(unignorable_bk),
    )


def ignored_committed_provenance_paths(cwd: Path) -> tuple[IgnoredRuleHit, ...]:
    """Return rule hits for any ``committed_provenance`` path currently gitignored."""
    return inspect_bth_excludes(cwd).ignored_provenance


def ignored_provenance_paths(cwd: Path) -> tuple[str, ...]:
    """Return normalized ``committed_provenance`` relpaths currently gitignored."""
    probe_to_relpath = {
        spec.probe_relpath: spec.relpath
        for spec in BTH_PATH_ROLES
        if spec.role == "committed_provenance" and spec.probe_relpath is not None
    }
    out: list[str] = []
    for hit in ignored_committed_provenance_paths(cwd):
        rel = probe_to_relpath.get(hit.probe_path, hit.probe_path)
        if rel not in out:
            out.append(rel)
    return tuple(out)


def _append_exclude_lines(exclude: Path, pending: list[str]) -> None:
    """Append the lines of ``pending`` that ``exclude`` lacks, without ever truncating the file.

    SLURM array tasks start together and each runs this, so the read-modify-write is serialised with an exclusive
    flock on a sibling lock file and the new content is written to a temp file in the same directory and moved over
    ``exclude`` with ``os.replace``: a reader or a crash sees the old file or the new one, never a half-written
    file, and one task cannot overwrite another's append or the user's own lines.
    """
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with open(exclude.with_name(exclude.name + ".bth-lock"), "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            present = set(existing.splitlines())
            missing = [line for line in pending if line not in present]
            if not missing:
                return
            new_text = existing
            if new_text and not new_text.endswith("\n"):
                new_text += "\n"
            new_text += "".join(f"{line}\n" for line in missing)
            tmp = exclude.with_name(f".{exclude.name}.{os.getpid()}.tmp")
            try:
                tmp.write_text(new_text, encoding="utf-8")
                if exclude.exists():
                    os.chmod(tmp, exclude.stat().st_mode & 0o7777)
                os.replace(tmp, exclude)
            finally:
                tmp.unlink(missing_ok=True)
        finally:
            fcntl.flock(guard, fcntl.LOCK_UN)


def ensure_bookkeeping_ignored(
    repo_root_path: Path, *, ignore_outputs: bool = False
) -> dict[str, bool]:
    """Best-effort: make sure each bookkeeping path is ignored before `bth run` writes to it.

    Covers projects initialized before `bth init` ignored these paths
    (`bathos.init._ensure_gitignore_entries`). `bth run` must not edit the tracked `.gitignore`
    itself -- that edit would dirty the very tree whose cleanliness it is protecting -- so the
    patterns go into the repository's local, untracked exclude file
    (`git rev-parse --git-path info/exclude`, shared by every linked worktree). For each path in
    `BOOKKEEPING_IGNORE_LINES` (plus `/outputs/` when `ignore_outputs`), git is asked whether a
    representative file is ignored, ignoring the index; only the lines whose path is NOT already
    ignored are appended, so one already-ignored path never hides the others (the early-return
    this replaces skipped them all). Git is then asked again, since a `!` negation in
    `.gitignore` (which outranks info/exclude) can defeat an appended line.

    Lock files are deliberately not ignored: a materialized lock must be committable without
    `add -f`. A TRACKED path is not made clean by an ignore rule; `bth lock untrack` covers that.

    Never raises -- provenance bookkeeping must not be able to fail a run (see this module's
    docstring). Returns `{exclude line: ignored after the call}`; a False entry means "hygiene
    for that path is degraded" (the caller should warn, not abort). Outside a repo: `{}`.
    """
    root = repo_root(repo_root_path)
    if root is None:
        return {}

    lines = (*BOOKKEEPING_IGNORE_LINES, *((OUTPUTS_IGNORE_LINE,) if ignore_outputs else ()))
    probe_map = {line: _BOOKKEEPING_PROBES[line] for line in lines}
    initial_hits = _run_check_ignore_verbose(root, list(probe_map.values()))

    def _hit_is_ignored(hits: dict[str, IgnoredRuleHit], line: str) -> bool:
        hit = hits.get(probe_map[line])
        return hit is not None and not hit.is_negation

    # `/outputs/` first: when it is ignored, `/outputs/provenance/` is already covered and needs no line.
    ordered = sorted(lines, key=lambda line: line != OUTPUTS_IGNORE_LINE)
    pending = [line for line in ordered if not _hit_is_ignored(initial_hits, line)]
    if pending:
        exclude = _resolve_exclude_file(root)
        if exclude is not None:
            # best-effort; the authoritative check below still runs
            with contextlib.suppress(OSError):
                _append_exclude_lines(exclude, pending)

    final_hits = (
        _run_check_ignore_verbose(root, list(probe_map.values())) if pending else initial_hits
    )
    return {line: _hit_is_ignored(final_hits, line) for line in lines}


def ensure_manifest_ignored(cwd: Path) -> bool:
    """Thin wrapper over :func:`ensure_bookkeeping_ignored` returning only the manifest's entry.

    Kept so existing importers keep working. Note it now ensures every bookkeeping path, not just
    the manifest. Outside a repo it returns True: nothing to ignore (`pin_run` is a no-op there).
    """
    result = ensure_bookkeeping_ignored(cwd)
    if not result:
        return True
    return result[MANIFEST_RELPATH_LINE]


def ignored_declared_paths(paths: list[str] | tuple[str, ...], cwd: Path) -> tuple[str, ...]:
    return _ignored_declared_paths(paths, cwd)


def append_manifest(entry: dict, cwd: Path) -> Path | None:
    return _append_manifest(entry, cwd, MANIFEST_RELPATH)


def append_authoring_manifest(entry: dict, cwd: Path) -> Path | None:
    """Append one entry to the authored-document ledger.

    Returns None both when the append failed AND when *cwd* is not in a git repository --
    cisternal conflates the two. bathos.authoring.ledger disambiguates them; callers
    should go through that rather than reading a None here as "no repo".
    """
    return _append_manifest(entry, cwd, AUTHORING_RELPATH)


def manifest_candidates(cwd: Path) -> list[Path]:
    return _manifest_candidates(cwd, MANIFEST_RELPATH)


def manifest_entry(run_id: str, cwd: Path) -> dict | None:
    return _manifest_entry(run_id, cwd, MANIFEST_RELPATH)


def uncommitted_diff_for_run(run_id: str, cwd: Path, name_only: bool = False) -> str | None:
    return _uncommitted_diff_for_run(run_id, cwd, name_only, WIP_REF_PREFIX, MANIFEST_RELPATH)


def export_bundle(
    run_id: str, pinned_sha: str, head_sha: str, cwd: Path, export_dir: Path | None = None
) -> Path | None:
    """See cisternal.provenance.durable.export_bundle. `export_dir=None` here
    (bathos's original default) resolves to `<repo_root>/outputs/provenance`."""
    if export_dir is not None:
        target_dir = export_dir
    else:
        root = repo_root(cwd)
        target_dir = root / EXPORT_DIRNAME if root else None
    if target_dir is None:
        return None
    return _export_bundle(
        run_id, pinned_sha, head_sha, cwd, target_dir, RUN_REF_PREFIX, WIP_REF_PREFIX
    )


def import_bundles(cwd: Path, import_dir: Path | None = None) -> ImportReport:
    if import_dir is not None:
        source_dir = import_dir
    else:
        root = repo_root(cwd)
        source_dir = root / EXPORT_DIRNAME if root else None
    if source_dir is None:
        return ImportReport()
    return _import_bundles(cwd, source_dir, RUN_REF_PREFIX, WIP_REF_PREFIX, MANIFEST_RELPATH)


def pin_run(
    run_id: str,
    git_hash: str,
    git_branch: str,
    dirty: bool,
    cwd: Path,
    declared_paths: list[str] | tuple[str, ...] = (),
    max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    export_dir: Path | None = None,
) -> PinResult:
    """Durably record one run's provenance. See cisternal.provenance.durable.pin_run.

    Export triggers when `export_dir` is given, OR (bathos's original
    behavior, preserved here) when running as a SLURM job / with
    `BTH_FORCE_PROVENANCE_EXPORT` set -- in which case it defaults to
    `<repo_root>/outputs/provenance`.
    """
    is_remote = bool(
        os.environ.get("SLURM_JOB_ID") or os.environ.get("BTH_FORCE_PROVENANCE_EXPORT")
    )
    effective_export_dir = export_dir
    if effective_export_dir is None and is_remote:
        root = repo_root(cwd)
        if root is not None:
            effective_export_dir = root / EXPORT_DIRNAME

    res = _pin_run(
        run_id,
        git_hash,
        git_branch,
        dirty,
        cwd,
        declared_paths=declared_paths,
        max_snapshot_bytes=max_snapshot_bytes,
        export_dir=effective_export_dir,
        provenance_paths=(),
        run_ref_prefix=RUN_REF_PREFIX,
        wip_ref_prefix=WIP_REF_PREFIX,
        manifest_relpath=MANIFEST_RELPATH,
        identity_name="bathos",
        identity_email="bathos@localhost",
        commit_message_template="bathos worktree snapshot for run {run_id}",
    )
    return dataclasses.replace(res, ignored_provenance_paths=ignored_provenance_paths(cwd))
