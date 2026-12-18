"""Archive/restore script+output bundles without losing them (bathos artifact archival).

Replaces a bundle's tracked file content with a small self-describing stub (never
deletion, never an in-tree "archived/" directory -- that shape was shown to still be
grepped/read by an agent during the design pass this module implements). Untracked
output paths are packed into a ``git bundle`` instead of a raw tarball, giving the same
content-addressed integrity properties git already provides everywhere else in bathos.

Durability layers, each independently sufficient to recover from:
  1. The stub itself embeds ``pre_archive_sha`` -- ``bth restore`` needs nothing but git
     and the stub file to recover original bytes, even with no local catalog at all.
  2. A ``git notes`` entry on the stubbing commit carries the same metadata, so it
     travels with every ``git clone`` -- unlike the DuckDB catalog, which lives under
     ``~/.bth/catalog/`` and does NOT travel with a clone.
  3. The ``archived_items`` ledger (``bathos.archived_items``) is the queryable
     system-of-record, built on the same cool-fragment/warm-fold substrate as
     ``bathos.trust_ledger``.
  4. ``.bth/ARCHIVE_INDEX.md`` is a generated, git-tracked flat index -- greppable by an
     agent with no bathos tooling at all, regenerated on every archive/restore.

Lint (``bathos.linter.check_archival_candidates``) only ever PROPOSES a candidate; only
this module's ``archive_experiment_bundle`` actually mutates the tree, and only when
called explicitly.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from bathos.archived_items import (
    ArchivedItemRecord,
    append_archived_item_record,
    latest_status,
)
from bathos.errors import RestoreConflictError
from bathos.git import capture_git_state
from bathos.sidecar import find_sidecar
from bathos.telemetry import event

logger = logging.getLogger(__name__)

_STUB_MARKER = "ARCHIVED by bathos artifact_archive"
_BUNDLES_SUBDIR = "archive_bundles"


class ArchiveError(Exception):
    pass


class DirtyTreeError(ArchiveError):
    """Raised when a bundle path has uncommitted changes -- refuse to overwrite work."""


class ArtifactNotFoundError(ArchiveError):
    """Raised when a script path doesn't exist, or an item id has no archived_items ledger
    record AND no stub_path was given to recover it from a stub file's own embedded
    metadata (the fresh-clone / no-local-catalog durability path)."""


class BundleNotFoundError(ArchiveError):
    """Raised when a ledger record references an untracked-output git bundle file that is
    missing or unreadable on this machine."""


@dataclass
class ArchivedItem:
    id: str
    project_slug: str
    kind: str
    paths: list[str]
    pre_archive_sha: str
    stub_commit_sha: str
    verdict: str
    reason: str
    superseded_by: str
    bundle_sha256: str = ""
    bundle_path: str = ""
    archived_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class RestoreResult:
    id: str
    restored_paths: list[str]
    restore_commit_sha: str


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=check,
    )


def _tracked_paths(project_root: Path, paths: list[Path]) -> list[Path]:
    """Which of `paths` are tracked by git (vs. never added)."""
    if not paths:
        return []
    result = _run_git(
        ["ls-files", "--error-unmatch", *[str(p) for p in paths]],
        cwd=project_root,
        check=False,
    )
    tracked_rel = set(result.stdout.splitlines())
    tracked = []
    for p in paths:
        try:
            rel = str(p.resolve().relative_to(project_root.resolve()))
        except ValueError:
            continue
        if rel in tracked_rel:
            tracked.append(p)
    return tracked


def _refuse_if_dirty(project_root: Path, paths: list[Path]) -> None:
    if not paths:
        return
    result = _run_git(
        ["status", "--porcelain", "--", *[str(p) for p in paths]],
        cwd=project_root,
        check=False,
    )
    # `??` (untracked) is expected and fine -- output paths that were never `git add`ed are
    # exactly the ones this module packs into a bundle rather than stubbing in place. Only a
    # TRACKED path with uncommitted modifications is a genuine "would clobber unsaved work"
    # refusal; treating untracked-ness itself as dirty would make the whole bundle path
    # (packing legitimately-untracked outputs) permanently unreachable.
    dirty_lines = [line for line in result.stdout.splitlines() if not line.startswith("??")]
    if dirty_lines:
        raise DirtyTreeError(
            "Refusing to archive: uncommitted changes on bundle path(s):\n" + "\n".join(dirty_lines)
        )


def _normalize_output_paths(paths: object) -> list[str]:
    """Decode catalog `output_paths` from list/tuple or a JSON/CSV VARCHAR payload."""
    if paths is None:
        return []
    if isinstance(paths, str):
        raw = paths.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return [str(p) for p in parsed if p]
        if "," in raw:
            return [part.strip() for part in raw.split(",") if part.strip()]
        return [raw]
    if isinstance(paths, (list, tuple)):
        return [str(p) for p in paths if p]
    return []


def _tracked_output_paths_for_script(
    catalog_dir: Path, project_slug: str, script_sha256: str
) -> list[str]:
    """Output paths recorded on any run whose script_sha256 matches, deduplicated."""
    from bathos.index import catalog_readable, connect_read

    if not catalog_readable(catalog_dir) or not script_sha256:
        return []
    try:
        con = connect_read(catalog_dir, read_only=True)
        try:
            rows = con.execute(
                "SELECT output_paths FROM runs WHERE script_sha256 = ? AND project_slug = ?",
                [script_sha256, project_slug],
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    seen: set[str] = set()
    for (paths,) in rows:
        for p in _normalize_output_paths(paths):
            seen.add(p)
    return sorted(seen)


def _stub_content(
    item_id: str,
    project_slug: str,
    verdict: str,
    reason: str,
    superseded_by: str,
    pre_archive_sha: str,
    is_python: bool = False,
) -> str:
    """A short, self-describing comment-block stub.

    Deliberately a plain '#'-comment block for non-Python text files (.bth.toml,
    .slurm, ...) rather than a kind-specific format (e.g. a parseable [archived] TOML
    table for sidecars) -- a stubbed .bth.toml that still parsed as a valid sidecar table
    would risk being picked up by bathos.sidecar.parse_sidecar as if it were live, which
    is exactly the "wrong live default" danger this whole design exists to avoid.
    For .py files, appends a RuntimeError so executing a stubbed script fails loudly
    with a non-zero exit code instead of silently exiting 0.

    Embeds project_slug (not just pre_archive_sha) so restore_archived_item's stub_path
    fallback can record the real project_slug on its "restored" ledger event instead of a
    placeholder -- a wrong project_slug written to the shared archived_items ledger would
    misattribute the item under check_archival_candidates's per-project scoping.
    """
    lines = [
        f"# {_STUB_MARKER} (item_id={item_id})",
        "# bathos:archived",
        f"# project_slug: {project_slug}",
        f"# verdict: {verdict}",
        f"# reason: {reason}",
        f"# superseded_by: {superseded_by or '(unset)'}",
        f"# pre_archive_sha: {pre_archive_sha}",
        f"# restore: bth restore {item_id}",
    ]
    if is_python:
        lines.append(
            f"raise RuntimeError(\"This script was archived by bathos; run 'bth restore --item-id {item_id}' to restore it.\")"
        )
    return "\n".join(lines) + "\n"


def parse_stub(path: Path) -> dict[str, str] | None:
    """Parse a stub file's embedded metadata, or None if `path` is not a stub.

    This is the durability fallback restore_archived_item uses when the warm catalog is
    unavailable (fresh clone, no local ~/.bth/catalog/) -- the stub is self-describing by
    design, not just a pointer to a database row.
    """
    try:
        text = path.read_text()
    except OSError:
        return None
    if _STUB_MARKER not in text:
        return None
    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        if not raw_line.lstrip().startswith("#"):
            continue
        line = raw_line.lstrip("#").strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    marker_line = next((ln for ln in text.splitlines() if _STUB_MARKER in ln), "")
    if "item_id=" in marker_line:
        fields["item_id"] = marker_line.split("item_id=", 1)[1].rstrip(")").strip()
    return fields


def archive_experiment_bundle(
    project_root: Path,
    script_path: Path,
    catalog_dir: Path,
    project_slug: str,
    verdict: str,
    reason: str,
    superseded_by: str = "",
    archived_by: str = "agent",
    dry_run: bool = False,
    commit: bool = True,
    item_id: str | None = None,
    extra_paths: list[Path] | None = None,
) -> ArchivedItem:
    """Archive a script + its sidecar + its tracked output paths.

    Refuses if any bundle path has uncommitted changes. Tracked paths are overwritten with
    a stub and committed; untracked paths are packed into a git bundle. See module
    docstring for the four independent durability layers this writes.
    """
    project_root = project_root.resolve()
    script_path = script_path.resolve()
    if not script_path.exists():
        raise ArtifactNotFoundError(f"Script not found: {script_path}")

    if item_id is None:
        item_id = str(uuid.uuid4())
    sidecar_path = find_sidecar(script_path)
    script_sha256 = _sha256_file(script_path)

    bundle_paths: list[Path] = [script_path]
    if sidecar_path is not None:
        bundle_paths.append(sidecar_path)
    if extra_paths:
        for ep in extra_paths:
            ep_res = ep.resolve()
            if ep_res.exists() and ep_res not in bundle_paths:
                bundle_paths.append(ep_res)

    output_rel_paths = _tracked_output_paths_for_script(catalog_dir, project_slug, script_sha256)
    output_paths = [
        (project_root / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
        for rel in output_rel_paths
    ]
    existing_output_paths = [p for p in output_paths if p.exists() and p not in bundle_paths]
    bundle_paths.extend(existing_output_paths)

    _refuse_if_dirty(project_root, bundle_paths)

    tracked = _tracked_paths(project_root, bundle_paths)
    untracked = [p for p in bundle_paths if p not in tracked]

    if dry_run:
        return ArchivedItem(
            id=item_id,
            project_slug=project_slug,
            kind="experiment",
            paths=[str(p.relative_to(project_root)) for p in bundle_paths],
            pre_archive_sha=capture_git_state(project_root).hash,
            stub_commit_sha="",
            verdict=verdict,
            reason=reason,
            superseded_by=superseded_by,
        )

    pre_archive_sha = capture_git_state(project_root).hash

    for p in tracked:
        stub = _stub_content(
            item_id,
            project_slug,
            verdict,
            reason,
            superseded_by,
            pre_archive_sha,
            is_python=(p.suffix == ".py"),
        )
        p.write_text(stub)

    bundle_sha256 = ""
    bundle_rel_path = ""
    if untracked:
        bundles_dir = catalog_dir / _BUNDLES_SUBDIR / project_slug
        bundles_dir.mkdir(parents=True, exist_ok=True)
        bundle_target = bundles_dir / f"{item_id}.bundle"
        _build_untracked_bundle(untracked, project_root, bundle_target)
        bundle_sha256 = _sha256_file(bundle_target)
        bundle_rel_path = str(bundle_target)
        for p in untracked:
            p.unlink()

    stub_commit_sha = ""
    if tracked:
        _run_git(["add", *[str(p) for p in tracked]], cwd=project_root)
        if commit:
            commit_msg = (
                f"archive: stub {script_path.name} (item_id={item_id})\n\n"
                f"verdict: {verdict}\nreason: {reason}\nsuperseded_by: {superseded_by or '(unset)'}"
            )
            _run_git(["commit", "-m", commit_msg], cwd=project_root)
            stub_commit_sha = _run_git(["rev-parse", "HEAD"], cwd=project_root).stdout.strip()

            notes_payload = json.dumps(
                {
                    "item_id": item_id,
                    "verdict": verdict,
                    "reason": reason,
                    "superseded_by": superseded_by,
                    "pre_archive_sha": pre_archive_sha,
                    "paths": [str(p.relative_to(project_root)) for p in tracked],
                }
            )
            _run_git(
                ["notes", "--ref=bathos-archive", "add", "-m", notes_payload, stub_commit_sha],
                cwd=project_root,
                check=False,  # non-fatal: notes are a durability bonus, not the source of truth
            )

    matched_run_ids: list[str] = []
    from bathos.index import catalog_readable, connect_read

    if catalog_readable(catalog_dir):
        with contextlib.suppress(Exception):
            con = connect_read(catalog_dir, read_only=True)
            try:
                script_rel = str(script_path.relative_to(project_root))
                rows = con.execute(
                    "SELECT id FROM runs WHERE (script_sha256 = ? OR command LIKE ?) AND project_slug = ?",
                    [script_sha256, f"%{script_rel}%", project_slug],
                ).fetchall()
                matched_run_ids = [r[0] for r in rows]
            finally:
                con.close()

    all_rel_paths = [str(p.relative_to(project_root)) for p in bundle_paths]

    record = ArchivedItemRecord(
        id=item_id,
        project_slug=project_slug,
        event="archived",
        kind="experiment",
        paths=all_rel_paths,
        pre_archive_sha=pre_archive_sha,
        stub_commit_sha=stub_commit_sha,
        verdict=verdict,
        reason=reason,
        superseded_by=superseded_by,
        bundle_sha256=bundle_sha256,
        bundle_path=bundle_rel_path,
        archived_by=archived_by,
        script_sha256=script_sha256,
        run_ids=matched_run_ids,
    )
    append_archived_item_record(record, catalog_dir, cwd=project_root)
    if commit:
        _regenerate_index(project_root, catalog_dir, project_slug=project_slug)

    event(
        "archive.artifact_archived",
        id=item_id,
        project_slug=project_slug,
        paths=all_rel_paths,
        verdict=verdict,
    )

    return ArchivedItem(
        id=item_id,
        project_slug=project_slug,
        kind="experiment",
        paths=all_rel_paths,
        pre_archive_sha=pre_archive_sha,
        stub_commit_sha=stub_commit_sha,
        verdict=verdict,
        reason=reason,
        superseded_by=superseded_by,
        bundle_sha256=bundle_sha256,
        bundle_path=bundle_rel_path,
    )


def _build_untracked_bundle(paths: list[Path], project_root: Path, bundle_target: Path) -> None:
    """Pack untracked paths into a git bundle: init a throwaway repo scoped to just these
    files, commit, and bundle it. Gives the same content-addressed integrity as everything
    else in bathos, instead of a raw tarball + separate checksum scheme."""
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "scratch_repo"
        scratch.mkdir()
        for p in paths:
            rel = p.relative_to(project_root)
            dest = scratch / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)

        _run_git(["init", "-q"], cwd=scratch)
        # This is a throwaway repo scoped to just the bundle contents, never the user's own
        # repo -- fixed local identity avoids depending on a global git config existing
        # (CI runners commonly have none, unlike a researcher's own configured machine).
        _run_git(["config", "user.email", "bathos-archive@localhost"], cwd=scratch)
        _run_git(["config", "user.name", "bathos artifact_archive"], cwd=scratch)
        _run_git(["add", "-A"], cwd=scratch)
        _run_git(["commit", "-q", "-m", "archived output bundle"], cwd=scratch)
        _run_git(["bundle", "create", str(bundle_target), "--all"], cwd=scratch)


def _regenerate_index(
    project_root: Path,
    catalog_dir: Path,
    project_slug: str | None = None,
) -> None:
    """Regenerate the git-tracked, greppable flat index at .bth/ARCHIVE_INDEX.md.

    Generated artifact, like .praxia/docs/INDEX.md elsewhere -- never hand-edited,
    rebuilt in full from the archived_items ledger on every archive/restore.
    """
    from bathos.config import find_project_config, load_project_config
    from bathos.index import catalog_readable, connect_read

    if not project_slug or project_slug == "unknown":
        cfg_file = find_project_config(project_root)
        if cfg_file is not None and cfg_file.is_file():
            with contextlib.suppress(Exception):
                cfg = load_project_config(cfg_file)
                if cfg and cfg.slug:
                    project_slug = cfg.slug
        if not project_slug or project_slug == "unknown":
            project_slug = project_root.name

    index_dir = project_root / ".bth"
    index_dir.mkdir(parents=True, exist_ok=True)
    index_path = index_dir / "ARCHIVE_INDEX.md"

    rows: list[tuple] = []
    if catalog_readable(catalog_dir):
        con = connect_read(catalog_dir, read_only=True)
        try:
            rows = con.execute(
                "SELECT id, event, kind, paths, verdict, reason, superseded_by, recorded_at "
                "FROM archived_items WHERE project_slug IN (?, 'unknown') ORDER BY recorded_at ASC",
                [project_slug],
            ).fetchall()
        finally:
            con.close()

    latest_by_id: dict[str, tuple] = {}
    for row in rows:
        latest_by_id[row[0]] = row  # ORDER BY recorded_at ASC -> last write wins per id

    lines = [
        "# Archived items (generated -- do not hand-edit; regenerated by bth archive-artifact/restore)",
        "",
    ]
    for (
        item_id,
        event_name,
        kind,
        paths_json,
        verdict,
        reason,
        superseded_by,
        recorded_at,
    ) in sorted(latest_by_id.values(), key=lambda r: r[7]):
        try:
            paths = json.loads(paths_json) if paths_json else []
        except (TypeError, ValueError):
            paths = []
        status = "RESTORED" if event_name == "restored" else "ARCHIVED"
        lines.append(
            f"- [{status}] {recorded_at[:10]} `{item_id}` ({kind}) {', '.join(paths)} — "
            f"verdict: {verdict}; reason: {reason}; superseded_by: {superseded_by or '(unset)'}; "
            f"restore: `bth restore {item_id}`"
        )
    index_path.write_text("\n".join(lines) + "\n")


def restore_archived_item(
    project_root: Path,
    item_id: str,
    catalog_dir: Path,
    restored_by: str = "agent",
    dry_run: bool = False,
    stub_path: Path | None = None,
) -> RestoreResult:
    """Restore a previously archived bundle: recover tracked paths from git history,
    unbundle untracked ones, commit the restoration, and append a 'restored' ledger record.

    Falls back to parsing `stub_path`'s own embedded pre_archive_sha when the warm catalog
    has no record for item_id (fresh clone, no local ~/.bth/catalog/) -- this is why the SHA
    lives in the stub itself and not only in the ledger. Without the ledger only the single
    stub file pointed at can be recovered (there is no bundle-wide manifest without it) --
    restore each stub in a multi-file bundle individually in that case.
    """
    project_root = project_root.resolve()
    record = latest_status(catalog_dir, item_id)

    if record is not None and record.event == "restored":
        raise ArchiveError(f"Item {item_id} was already restored at {record.recorded_at}")

    if record is not None:
        pre_archive_sha = record.pre_archive_sha
        paths = record.paths
        bundle_path = record.bundle_path
        project_slug = record.project_slug
        kind = record.kind
        verdict = record.verdict
        reason = record.reason
        superseded_by = record.superseded_by
        bundle_sha256 = record.bundle_sha256
    elif stub_path is not None:
        stub_path = stub_path.resolve()
        parsed = parse_stub(stub_path)
        if parsed is None:
            raise ArtifactNotFoundError(f"{stub_path} is not a bathos archive stub")
        if parsed.get("item_id") != item_id:
            raise ArtifactNotFoundError(
                f"Stub at {stub_path} has item_id={parsed.get('item_id')!r}, expected {item_id!r}"
            )
        pre_archive_sha = parsed["pre_archive_sha"]
        paths = [str(stub_path.relative_to(project_root))]
        bundle_path = ""
        # Older stubs (written before project_slug was added to _stub_content) fall back
        # to "unknown" -- new stubs carry the real slug so the "restored" ledger event
        # below doesn't misattribute the item under check_archival_candidates's
        # project_slug-scoped query.
        project_slug = parsed.get("project_slug") or "unknown"
        kind = "experiment"
        verdict = parsed.get("verdict", "")
        reason = parsed.get("reason", "")
        superseded_by = parsed.get("superseded_by", "")
        if superseded_by == "(unset)":
            superseded_by = ""
        bundle_sha256 = ""
    else:
        raise ArtifactNotFoundError(
            f"No archived_items record for {item_id} in {catalog_dir} and no stub_path given "
            "-- pass the path to one of the stub files bth archive-artifact wrote (its own "
            "embedded pre_archive_sha recovers it without the ledger)"
        )

    if dry_run:
        return RestoreResult(id=item_id, restored_paths=paths, restore_commit_sha="")

    # Bundle restore FIRST, tracked-path git-show restore SECOND -- deliberately, so a
    # missing/corrupt bundle raises before any bytes are written to project_root at all.
    # The tracked-path loop below cannot itself fail (a non-zero `git show` just means
    # "this path was untracked", not an error). This closes the FIRST partial-write window
    # (a missing bundle used to leave already-restored tracked files silently reverted on
    # disk); it does not make the whole function atomic -- the commit/ledger tail below is
    # still fallible and is handled separately (idempotent retry + a registered exception
    # type, not a bare try/except silence).
    bundle_restored: list[Path] = []
    bundle_items_bytes: dict[str, bytes] = {}
    if bundle_path:
        bundle_file = Path(bundle_path)
        if not bundle_file.exists():
            raise BundleNotFoundError(f"Archive bundle not found on disk: {bundle_path}")
        import tempfile

        if str(bundle_file).endswith(".tar.zst") or str(bundle_file).endswith(".zst"):
            import tarfile

            import zstandard

            with tempfile.TemporaryDirectory() as tmp:
                extract_dir = Path(tmp) / "tar_extract"
                extract_dir.mkdir()
                with (
                    open(bundle_file, "rb") as raw,
                    zstandard.ZstdDecompressor().stream_reader(raw) as zr,
                    tarfile.open(fileobj=zr, mode="r|") as tar,
                ):
                    tar.extractall(extract_dir, filter="data")
                for item in sorted(extract_dir.rglob("*")):
                    if not item.is_file():
                        continue
                    rel_str = str(item.relative_to(extract_dir))
                    if kind == "doc":
                        target_path = paths[0] if (paths and paths[0]) else None
                        if not target_path:
                            # Try paired manifest .md next to .tar.zst bundle
                            manifest_candidate = bundle_file.with_name(
                                bundle_file.name.removesuffix(".tar.zst").removesuffix(".zst")
                                + ".md"
                            )
                            if manifest_candidate.is_file():
                                try:
                                    from bathos.doc_store import parse_doc_frontmatter

                                    m_meta, _, _ = parse_doc_frontmatter(
                                        manifest_candidate.read_text(encoding="utf-8")
                                    )
                                    target_path = m_meta.get("source")
                                except Exception as exc:
                                    logger.debug(
                                        "Could not parse manifest frontmatter %s: %s",
                                        manifest_candidate,
                                        exc,
                                    )
                        if target_path and (
                            rel_str == Path(target_path).name or rel_str == Path(rel_str).name
                        ):
                            rel_str = target_path
                    bundle_items_bytes[rel_str] = item.read_bytes()
        else:
            with tempfile.TemporaryDirectory() as tmp:
                clone_dir = Path(tmp) / "bundle_clone"
                clone_result = _run_git(
                    ["clone", "-q", str(bundle_file), str(clone_dir)], cwd=project_root, check=False
                )
                if clone_result.returncode != 0:
                    raise BundleNotFoundError(
                        f"Failed to clone archive bundle {bundle_path}: {clone_result.stderr}"
                    )
                for item in sorted(clone_dir.rglob("*")):
                    if not item.is_file():
                        continue
                    rel = item.relative_to(clone_dir)
                    if rel.parts and rel.parts[0] == ".git":
                        continue
                    bundle_items_bytes[str(rel)] = item.read_bytes()

    tracked_items_bytes: dict[str, bytes] = {}
    for rel in paths:
        show = subprocess.run(
            ["git", "show", f"{pre_archive_sha}:{rel}"],
            cwd=project_root,
            capture_output=True,
            check=False,
        )
        if show.returncode == 0:
            tracked_items_bytes[rel] = show.stdout

    # Pre-check all candidate items for conflicts before writing anything
    all_targets_bytes = {**bundle_items_bytes, **tracked_items_bytes}
    for rel, new_bytes in all_targets_bytes.items():
        dest = project_root / rel
        if dest.exists():
            stub = parse_stub(dest)
            if stub and stub.get("item_id") == item_id:
                res = _run_git(["status", "--porcelain", str(dest)], cwd=project_root, check=False)
                if res.stdout.strip():
                    raise RestoreConflictError(
                        f"Restoring {rel} would clobber modified stub file: {dest}"
                    )
            elif dest.read_bytes() != new_bytes:
                raise RestoreConflictError(
                    f"Restoring {rel} would clobber existing modified or untracked file: {dest}"
                )

    # Now write files
    for rel, b_bytes in bundle_items_bytes.items():
        dest = project_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b_bytes)
        bundle_restored.append(dest)

    restored: list[Path] = []
    for rel, t_bytes in tracked_items_bytes.items():
        dest = project_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(t_bytes)
        restored.append(dest)

    try:
        restore_commit_sha = ""
        to_stage = list(dict.fromkeys(restored + bundle_restored))
        if to_stage:
            _run_git(["add", *[str(p) for p in to_stage]], cwd=project_root)
            diff_check = _run_git(["diff", "--cached", "--quiet"], cwd=project_root, check=False)
            if diff_check.returncode != 0:
                _run_git(
                    [
                        "commit",
                        "-m",
                        f"restore: {item_id} (from {pre_archive_sha[:8] if pre_archive_sha else 'archive'})",
                    ],
                    cwd=project_root,
                )
            restore_commit_sha = _run_git(["rev-parse", "HEAD"], cwd=project_root).stdout.strip()

        append_archived_item_record(
            ArchivedItemRecord(
                id=item_id,
                project_slug=project_slug,
                event="restored",
                kind=kind,
                paths=paths,
                pre_archive_sha=pre_archive_sha,
                stub_commit_sha=restore_commit_sha,
                verdict=verdict,
                reason=reason,
                superseded_by=superseded_by,
                bundle_sha256=bundle_sha256,
                bundle_path=bundle_path,
                archived_by=restored_by,
                script_sha256=record.script_sha256 if record else None,
                run_ids=record.run_ids if record else [],
            ),
            catalog_dir,
            cwd=project_root,
        )
        _regenerate_index(project_root, catalog_dir, project_slug=project_slug)
    except (ArchiveError, RestoreConflictError):
        raise
    except Exception as e:
        # The restore commit/ledger-append/index-regen tail is fallible (git commit can
        # fail on a rejecting hook or full disk; append_archived_item_record can fail on
        # concurrent DB contention). Bytes recovered above are already correct on disk --
        # only the commit/ledger bookkeeping failed -- but this must still surface as a
        # registered ArchiveError, not an unhandled exception type at the MCP boundary
        # (see errors.py::EXCEPTION_TO_CODE). A retry is safe: the git-add/diff-check above
        # makes the commit step a no-op once bytes already match.
        raise ArchiveError(
            f"Restore of {item_id} recovered file content but failed to finalize "
            f"(commit/ledger/index): {e}. Bytes on disk should already be correct; retry "
            "bth restore to complete the commit/ledger update."
        ) from e

    all_restored = restored + bundle_restored
    event("archive.artifact_restored", id=item_id, paths=[str(p) for p in all_restored])

    return RestoreResult(
        id=item_id,
        restored_paths=[str(p) for p in all_restored],
        restore_commit_sha=restore_commit_sha,
    )
