"""Pull one machine's whole run-log mirror, and record what arrived (spec 261223).

Every event a machine records is also written to its ``~/.bth/log-mirror/``, for every project. So
one directory pull brings in all of it, with no per-project remote. The receipt written afterwards is
what makes a missing or damaged segment visible: ``machine_status`` reads it without the network.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import duckdb

from bathos.errors import MachineSyncError
from bathos.remote_exec import remote_command, run_bounded
from bathos.telemetry import event

RECEIPT_FILENAME = "receipt.json"
RECEIPT_VERSION = 1
UNFINISHED_AFTER = timedelta(days=7)

_REMOTE_MIRROR = "~/.bth/log-mirror/"
_NO_LOG_EXIT = 44
_LIST_COMMAND = (
    f"cd ~/.bth/log-mirror 2>/dev/null || exit {_NO_LOG_EXIT}; "
    r"find . -type f -name '*.jsonl' -printf '%s %P\n'"
)
_LIST_TIMEOUT_S = 120
_MACHINE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_KEPT_SUFFIX = ".kept"


def machines_root() -> Path:
    """``~/.bth/log-remote/``, resolved per call so a redirected HOME is honoured."""
    return Path.home() / ".bth" / "log-remote"


def machine_root(machine: str) -> Path:
    return machines_root() / machine


def _check_machine_name(machine: str) -> None:
    if not _MACHINE_NAME_RE.fullmatch(machine):
        raise MachineSyncError(f"not a valid machine name: {machine!r}")


def _now() -> datetime:
    return datetime.now(UTC)


def _list_remote_segments(machine: str) -> dict[str, int]:
    """Segment path -> size on *machine*. Needs only ``find`` there, not ``bth``."""
    from bathos.runlog.ingest import is_telemetry_log_filename
    from bathos.sync import _SSH_BASE

    # Only `find` runs there, which a login node allows.
    command = remote_command(_LIST_COMMAND, limit_s=_LIST_TIMEOUT_S - 10, refuse_login_node=False)
    proc = run_bounded(
        [*_SSH_BASE, machine, command],
        timeout=_LIST_TIMEOUT_S,
        what=f"listing the log on {machine}",
        hint="Nothing was changed; try again later.",
        error=MachineSyncError,
    )
    if proc.returncode == _NO_LOG_EXIT:
        raise MachineSyncError(f"no log found on {machine} (no {_REMOTE_MIRROR} directory)")
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"ssh exit {proc.returncode}"
        raise MachineSyncError(f"could not list the log on {machine}: {detail}")
    listed: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        size, sep, name = line.partition(" ")
        if sep and size.isdigit():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts:
                raise MachineSyncError(f"{machine} listed a file outside its log: {name!r}")
            if not is_telemetry_log_filename(path.name):  # ingest skips these too
                listed[name] = int(size)
    return listed


def _read_receipt(machine: str) -> dict[str, Any] | None:
    path = machine_root(machine) / RECEIPT_FILENAME
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MachineSyncError(f"unreadable receipt {path}: {exc}") from exc
    if not isinstance(receipt, dict) or receipt.get("v") != RECEIPT_VERSION:
        raise MachineSyncError(f"receipt {path} was written by a different bathos version")
    return receipt


def _write_receipt(machine: str, receipt: dict[str, Any]) -> None:
    path = machine_root(machine) / RECEIPT_FILENAME
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(receipt, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _machine_lock(machine: str) -> Iterator[None]:
    root = machine_root(machine)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / "sync.lock", "w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MachineSyncError(f"another sync of {machine} is running") from exc
        yield


def _last_seq(complete: bytes) -> tuple[int | None, bool]:
    """Return ``(last sequence number, gap)``.

    A writer numbers its lines from 1, so a line's number must equal its position. A damaged line
    still holds its place, so the last readable one decides.
    """
    lines = complete.splitlines()
    for position in range(len(lines), 0, -1):
        try:
            seq = json.loads(lines[position - 1])["seq"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(seq, int):
            return seq, seq != position
    return None, False


def _inspect_segment(
    path: Path, remote_bytes: int, prior: dict[str, Any] | None, *, rewritten: bool = False
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(receipt entry, problem)`` for one listed segment after the pull.

    *rewritten* says the pulled file did not continue the copy held here and was not kept. Its size
    is then not a count of bytes still to be received: it goes into the entry's history only, so
    that undoing the rewrite ends the problem.
    """
    rejected = prior.get("rejected_rewrite") if prior is not None else None
    if rewritten:
        rejected = {"remote_bytes": remote_bytes, "seen_at": _now().isoformat()}
        if prior is not None:
            remote_bytes = prior["remote_bytes"]
        elif path.exists():
            remote_bytes = path.stat().st_size
    elif prior is not None:
        # The most ever seen there, so bytes that were never received stay reported.
        remote_bytes = max(remote_bytes, prior["remote_bytes"])
    try:
        stat = path.stat()
    except FileNotFoundError:
        return prior, "missing"
    entry: dict[str, Any]
    if (
        prior is not None
        and stat.st_size == prior["local_bytes"]
        and stat.st_mtime_ns == prior["mtime_ns"]
    ):
        entry = {**prior, "remote_bytes": remote_bytes}
    else:
        content = path.read_bytes()
        complete = content[: content.rfind(b"\n") + 1]
        last_seq, gap = _last_seq(complete)
        entry = {
            "remote_bytes": remote_bytes,
            "local_bytes": len(content),
            "complete_bytes": len(complete),
            "mtime_ns": stat.st_mtime_ns,
            "events": complete.count(b"\n"),
            "last_seq": last_seq,
            "gap": gap,
        }
    if rejected is not None:
        entry["rejected_rewrite"] = rejected
    if entry["local_bytes"] < remote_bytes:
        return entry, "short"
    if entry["gap"]:
        return entry, "gap"
    return entry, None


def _settle(kept: Path) -> str | None:
    """Choose between a copy set aside before a pull and what the pull left in its place.

    Segments are append-only, so a pulled file is accepted only if it continues the copy we held.
    Otherwise that copy goes back, and the reason is returned.
    """
    segment = kept.with_name(kept.name.removesuffix(_KEPT_SUFFIX))
    problem: str | None = None
    if not segment.exists():
        os.replace(kept, segment)
    elif not segment.samefile(kept):
        held, pulled = kept.read_bytes(), segment.read_bytes()
        if not pulled.startswith(held):
            problem = "shrunk" if held.startswith(pulled) else "rewritten"
            os.replace(kept, segment)
    kept.unlink(missing_ok=True)
    return problem


def _pull(machine: str) -> dict[str, str]:
    """Pull the mirror. No received copy is lost; returns the segments whose old copy was put back."""
    from bathos import cluster

    root = machine_root(machine)
    for kept in list(root.rglob(f"*{_KEPT_SUFFIX}")):  # left by a sync that was killed
        _settle(kept)
    # Hard links, so this copies no data. rsync replaces a file rather than writing into it.
    aside = []
    for segment in list(root.rglob("*.jsonl")):
        if segment.is_file() and not segment.is_symlink():
            kept = segment.with_name(f"{segment.name}{_KEPT_SUFFIX}")
            os.link(segment, kept)
            aside.append(kept)
    problems: dict[str, str] = {}
    try:
        cluster.pull_path(machine, _REMOTE_MIRROR, f"{root}/")
    finally:
        for kept in aside:
            problem = _settle(kept)
            if problem is not None:
                name = kept.relative_to(root).as_posix().removesuffix(_KEPT_SUFFIX)
                problems[name] = problem
    return problems


def sync_machine(machine: str, catalog_dir: Path, *, run_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Pull everything *machine* recorded, index it, and record a receipt.

    *machine* is a myxcel profile name that is also an ssh host, as for the per-project log pull.
    ``validation_ok`` is false when a segment did not arrive whole or a requested run is absent.
    """
    from bathos.query import get_run
    from bathos.runlog.ingest import run_ingest
    from bathos.runlog.mode import is_log_mode

    _check_machine_name(machine)
    if not is_log_mode(catalog_dir):
        raise MachineSyncError(
            "machine sync needs the run log to be switched on: run `bth migrate --to-log`"
        )

    with _machine_lock(machine):
        started_at = _now().isoformat()
        listed = _list_remote_segments(machine)
        receipt = _read_receipt(machine) or {
            "v": RECEIPT_VERSION,
            "machine": machine,
            "completed_at": None,
            "segments": {},
            "problems": [],
        }
        prior: dict[str, dict[str, Any]] = receipt["segments"]
        # Written first, so a sync that is killed does not leave a receipt that says all is well.
        unfinished = {**receipt, "failed_at": started_at, "error": "stopped, or still running"}
        _write_receipt(machine, unfinished)
        try:
            put_back = _pull(machine)
        except Exception as exc:
            _write_receipt(machine, {**unfinished, "error": str(exc).strip() or repr(exc)})
            raise MachineSyncError(f"pull from {machine} did not finish: {exc}") from exc

        segments = dict(prior)
        # A segment that is gone from the machine keeps the problem it had.
        problems: list[dict[str, str]] = [
            p for p in receipt["problems"] if p["segment"] not in listed
        ]
        for name, remote_bytes in sorted(listed.items()):
            entry, problem = _inspect_segment(
                machine_root(machine) / name,
                remote_bytes,
                prior.get(name),
                rewritten=put_back.get(name) == "rewritten",
            )
            if entry is not None:
                segments[name] = entry
            problem = put_back.get(name, problem)
            if problem is not None:
                problems.append({"segment": name, "problem": problem})
        _write_receipt(
            machine,
            {
                "v": RECEIPT_VERSION,
                "machine": machine,
                "listed_at": started_at,
                "completed_at": _now().isoformat(),
                "segments": segments,
                "problems": problems,
            },
        )
        try:
            report = run_ingest(catalog_dir)
        except Exception as exc:
            raise MachineSyncError(
                f"received everything from {machine}, but indexing it failed: {exc!r}"
            ) from exc

    runs: dict[str, str | None] = {}
    found_lines: list[str] = []
    for run_id in run_ids:
        run = get_run(run_id, catalog_dir)
        runs[run_id] = run.id if run is not None else None
        if run is not None:
            found_lines.append(f"{run.id}: {run.status}")
    absent = [run_id for run_id, found in runs.items() if found is None]

    new_segments = len(segments.keys() - prior.keys())
    event(
        "sync.machine",
        machine=machine,
        segments=len(segments),
        new_segments=new_segments,
        new_events=report.new_events,
        problems=len(problems),
    )
    status = machine_status(catalog_dir, machine=machine)
    problems = status["machines"][0]["problems"]
    lines = [status["message"], f"{report.new_events} new events indexed"]
    if not report.ran:
        lines[-1] = "pulled but not indexed: indexing is off here (SLURM job or BTH_NO_INGEST)"
    lines.extend(found_lines)
    if absent and report.ran:
        lines.append(f"not recorded on {machine} or here: {', '.join(absent)}")
    return {
        "machine": machine,
        "segments": len(segments),
        "new_segments": new_segments,
        "new_events": report.new_events,
        "indexed": report.ran,
        "problems": problems,
        "runs": runs,
        "validation_ok": status["validation_ok"] and not absent,
        "message": "\n".join(lines),
    }


def _unfinished_runs(catalog_dir: Path, segments: dict[str, Any]) -> list[str]:
    """Runs started in *segments* over a week ago with no finish or reap event in the index."""
    from bathos.index import connect_read

    writers = {Path(name).stem for name in segments}
    cutoff = (_now() - UNFINISHED_AFTER).isoformat()
    con = connect_read(catalog_dir, read_only=True, missing="empty")
    try:
        rows = con.execute(
            "SELECT s.entity, s.writer FROM events s WHERE s.kind = 'run.started' AND s.ts < ? "
            "AND NOT EXISTS (SELECT 1 FROM events f WHERE f.entity_key = s.entity_key "
            "AND f.kind IN ('run.finished', 'run.reaped'))",
            [cutoff],
        ).fetchall()
    except duckdb.CatalogException:  # nothing indexed yet
        return []
    finally:
        con.close()
    return sorted(json.loads(entity)[0] for entity, writer in rows if writer in writers)


def _unindexed_lines(catalog_dir: Path, machine: str) -> int:
    """How many received lines ingest set aside as damaged or conflicting."""
    from bathos.index import connect_read

    con = connect_read(catalog_dir, read_only=True, missing="empty")
    try:
        row = con.execute(
            "SELECT count(*) FROM quarantine WHERE starts_with(file, ?)",
            [f"{machine_root(machine)}/"],
        ).fetchone()
    except duckdb.CatalogException:  # nothing indexed yet
        return 0
    finally:
        con.close()
    return row[0] if row else 0


def _unindexed_segments(catalog_dir: Path, machine: str, segments: dict[str, Any]) -> int:
    """How many received segments hold complete lines that ingest has not read yet."""
    from bathos.index import connect_read

    con = connect_read(catalog_dir, read_only=True, missing="empty")
    try:
        rows = con.execute(
            "SELECT root_id || '/' || path, byte_offset FROM ingest_watermarks "
            "WHERE root_kind = 'machine-mirror'"
        ).fetchall()
    except duckdb.CatalogException:  # nothing indexed yet
        rows = []
    finally:
        con.close()
    read_to = dict(rows)
    return sum(
        read_to.get(f"{machine}::{name}", 0) < entry["complete_bytes"]
        for name, entry in segments.items()
    )


def _lost_segments(machine: str, segments: dict[str, Any]) -> list[str]:
    root = machine_root(machine)
    lost = []
    for name, entry in segments.items():
        try:
            whole = (root / name).stat().st_size >= entry["local_bytes"]
        except FileNotFoundError:
            whole = False
        if not whole:
            lost.append(name)
    return sorted(lost)


def _age(since: str) -> str:
    minutes = int((_now() - datetime.fromisoformat(since)).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)}d ago"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


_PROBLEM_TEXT = {
    "missing": "not received",
    "short": "received only in part",
    "gap": "events missing inside it",
    "shrunk": "now shorter on the machine; the longer copy was kept here",
    "rewritten": "changed on the machine; the copy received first was kept here",
    "lost": "received earlier, but no longer whole here",
}


def machine_status(catalog_dir: Path, *, machine: str = "") -> dict[str, Any]:
    """Report every synced machine from its receipt. Reads local files only."""
    if machine:
        _check_machine_name(machine)
    names = (
        [machine]
        if machine
        else sorted(p.parent.name for p in machines_root().glob(f"*/{RECEIPT_FILENAME}"))
    )
    machines: list[dict[str, Any]] = []
    lines: list[str] = []
    for name in names:
        receipt = _read_receipt(name)
        if receipt is None:
            raise MachineSyncError(f"{name} has never been synced: run `bth sync --machine {name}`")
        known = {p["segment"] for p in receipt["problems"]}
        problems = receipt["problems"] + [
            {"segment": segment, "problem": "lost"}
            for segment in _lost_segments(name, receipt["segments"])
            if segment not in known
        ]
        unindexed = _unindexed_lines(catalog_dir, name)
        pending = _unindexed_segments(catalog_dir, name, receipt["segments"])
        error = receipt.get("error")
        unfinished = _unfinished_runs(catalog_dir, receipt["segments"])
        machines.append(
            {
                "machine": name,
                "completed_at": receipt["completed_at"],
                "segments": len(receipt["segments"]),
                "problems": problems,
                "error": error,
                "unfinished_runs": unfinished,
                "unindexed_lines": unindexed,
                "unindexed_segments": pending,
            }
        )
        completed = receipt["completed_at"]
        synced = f"synced {_age(completed)}" if completed else "never fully synced"
        if problems:
            received = _count(len(problems), "problem")
        else:
            received = "all received" if not error else "unfinished"
        lines.append(f"{name}: {synced}, {_count(len(receipt['segments']), 'segment')}, {received}")
        if error:
            lines.append(f"  last sync did not finish ({_age(receipt['failed_at'])}): {error}")
        lines.extend(f"  {p['segment']}: {_PROBLEM_TEXT[p['problem']]}" for p in problems)
        if pending:
            lines.append(
                f"  {_count(pending, 'segment')} received but not indexed yet: sync again to index"
            )
        if unindexed:
            lines.append(
                f"  {_count(unindexed, 'line')} received but not indexed (damaged or conflicting): "
                "see `bth verify`"
            )
        if unfinished:
            lines.append(
                f"  {_count(len(unfinished), 'run')} started over {UNFINISHED_AFTER.days} days ago "
                f"with no finish event: {', '.join(r[:8] for r in unfinished[:5])}"
                + (", ..." if len(unfinished) > 5 else "")
            )
    if not names:
        lines.append("no machine synced yet: run `bth sync --machine <name>`")
    return {
        "machines": machines,
        "validation_ok": all(
            not (m["problems"] or m["error"] or m["unindexed_segments"]) for m in machines
        ),
        "message": "\n".join(lines),
    }
