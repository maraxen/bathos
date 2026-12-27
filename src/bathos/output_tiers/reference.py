"""The reference hash set of a run's outputs (spec 261023_output-tiering.md sections 3.1 to 3.4).

Four things live here, and nothing else imports them from anywhere less basic than the standard library:

* :func:`hash_file`: the one sha256 of a file, streaming, with no size cap. ``compact._collect_output_metadata``
  (the run-end hash, the checker's drift re-hash, readback's freshness check) delegates to it, so a 150 MiB file is
  compared rather than reported unreadable.
* :func:`expand_roots`: a sidecar's ``[outputs] roots`` expanded to regular files under the live worktree root.
  A symlink, FIFO, socket, device, or anything that does not sit under the root by a plain path refuses with
  ``symlink_in_outputs`` / ``special_file_in_outputs``.
* :func:`run_end_payload`: the ``run.outputs_hashed`` data a run emits at its end, legacy keys plus ``relpath``
  and ``phase``.
* :func:`reference_hashes`: which entry is THE reference for each path of a run (spec 3.3 precedence), computed from
  the run's events. ``run_end`` beats ``run_end_legacy`` beats ``adopted``; null-sha entries count as absent;
  rebaseline events never count.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

HASH_CHUNK_BYTES = 1 << 20

#: ``phase`` values carried on ``run.outputs_hashed`` events and on their entries.
PHASE_RUN_END = "run_end"
PHASE_ADOPTED = "adopted"
PHASE_REBASELINE = "rebaseline"
#: Not a stored phase: the label a phase-less pre-standard entry gets in a reference set.
PHASE_RUN_END_LEGACY = "run_end_legacy"

#: Refusal codes (JSON ``error_code`` values).
SYMLINK_IN_OUTPUTS = "symlink_in_outputs"
SPECIAL_FILE_IN_OUTPUTS = "special_file_in_outputs"
RUN_NOT_FOUND = "run_not_found"
RUN_PREFIX_AMBIGUOUS = "run_prefix_ambiguous"


class OutputTierError(ValueError):
    """A refusal with a stable JSON ``error_code``. ``detail`` names the offending path or run id."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(f"{error_code}: {detail}")
        self.error_code = error_code
        self.detail = detail


def hash_file(path: str | os.PathLike[str]) -> str:
    """sha256 hex digest of ``path``, read in 1 MiB chunks. No size cap; raises ``OSError`` if unreadable."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(HASH_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


# --- relpaths -----------------------------------------------------------------------------------


def normalize_relpath(
    path: str | os.PathLike[str], fs_root: Path, *, base: Path | None = None
) -> str | None:
    """POSIX path of ``path`` relative to ``fs_root``; ``None`` if it does not lie under it.

    A relative ``path`` is taken relative to ``base`` (default ``fs_root``). Purely lexical (``..`` is folded, links
    are not followed), because a recorded path must normalise the same whether or not the file still exists.
    """
    p = Path(path)
    if not p.is_absolute():
        p = (base or fs_root) / p
    norm = Path(os.path.normpath(p))
    root = Path(os.path.normpath(fs_root))
    try:
        rel = norm.relative_to(root)
    except ValueError:
        return None
    if rel == Path("."):
        return None
    return rel.as_posix()


def check_root_syntax(value: str) -> str | None:
    """Why ``value`` is not a usable ``[outputs] roots`` entry, or ``None`` if it is."""
    if not isinstance(value, str) or not value:
        return "must be a non-empty string"
    if "\x00" in value:
        return "must not contain NUL bytes"
    if "\\" in value:
        return "must be a POSIX path (no backslashes)"
    if "//" in value:
        return "must not contain empty path segments ('//')"
    if "." in value.split("/"):
        return "must not contain '.' segments"
    pp = PurePosixPath(value)
    if pp.is_absolute():
        return "must be relative to the worktree root, not absolute"
    if ".." in pp.parts:
        return "must stay inside the worktree root (no '..')"
    if not pp.parts or pp.parts == (".",):
        return "must name a file or directory under the worktree root"
    return None


# --- root expansion -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpandedOutput:
    """One regular file found under a declared root. ``path`` is under ``fs_root`` (never ``realpath``'d)."""

    path: Path
    relpath: str


def _refuse_kind(mode: int) -> str:
    return SYMLINK_IN_OUTPUTS if stat.S_ISLNK(mode) else SPECIAL_FILE_IN_OUTPUTS


def _check_plain_path(fs_root: Path, candidate: Path, relpath: str) -> None:
    """Refuse if any component between ``fs_root`` and ``candidate`` is a link, i.e. the file does not sit
    under ``fs_root`` by the path it was declared with (this also covers a path that resolves outside it)."""
    problem = check_root_syntax(relpath)
    if problem is not None:
        raise OutputTierError("invalid_param", f"relpath {relpath!r} {problem}")
    expected = Path(os.path.realpath(fs_root)) / relpath
    if Path(os.path.realpath(candidate)) != expected:
        raise OutputTierError(
            SYMLINK_IN_OUTPUTS, f"{relpath} (a component of the path is a symlink)"
        )


def matches_output_glob(relpath: str, pattern: str, *, roots: Iterable[str] = ()) -> bool:
    """Return True if ``relpath`` (POSIX, relative to worktree root) matches ``pattern``.

    - Full-path match via ``PurePosixPath.full_match`` (supports ``**``).
    - Basename match via ``fnmatchcase`` when ``pattern`` contains no ``/`` (e.g. ``*.json``).
    - Root-relative match: when ``relpath`` lies under a declared root ``r``, also match
      ``pattern`` against the subpath relative to ``r`` (e.g. ``logs/**`` inside ``outputs/exp1``).
    """
    norm_rel = PurePosixPath(relpath).as_posix()
    pp = PurePosixPath(norm_rel)
    if pp.full_match(pattern):
        return True
    if "/" not in pattern and fnmatch.fnmatchcase(pp.name, pattern):
        return True
    for r in roots:
        norm_r = PurePosixPath(r).as_posix().rstrip("/")
        prefix = norm_r + "/"
        if norm_rel.startswith(prefix):
            sub = norm_rel[len(prefix) :]
            if PurePosixPath(sub).full_match(pattern):
                return True
    return False


def filter_output_relpath(
    relpath: str,
    *,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
    roots: Iterable[str] = (),
) -> bool:
    """Return True iff ``relpath`` should be hashed under ``include`` / ``exclude`` rules.

    ``exclude`` overrides ``include``. When ``include`` is non-empty, only paths matching at
    least one ``include`` glob and no ``exclude`` glob pass.
    """
    roots_tuple = tuple(roots)
    inc = tuple(include)
    exc = tuple(exclude)
    if any(matches_output_glob(relpath, pat, roots=roots_tuple) for pat in exc):
        return False
    if inc:
        return any(matches_output_glob(relpath, pat, roots=roots_tuple) for pat in inc)
    return True


def relpath_under_any_root(relpath: str, roots: Iterable[str]) -> bool:
    """Return True if ``relpath`` equals or lies beneath any declared root in ``roots``."""
    norm_rel = PurePosixPath(relpath).as_posix()
    for r in roots:
        norm_r = PurePosixPath(r).as_posix().rstrip("/")
        if norm_rel == norm_r or norm_rel.startswith(norm_r + "/"):
            return True
    return False


LOG_PATH_FLAGS: frozenset[str] = frozenset(
    {
        "--stdout",
        "--stderr",
        "--log",
        "--log-file",
        "--log_file",
        "--log-path",
        "--log_path",
        "--log-dir",
        "--log_dir",
        "--logfile",
        "--output-log",
        "--output_log",
        "--slurm-output",
        "--slurm_output",
        "--slurm-error",
        "--slurm_error",
    }
)


def extract_log_flag_paths(argv: Iterable[str]) -> list[tuple[str, str]]:
    """Return ``(flag, value)`` pairs for log/redirect CLI flags in ``argv``."""
    tokens = list(argv)
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in LOG_PATH_FLAGS and i + 1 < len(tokens):
            found.append((tok, tokens[i + 1]))
            i += 2
            continue
        matched = False
        for flag in LOG_PATH_FLAGS:
            if tok.startswith(flag + "="):
                val = tok[len(flag) + 1 :]
                if val:
                    found.append((flag, val))
                matched = True
                break
        if matched:
            i += 1
            continue
        i += 1
    return found


def path_in_declared_roots(
    candidate: str | os.PathLike[str], roots: Iterable[str], fs_root: Path
) -> str | None:
    """Return the matching declared ``[outputs] root`` if ``candidate`` resolves inside or equals
    one under ``fs_root``, else ``None``.

    Checks both lexical (``os.path.normpath``) and symlink-resolved (``os.path.realpath``) forms
    so non-existent targets and symlinked directories inside/outside ``fs_root`` are both caught.
    """
    roots_list = [r for r in roots if r]
    if not roots_list:
        return None
    raw = Path(candidate)
    abs_cand = raw if raw.is_absolute() else (fs_root / raw)
    cand_norm = Path(os.path.normpath(abs_cand))
    cand_real = Path(os.path.realpath(abs_cand))
    fs_norm = Path(os.path.normpath(fs_root))
    fs_real = Path(os.path.realpath(fs_root))

    for root in roots_list:
        if check_root_syntax(root) is not None:
            continue
        root_norm = Path(os.path.normpath(fs_norm / root))
        root_real = Path(os.path.realpath(fs_real / root))
        if cand_norm.is_relative_to(root_norm) or cand_real.is_relative_to(root_real):
            return root
    return None


def expand_roots(
    roots: Iterable[str],
    fs_root: Path,
    *,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> tuple[list[ExpandedOutput], list[str]]:
    """Expand declared roots (files or directories, relative POSIX paths) to regular files.

    Returns ``(files, missing_roots)``. ``files`` is sorted by relpath and de-duplicated across overlapping roots;
    ``missing_roots`` are declared roots that do not exist (not a refusal: the script may legitimately not have
    written them, and the record will say so). Raises :class:`OutputTierError` for the first symlink, FIFO,
    socket, device, or path that is not plainly under ``fs_root``.

    When ``include`` or ``exclude`` globs are provided, matched relative paths are filtered
    deterministically (``exclude`` overrides ``include``; non-empty ``include`` requires matching
    at least one ``include`` glob and no ``exclude`` glob).
    """
    roots_list = list(roots)
    inc = tuple(include)
    exc = tuple(exclude)
    found: dict[str, ExpandedOutput] = {}
    missing: list[str] = []
    for root in roots_list:
        problem = check_root_syntax(root)
        if problem:
            raise OutputTierError("invalid_param", f"output root {root!r} {problem}")
        top = fs_root / root
        rel_top = PurePosixPath(root).as_posix()
        try:
            top_stat = os.lstat(top)
        except FileNotFoundError:
            missing.append(rel_top)
            continue
        if stat.S_ISLNK(top_stat.st_mode):
            raise OutputTierError(SYMLINK_IN_OUTPUTS, rel_top)
        _check_plain_path(fs_root, top, rel_top)
        if stat.S_ISREG(top_stat.st_mode):
            if filter_output_relpath(rel_top, include=inc, exclude=exc, roots=roots_list):
                found.setdefault(rel_top, ExpandedOutput(top, rel_top))
            continue
        if not stat.S_ISDIR(top_stat.st_mode):
            raise OutputTierError(_refuse_kind(top_stat.st_mode), rel_top)
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            for name in sorted(dirnames) + sorted(filenames):
                full = Path(dirpath) / name
                mode = os.lstat(full).st_mode
                rel = (PurePosixPath(rel_top) / full.relative_to(top).as_posix()).as_posix()
                if stat.S_ISDIR(mode):
                    continue  # walked into by os.walk; not itself an output
                if not stat.S_ISREG(mode):
                    raise OutputTierError(_refuse_kind(mode), rel)
                if filter_output_relpath(rel, include=inc, exclude=exc, roots=roots_list):
                    found.setdefault(rel, ExpandedOutput(full, rel))
    return [found[k] for k in sorted(found)], missing


# --- the run-end event --------------------------------------------------------------------------


def file_metadata(path: str | os.PathLike[str]) -> dict[str, Any]:
    """``{status, size_bytes, mtime_unix, sha256}`` for one path, with the sha computed by :func:`hash_file`.

    ``status`` is ``present`` / ``missing`` / ``unreadable``. A directory is ``present`` with ``sha256 = None``
    (nothing is walked here), a file that cannot be read is ``present`` with ``sha256 = None``.
    """
    p = Path(path)
    try:
        if not p.exists():
            return {"status": "missing", "size_bytes": 0}
        st = p.stat()
        sha: str | None = None
        if p.is_file():
            try:
                sha = hash_file(p)
            except OSError:
                sha = None
        return {
            "status": "present",
            "size_bytes": st.st_size,
            "mtime_unix": st.st_mtime,
            "sha256": sha,
        }
    except OSError:
        return {"status": "unreadable", "size_bytes": 0}


#: The most files a declared folder's run-end listing holds. A larger folder gets no listing.
FOLDER_LISTING_LIMIT = 10_000


def _folder_listing(folder: Path) -> dict[str, Any]:
    """``{"listing": {name: [size, mtime]}}`` of the files under *folder*; no content is read.

    ``{"listing_incomplete": True}`` when there are more than :data:`FOLDER_LISTING_LIMIT` files or
    something cannot be listed: a partial list would make a real file look new.
    """

    def fail(exc: OSError) -> None:
        raise exc

    listing: dict[str, list[float]] = {}
    try:
        for d, dirs, files in os.walk(folder, onerror=fail):
            linked = [x for x in dirs if os.path.islink(os.path.join(d, x))]
            for name in (*files, *linked):
                full = Path(d) / name
                st = full.lstat()
                rel = full.relative_to(folder).as_posix()
                rel.encode("utf-8")
                listing[rel] = [st.st_size, st.st_mtime]
                if len(listing) > FOLDER_LISTING_LIMIT:
                    return {"listing_incomplete": True}
    except (OSError, UnicodeEncodeError):
        return {"listing_incomplete": True}
    return {"listing": listing}


def without_listings(files: list[Any]) -> list[Any]:
    """``output_metadata`` entries for display: a folder's run-end listing can be thousands of names."""
    out: list[Any] = []
    for entry in files:
        if isinstance(entry, dict):
            entry = {k: v for k, v in entry.items() if k != "listing"}
            if isinstance(entry.get("run_end"), dict):
                entry["run_end"] = {k: v for k, v in entry["run_end"].items() if k != "listing"}
        out.append(entry)
    return out


def run_end_payload(
    output_paths: Iterable[str],
    roots: Iterable[str],
    *,
    fs_root: Path,
    cwd: Path,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> dict[str, Any]:
    """The ``data`` of the run-end ``run.outputs_hashed`` event (spec 3.1).

    Every entry keeps the legacy keys (``path``, ``status``, ``size_bytes``, ``mtime_unix``, ``sha256``) and adds
    ``relpath`` (POSIX, relative to ``fs_root``; ``None`` for a path outside it) and ``phase: "run_end"``.
    ``output_paths`` entries come first, as recorded (a relative one resolves against ``cwd``, where the script
    ran); declared ``roots`` expand after them, and a file seen twice is listed once.

    A root that cannot be expanded is a refusal: the payload carries ``refused`` (the code) and ``refused_detail``
    and NO entries, so the run has no reference set (the tombstone of spec 3.3).
    """
    roots = list(roots)
    inc = tuple(include)
    exc = tuple(exclude)
    try:
        expanded, missing_roots = (
            expand_roots(roots, fs_root, include=inc, exclude=exc) if roots else ([], [])
        )
    except OutputTierError as e:
        return {
            "phase": PHASE_RUN_END,
            "output_metadata": [],
            "refused": e.error_code,
            "refused_detail": e.detail,
        }

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    output_paths = list(output_paths)
    # Listed before anything is hashed, which can take long while other runs write.
    listings = {p: _folder_listing(cwd / p) for p in output_paths if (cwd / p).is_dir()}
    for p in output_paths:
        rel = normalize_relpath(p, fs_root, base=cwd)
        if rel is not None:
            if (
                (inc or exc)
                and (not roots or relpath_under_any_root(rel, roots))
                and not filter_output_relpath(rel, include=inc, exclude=exc, roots=roots)
            ):
                continue
            if rel in seen:
                continue
            seen.add(rel)
        target = Path(p) if Path(p).is_absolute() else cwd / p
        entries.append(
            {
                "path": p,
                **file_metadata(target),
                "relpath": rel,
                "phase": PHASE_RUN_END,
                **listings.get(p, {}),
            }
        )
    for item in expanded:
        if item.relpath in seen:
            continue
        seen.add(item.relpath)
        entries.append(
            {
                "path": str(item.path),
                **file_metadata(item.path),
                "relpath": item.relpath,
                "phase": PHASE_RUN_END,
            }
        )
    for rel in missing_roots:
        if rel in seen:
            continue
        seen.add(rel)
        entries.append(
            {
                "path": str(fs_root / rel),
                **file_metadata(fs_root / rel),
                "relpath": rel,
                "phase": PHASE_RUN_END,
            }
        )
    return {"phase": PHASE_RUN_END, "output_metadata": entries}


def with_run_end(entry: dict[str, Any], recorded: Any) -> dict[str, Any]:
    """*entry* carrying the facts *recorded* took at the run's end, if it has any.

    A legacy catalog re-reads ``output_metadata`` at every compaction. ``run_end`` is the part that is
    never re-read, so a later change to the file can be told from what the run left.
    """
    kept = recorded.get("run_end") if isinstance(recorded, dict) else None
    if not isinstance(kept, dict):
        return entry
    out = {**entry, "run_end": kept}
    if kept.get("relpath"):
        out["relpath"] = kept["relpath"]
    return out


def legacy_run_end_metadata(
    output_paths: Iterable[str], *, fs_root: Path, cwd: Path
) -> list[dict[str, Any]]:
    """``output_metadata`` for a legacy catalog's run record, taken as the run ends."""
    out: list[dict[str, Any]] = []
    for e in run_end_payload(output_paths, [], fs_root=fs_root, cwd=cwd)["output_metadata"]:
        facts = {k: v for k, v in e.items() if k not in ("path", "phase")}
        current = {k: v for k, v in facts.items() if not k.startswith("listing")}
        out.append({"path": e["path"], **current, "run_end": facts})
    return out


# --- reference precedence -----------------------------------------------------------------------


@dataclass(frozen=True)
class ReferenceEntry:
    """The reference for one path of a run. ``phase`` is ``run_end``, ``run_end_legacy`` or ``adopted``."""

    relpath: str
    sha256: str
    size_bytes: int | None
    phase: str
    origin_eid: str
    worktree_root: str
    path: str
    external_root: str = ""


def _ev_key(ev: dict) -> tuple[str, str]:
    return (ev.get("ts", ""), ev.get("eid", ""))


def _entries_of(value: Any) -> list[dict]:
    """``output_metadata`` as a list of dicts, whether it arrived as JSON text or as a list."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value else []
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    return [e for e in value if isinstance(e, dict)]


def legacy_relpath(path: str, worktree_root: str) -> str | None:
    """Relpath of a pre-standard entry's ``path``: minus ``worktree_root`` if absolute, itself if relative.

    ``None`` when an absolute path lies outside ``worktree_root`` (the caller reports ``legacy_path_unresolved``).
    """
    if not path:
        return None
    if Path(path).is_absolute():
        return normalize_relpath(path, Path(worktree_root))
    norm = os.path.normpath(path)
    if norm.startswith("..") or norm == ".":
        return None
    return Path(norm).as_posix()


def _event_root(ev: dict, imported_root: str | None) -> str:
    """The worktree root a relpath of ``ev`` resolves against. A ``run.imported`` event's own root is untrusted
    (the importer defaults it to the catalog dir, spec 3.3), so a caller-supplied ``imported_root`` replaces it."""
    if imported_root and ev.get("kind") == "run.imported":
        return imported_root
    return ev.get("worktree_root") or ""


def _event_entries(
    ev: dict, phase_label: str, imported_root: str | None = None
) -> Iterable[ReferenceEntry]:
    root = _event_root(ev, imported_root)
    for e in _entries_of((ev.get("data") or {}).get("output_metadata")):
        sha = e.get("sha256")
        if not sha:  # null sha (>=100 MiB legacy, directory, unreadable) counts as absent
            continue
        rel = e.get("relpath")
        if not rel:
            rel = legacy_relpath(str(e.get("path", "")), root)
        if not rel:
            continue
        yield ReferenceEntry(
            relpath=rel,
            sha256=sha,
            size_bytes=e.get("size_bytes"),
            phase=phase_label,
            origin_eid=ev.get("eid", ""),
            worktree_root=root,
            path=str(e.get("path", "")),
        )


def _live_adopted_events(events: list[dict]) -> list[dict]:
    """``phase: "adopted"`` events not retracted by a ``run.outputs_adopt_retracted`` event (``data.retracts`` is
    the retracted event's ``eid``; the command that emits it is a later step)."""
    retracted = {
        (ev.get("data") or {}).get("retracts")
        for ev in events
        if ev.get("kind") == "run.outputs_adopt_retracted"
    }
    return [
        ev
        for ev in events
        if ev.get("kind") == "run.outputs_hashed"
        and (ev.get("data") or {}).get("phase") == PHASE_ADOPTED
        and ev.get("eid") not in retracted
    ]


def fold_adopted(events: list[dict]) -> list[dict]:
    """The latest non-retracted adopted entry per relpath, as stored in ``runs.adopted_outputs`` (a list of the
    event's entries plus ``origin_eid`` and ``worktree_root``). Order of ``events`` does not matter."""
    latest: dict[str, tuple[tuple[str, str], dict]] = {}
    for ev in _live_adopted_events(events):
        for e in _entries_of((ev.get("data") or {}).get("output_metadata")):
            rel = e.get("relpath")
            if not rel:
                continue
            key = _ev_key(ev)
            if rel not in latest or key > latest[rel][0]:
                latest[rel] = (
                    key,
                    {
                        **e,
                        "origin_eid": ev.get("eid", ""),
                        "worktree_root": ev.get("worktree_root"),
                    },
                )
    return [latest[r][1] for r in sorted(latest)]


def _legacy_events(events: list[dict]) -> list[dict]:
    """The one event (as a 0 or 1 element list) that is the pre-standard reference: ``run.imported`` carrying a
    non-empty ``output_metadata`` (latest wins), else the earliest phase-less ``run.outputs_hashed`` that
    precedes ``run.finished``. A phase-less event after ``run.finished`` is a pre-standard rebaseline."""
    imported = [
        ev
        for ev in events
        if ev.get("kind") == "run.imported"
        and _entries_of((ev.get("data") or {}).get("output_metadata"))
    ]
    if imported:
        return [max(imported, key=_ev_key)]
    finished = [_ev_key(ev) for ev in events if ev.get("kind") == "run.finished"]
    deadline = min(finished)[0] if finished else None
    phaseless = [
        ev
        for ev in events
        if ev.get("kind") == "run.outputs_hashed"
        and "phase" not in (ev.get("data") or {})
        and (deadline is None or ev.get("ts", "") < deadline)
    ]
    return [min(phaseless, key=_ev_key)] if phaseless else []


def unresolved_legacy_paths(events: list[dict], *, imported_root: str | None = None) -> list[str]:
    """``path`` of every pre-standard entry that has a sha but whose relpath cannot be derived (an absolute path
    outside the worktree root, or a relative one that escapes it). :func:`reference_hashes` drops such entries
    silently; the tiering commands refuse with ``legacy_path_unresolved`` naming them (spec 3.3)."""
    out: list[str] = []
    for ev in _legacy_events(events):
        root = _event_root(ev, imported_root)
        for e in _entries_of((ev.get("data") or {}).get("output_metadata")):
            if not e.get("sha256") or e.get("relpath"):
                continue
            if not legacy_relpath(str(e.get("path", "")), root):
                out.append(str(e.get("path", "")))
    return sorted(set(out))


def reference_hashes(
    events: list[dict], *, imported_root: str | None = None
) -> dict[str, ReferenceEntry]:
    """``{relpath: ReferenceEntry}`` for one run, from that run's events (spec 3.3).

    Per path: the ``run_end`` entry if any, else the ``run_end_legacy`` entry if any, else the adopted entry.
    Entries without a sha256 count as absent. ``phase: "rebaseline"`` events never contribute. ``events`` may be in
    any order, and may contain other kinds (ignored). ``imported_root`` is the ``--worktree-root`` a caller
    supplied for a ``run.imported`` run; it replaces that event's own (untrusted) root when deriving relpaths.
    """
    result: dict[str, ReferenceEntry] = {}

    run_end = sorted(
        (
            ev
            for ev in events
            if ev.get("kind") == "run.outputs_hashed"
            and (ev.get("data") or {}).get("phase") == PHASE_RUN_END
        ),
        key=_ev_key,
    )
    for ev in run_end:  # a later run_end event for the same path does not replace the first
        for entry in _event_entries(ev, PHASE_RUN_END):
            result.setdefault(entry.relpath, entry)

    for ev in _legacy_events(events):
        for entry in _event_entries(ev, PHASE_RUN_END_LEGACY, imported_root):
            result.setdefault(entry.relpath, entry)

    for e in fold_adopted(events):
        rel = e["relpath"]
        if rel in result or not e.get("sha256"):
            continue
        result[rel] = ReferenceEntry(
            relpath=rel,
            sha256=e["sha256"],
            size_bytes=e.get("size_bytes"),
            phase=PHASE_ADOPTED,
            origin_eid=e.get("origin_eid", ""),
            worktree_root=e.get("worktree_root") or "",
            path=str(e.get("path", "")),
            external_root=str(e.get("external_root") or ""),
        )
    return result


def resolve_run_id(prefix: str, run_ids: Iterable[str]) -> str:
    """Resolve a unique run-id prefix to the full id. 0 or more than 1 match refuses (``run_not_found`` /
    ``run_prefix_ambiguous``)."""
    if not prefix:
        raise OutputTierError(RUN_NOT_FOUND, "empty run id")
    matches = sorted({r for r in run_ids if r.startswith(prefix)})
    if not matches:
        raise OutputTierError(RUN_NOT_FOUND, prefix)
    if len(matches) > 1:
        raise OutputTierError(RUN_PREFIX_AMBIGUOUS, f"{prefix} matches {len(matches)} runs")
    return matches[0]


def read_adopted_outputs(con: Any, run_id: str) -> list[dict]:
    """The folded ``runs.adopted_outputs`` of one run, read through a ``connect_read`` connection.

    An ``index.db`` built before this column existed has no ``adopted_outputs`` until its next ingest
    (spec section 5.3, "Existing index.db files"), so a missing column reads as absent: ``[]``, never a
    ``CatalogException``.
    """
    cols = {
        r[0]
        for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'runs'"
        ).fetchall()
    }
    if "adopted_outputs" not in cols:
        return []
    row = con.execute("SELECT adopted_outputs FROM runs WHERE id = ?", [run_id]).fetchone()
    return _entries_of(row[0]) if row and row[0] else []
