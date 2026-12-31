"""Remote parity-store synchronization (Debt #3951).

Pushes out-of-repo declaration/ledger state (``declarations/``, ``ledger/``,
``judgements/``) to a remote host and pulls ``evidence/`` plus its referenced
content-addressed blobs (``<sha[:2]>/<sha>``) back via ``rsync`` into staging,
validating symlink safety and SHA-256 integrity before atomic commit.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import stat
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.cluster_catalog import _quote_remote_dest
from bathos.config import ProjectConfig, find_project_config, load_project_config
from bathos.errors import ParityLedgerForkError, ParityStoreError
from bathos.parity.history import PROVENANCE_DIR
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    read_entries,
    verify_chain,
)
from bathos.parity.receipts import RECEIPTS_DIR
from bathos.parity.store import (
    _HEX64_RE,
    ParityBundleIntegrityError,
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.remote_exec import LOGIN_NODE_EXIT, remote_command, run_bounded
from bathos.sync import (
    _SSH_BASE,
    RSYNC_IO_TIMEOUT,
    _communicate_rsync,
    _popen_rsync_watchdog,
    rsync_timeout_message,
)
from bathos.telemetry import event

PUSH_SUBDIRS: tuple[str, ...] = ("declarations", "ledger", "judgements")
_RSYNC_SSH_OPTS = "ssh -o ConnectTimeout=10 -o BatchMode=yes"
# Hash chains that sync may only ever extend: directory -> the chain's root under the store.
_CHAINS: dict[str, str] = {"ledger": "", "judgements/ledger": "judgements"}
_REQUIRED_EVIDENCE_SHA_KEYS: tuple[str, ...] = (
    "manifest_sha256",
    "ours_bundle_sha256",
    "reference_bundle_sha256",
)
_OPTIONAL_EVIDENCE_SHA_KEYS: tuple[str, ...] = (
    "reference_dump_sha256",
    "ref_env_blob_sha256",
    "corpus_sha256",
)


_PROBE_TIMEOUT_S = 60


@dataclass(frozen=True)
class ParitySyncResult:
    """Summary of a ``bth parity sync`` run."""

    remote: str
    host: str
    local_store: Path
    remote_store: str
    pushed_dirs: tuple[str, ...]
    skipped_push_dirs: tuple[str, ...]
    pulled_evidence: bool
    pulled_blobs: tuple[str, ...]
    missing_blobs: tuple[str, ...]
    transferred_files: int
    duration_s: float
    dry_run: bool = False
    ok: bool = True
    missing_required_blobs: tuple[str, ...] = ()
    remote_ahead: dict[str, int] = field(default_factory=dict)
    """Chain directory -> number of remote entries the local store does not hold."""

    def to_dict(self) -> dict[str, Any]:
        """Serialize result to a JSON-friendly dictionary."""
        return {
            "ok": self.ok,
            "remote": self.remote,
            "host": self.host,
            "local_store": str(self.local_store),
            "remote_store": self.remote_store,
            "pushed_dirs": list(self.pushed_dirs),
            "skipped_push_dirs": list(self.skipped_push_dirs),
            "pulled_evidence": self.pulled_evidence,
            "pulled_blobs": list(self.pulled_blobs),
            "missing_blobs": list(self.missing_blobs),
            "missing_required_blobs": list(self.missing_required_blobs),
            "remote_ahead": dict(self.remote_ahead),
            "transferred_files": self.transferred_files,
            "duration_s": self.duration_s,
            "dry_run": self.dry_run,
        }


def _validate_remote_token(value: str, label: str) -> str:
    cleaned = str(value).strip()
    if not cleaned:
        raise ParityStoreError(f"Parity sync {label} must not be empty")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00")):
        raise ParityStoreError(f"Parity sync {label} contains forbidden control characters")
    if cleaned.startswith("-"):
        raise ParityStoreError(f"Parity sync {label} must not start with '-' ({cleaned!r})")
    return cleaned


def _format_rsync_remote(host: str, remote_path: str) -> str:
    """Format ``<host>:<quoted_remote_path>`` safely for remote-shell rsync."""
    return f"{host}:{_quote_remote_dest(remote_path)}"


def _norm_remote_posix(path: str) -> str:
    raw = path.strip()
    if raw.startswith("/~/"):
        raw = raw[1:]
    if raw == "~":
        return "/__BTH_REMOTE_HOME__"
    if raw.startswith("~/"):
        return posixpath.normpath("/__BTH_REMOTE_HOME__/" + raw[2:])
    return posixpath.normpath(raw)


def is_remote_store_in_repo(remote_store: str, remote_root: str) -> bool:
    """Return True if *remote_store* is relative or lies under *remote_root*."""
    cleaned = remote_store.strip()
    if not cleaned:
        return True
    if not (cleaned.startswith("/") or cleaned == "~" or cleaned.startswith("~/")):
        return True
    if not remote_root or not remote_root.strip():
        return False
    norm_store = _norm_remote_posix(cleaned)
    norm_root = _norm_remote_posix(remote_root)
    return norm_store == norm_root or norm_store.startswith(norm_root.rstrip("/") + "/")


def _probe_remote_parity_store(
    host: str,
    remote_root: str,
    *,
    allow_in_repo: bool,
) -> str:
    """Query ``bth parity where --json`` on *host* anchored at *remote_root*."""
    allow_flag = " --allow-in-repo-store" if allow_in_repo else ""
    quoted_root = _quote_remote_dest(remote_root)
    script = (
        f"cd -- {quoted_root} && "
        f'BTH_BIN=$(command -v bth || echo "$HOME/.local/bin/bth") && '
        f'"$BTH_BIN" parity where --json{allow_flag}'
    )
    set_it = (
        "Pass --remote-store, or set [remotes.<name>].parity_store in .bth.toml, so that nothing "
        "has to run there."
    )
    proc = run_bounded(
        [*_SSH_BASE, host, "--", remote_command(script, limit_s=_PROBE_TIMEOUT_S - 10)],
        timeout=_PROBE_TIMEOUT_S,
        what=f"asking {host} for its parity store",
        hint=set_it,
        error=ParityStoreError,
        check=False,
    )
    if proc.returncode == LOGIN_NODE_EXIT:
        raise ParityStoreError(
            f"{host} is a login node, where bth must not run to find the parity store. {set_it}"
        )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"ssh exit {proc.returncode}").strip()
        raise ParityStoreError(f"Failed to resolve remote parity store on {host}: {err}")
    try:
        payload = json.loads((proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError as exc:
        raise ParityStoreError(
            f"Invalid JSON from remote `bth parity where` on {host}: {(proc.stdout or '')[:200]}"
        ) from exc
    remote_path = payload.get("path")
    if not isinstance(remote_path, str) or not remote_path.strip():
        raise ParityStoreError(
            f"No parity store configured on remote {host!r} (source={payload.get('source', 'off')}). "
            "Pass --remote-store, set [remotes.<name>].parity_store in .bth.toml, or configure "
            "[tool.bathos.parity] / ~/.config/bathos/config.toml on the remote."
        )
    return remote_path.strip()


def resolve_remote_parity_store(
    remote_name: str,
    remote_config: Mapping[str, Any],
    *,
    remote_store: str | None = None,
    allow_in_repo: bool = False,
) -> tuple[str, str, str]:
    """Resolve ``(host, remote_root, remote_store_path)`` and fail closed if in-repo."""
    host = _validate_remote_token(str(remote_config.get("host") or ""), f"remotes.{remote_name}.host")
    remote_root = str(remote_config.get("remote_root") or "").strip()

    if remote_store is not None and str(remote_store).strip():
        candidate = str(remote_store).strip()
    elif remote_config.get("parity_store"):
        candidate = str(remote_config["parity_store"]).strip()
    else:
        if not remote_root:
            raise ParityStoreError(
                f"Remote '{remote_name}' has neither remote_root nor parity_store configured"
            )
        candidate = _probe_remote_parity_store(host, remote_root, allow_in_repo=allow_in_repo)

    candidate = _validate_remote_token(candidate, "remote_store").rstrip("/")
    if not candidate:
        raise ParityStoreError("Parity sync remote_store must not be '/' or empty")
    if not allow_in_repo and is_remote_store_in_repo(candidate, remote_root):
        raise ParityStoreError(
            f"Refusing in-repo remote parity store path {candidate!r} inside remote_root "
            f"{remote_root!r} on {remote_name!r}. Configure an out-of-repo store path or opt in "
            "with allow_in_repo=True / --allow-in-repo-store / BTH_ALLOW_IN_REPO_PARITY_STORE=1."
        )
    return host, remote_root, candidate


def _ensure_remote_dirs(host: str, dirs: Sequence[str]) -> None:
    if not dirs:
        return
    quoted = " ".join(_quote_remote_dest(d) for d in dirs)
    make_dirs = remote_command(f"mkdir -p -- {quoted}", limit_s=25, refuse_login_node=False)
    proc = run_bounded(
        [*_SSH_BASE, host, "--", make_dirs],
        timeout=30,
        what=f"creating the parity store folders on {host}",
        hint="Nothing was copied; try again later.",
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"ssh exit {proc.returncode}").strip()
        raise RuntimeError(f"Failed creating remote parity store directories on {host}: {err}")


def _run_rsync_cmd(
    cmd: list[str],
    *,
    direction: str,
    remote_name: str,
    src: str,
    dst: str,
) -> int:
    event(
        "parity.sync_rsync_start",
        direction=direction,
        remote=remote_name,
        src=src,
        dst=dst,
    )
    start_time = time.time()
    proc, watchdog_fired = _popen_rsync_watchdog(cmd)
    output = _communicate_rsync(proc)
    timed_out = watchdog_fired.is_set()
    event(
        "parity.sync_rsync_end",
        exit_code=-1 if timed_out else output.exit_code,
        duration_ms=int((time.time() - start_time) * 1000),
        bytes_transferred=output.bytes_transferred,
        files_transferred=output.files_transferred,
    )
    if timed_out:
        raise RuntimeError(f"parity sync {rsync_timeout_message()}")
    if output.exit_code != 0:
        raise RuntimeError(
            f"parity sync rsync failed (exit {output.exit_code}) for {src} -> {dst}: "
            f"{output.stderr.strip() or output.stdout.strip()}"
        )
    return output.files_transferred


def _collect_witness_shas(node: Any, out: set[str]) -> None:
    if isinstance(node, Mapping):
        for k, v in node.items():
            if isinstance(v, str) and (k == "sha256" or k.endswith("_sha256")):
                norm = v.strip().lower()
                if _HEX64_RE.match(norm):
                    out.add(norm)
            elif isinstance(v, (Mapping, list, tuple)):
                _collect_witness_shas(v, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_witness_shas(item, out)


def collect_evidence_referenced_blobs(evidence_root: Path) -> tuple[set[str], set[str]]:
    """Return ``(required_shas, all_shas)`` referenced by manifests under *evidence_root*."""
    required: set[str] = set()
    all_shas: set[str] = set()
    if not evidence_root.is_dir():
        return required, all_shas

    for json_file in sorted(evidence_root.rglob("*.json")):
        if json_file.is_symlink() or not json_file.is_file() or json_file.name.startswith("."):
            continue
        try:
            obj = json.loads(json_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(obj, Mapping):
            continue

        for key in _REQUIRED_EVIDENCE_SHA_KEYS:
            val = obj.get(key)
            if isinstance(val, str):
                norm = val.strip().lower()
                if _HEX64_RE.match(norm):
                    required.add(norm)
                    all_shas.add(norm)

        for key in _OPTIONAL_EVIDENCE_SHA_KEYS:
            val = obj.get(key)
            if isinstance(val, str):
                norm = val.strip().lower()
                if _HEX64_RE.match(norm):
                    all_shas.add(norm)

        input_sha = obj.get("input_sha256")
        if isinstance(input_sha, Mapping):
            for side in ("ours", "reference"):
                items = input_sha.get(side)
                if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                    for item in items:
                        if isinstance(item, str):
                            norm = item.strip().lower()
                            if _HEX64_RE.match(norm):
                                all_shas.add(norm)

        witnesses = obj.get("witnesses")
        if witnesses is not None:
            _collect_witness_shas(witnesses, all_shas)

    return required, all_shas


def _staged_receipts(
    stage_dir: Path, local_root: Path
) -> tuple[list[tuple[Path, str]], set[str]]:
    """Receipts to install, and the blobs their runs name.

    A receipt is never rewritten: one that differs here from the remote's copy refuses the sync.
    """
    to_install: list[tuple[Path, str]] = []
    blobs: set[str] = set()
    for staged_file, rel_posix in _collect_and_verify_staged_tree(stage_dir, label="receipts"):
        if not rel_posix.endswith(".json"):
            continue
        try:
            body = json.loads(staged_file.read_text(encoding="utf-8"))
            runs = [r for r in body["runs"] if isinstance(r, Mapping)]
            if "/" not in rel_posix:
                # A remote on 0.24.0 keeps one file per record and rewrites it on each ingest:
                # keep each version under its first run, so none replaces another here.
                first = validate_safe_store_segment(str(runs[0]["id"]), "run_id")
                old = local_root / RECEIPTS_DIR / rel_posix
                if old.is_file() and old.read_bytes() == staged_file.read_bytes():
                    continue
                rel_posix = f"{rel_posix.removesuffix('.json')}/{first}.json"
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            raise ParityBundleIntegrityError(
                f"Pulled run receipt {rel_posix!r} is unreadable: {exc}"
            ) from exc
        dest = local_root / RECEIPTS_DIR / rel_posix
        if os.path.islink(dest):
            raise ParityBundleIntegrityError(f"Refusing symlinked local run receipt: {dest}")
        for named in (body.get("declaration_sha256"), *(r.get("env_blob_sha256") for r in runs)):
            if isinstance(named, str) and _HEX64_RE.match(named):
                blobs.add(named)
        if dest.is_file():
            if dest.read_bytes() != staged_file.read_bytes():
                raise ParityBundleIntegrityError(
                    f"Run receipt {rel_posix!r} differs between the local store and the remote; "
                    "a run id names one run. Nothing was pulled."
                )
            continue
        to_install.append((staged_file, rel_posix))
    return to_install, blobs


def _collect_and_verify_staged_tree(stage_dir: Path, *, label: str) -> list[tuple[Path, str]]:
    """Verify every staged entry is a regular file or real dir (no symlinks/special files)."""
    regular_files: list[tuple[Path, str]] = []
    if not os.path.lexists(stage_dir):
        return regular_files
    if os.path.islink(stage_dir) or not stage_dir.is_dir():
        raise ParityBundleIntegrityError(f"Refusing non-directory staged parity {label}: {stage_dir}")

    for dirpath, dirnames, filenames in os.walk(stage_dir, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        for dname in sorted(dirnames):
            dpath = cur_dir / dname
            rel = dpath.relative_to(stage_dir).as_posix()
            if os.path.islink(dpath):
                raise ParityBundleIntegrityError(
                    f"Refusing symlink directory in pulled parity {label}: {rel!r}"
                )
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel = fpath.relative_to(stage_dir).as_posix()
            st = os.lstat(fpath)
            if stat.S_ISLNK(st.st_mode):
                raise ParityBundleIntegrityError(
                    f"Refusing symlink in pulled parity {label}: {rel!r}"
                )
            if not stat.S_ISREG(st.st_mode):
                raise ParityBundleIntegrityError(
                    f"Refusing non-regular file in pulled parity {label}: {rel!r}"
                )
            regular_files.append((fpath, rel))
    return regular_files


# A group may share the remote store, so a push must not carry this user's modes and group into it.
# Folders that exist keep theirs, and new files get the store's defaults.
_PUSH_FLAGS = ("--no-perms", "--chmod=ugo=rwX", "--no-group", "--omit-dir-times")


def _build_rsync_cmd(
    src: str,
    dst: str,
    *,
    extra_flags: Sequence[str] = (),
) -> list[str]:
    return [
        "rsync",
        "-rlptgz",
        "--no-links",
        f"-e{_RSYNC_SSH_OPTS}",
        "--ignore-existing",
        RSYNC_IO_TIMEOUT,
        "--info=progress2",
        "--stats",
        *extra_flags,
        "--",
        src,
        dst,
    ]


def _read_chain(store_root: Path, *, where: str) -> list[ParityLedgerEntry]:
    """Read one copy of a chain, refusing a copy that does not verify on its own."""
    try:
        entries = read_entries(store_root)
        verdict = verify_chain(store_root)
    except Exception as exc:
        raise ParityStoreError(f"{where} is unreadable: {exc}. Nothing was pushed.") from exc
    if not verdict.ok:
        raise ParityStoreError(
            f"{where} is broken at entry {verdict.first_broken}: {verdict.reason}. "
            "Nothing was pushed."
        )
    return entries


def _compare_chain(
    name: str, ours: Sequence[ParityLedgerEntry], theirs: Sequence[ParityLedgerEntry], *, host: str
) -> int:
    """Return how many entries *theirs* is ahead, or raise if the copies diverged.

    One copy must be a prefix of the other. Pushing onto a diverged chain leaves two different
    entries under one id and breaks every later link.
    """
    for mine, other in zip(ours, theirs, strict=False):
        if (mine.entry_id, mine.entry_hash) != (other.entry_id, other.entry_hash):
            raise ParityLedgerForkError(
                f"The local and {host} copies of {name}/ diverge at entry {mine.entry_id}: local "
                f"holds {mine.entry_hash[:12]}, {host} holds {other.entry_id} "
                f"{other.entry_hash[:12]}. Both were appended to separately. Nothing was pushed."
            )
    return max(0, len(theirs) - len(ours))


def _load_project_config_for_sync(start_dir: Path | None) -> ProjectConfig:
    anchor = resolve_start_dir(start_dir)
    cfg_path = find_project_config(anchor)
    if cfg_path is None:
        raise ParityStoreError(
            f"Could not find .bth.toml in project hierarchy from {anchor} to resolve remotes"
        )
    return load_project_config(cfg_path)


def sync_parity_store(
    remote_name: str = "",
    *,
    config: ProjectConfig | None = None,
    parity_store: str | Path | None = None,
    remote_store: str | None = None,
    start_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_in_repo: bool = False,
    dry_run: bool = False,
) -> ParitySyncResult:
    """Sync out-of-repo parity store with *remote_name*.

    Refuses with :class:`ParityLedgerForkError`, before pushing anything, when a ledger chain was
    appended to on both sides, and with :class:`ParityStoreError` when either copy is broken. Otherwise pushes declaration blobs, ``declarations/``, ``ledger/``,
    and ``judgements/`` out to the remote. Remote entries that are missing here are counted in
    ``remote_ahead`` and are not pulled. Then pulls ``evidence/`` and all referenced
    content-addressed blobs into a staging directory, verifying symlink-safety and SHA-256 digests
    before committing atomically into the local parity store.
    """
    t0 = time.time()
    eff_config = config if config is not None else _load_project_config_for_sync(start_dir)
    local_store, _res = require_parity_store(
        explicit=parity_store,
        start_dir=start_dir if start_dir is not None else eff_config.root,
        env=env,
        allow_in_repo=allow_in_repo,
    )

    eff_allow = allow_in_repo or (
        str((os.environ if env is None else env).get("BTH_ALLOW_IN_REPO_PARITY_STORE", ""))
        .strip()
        .lower()
        in ("1", "true", "yes")
    )

    chosen_remote = remote_name.strip()
    if not chosen_remote:
        remotes = sorted(eff_config.remotes.keys())
        if len(remotes) == 1:
            chosen_remote = remotes[0]
        elif not remotes:
            raise ValueError("No remotes configured in .bth.toml. Use 'bth remote add' first.")
        else:
            raise ValueError(
                f"Multiple remotes configured ({', '.join(remotes)}); specify one explicitly."
            )

    if chosen_remote not in eff_config.remotes:
        raise ValueError(f"Remote '{chosen_remote}' not in config")

    host, _remote_root, remote_store_path = resolve_remote_parity_store(
        chosen_remote,
        eff_config.remotes[chosen_remote],
        remote_store=remote_store,
        allow_in_repo=eff_allow,
    )

    pushed_dirs: list[str] = []
    skipped_push_dirs: list[str] = []
    for subdir in PUSH_SUBDIRS:
        if (local_store.root / subdir).is_dir():
            pushed_dirs.append(subdir)
        else:
            skipped_push_dirs.append(subdir)
    # The import list goes first: without it, a copy of the store would follow the exporter's
    # paths named in imported declaration and ledger files. Most stores have none.
    if (local_store.root / PROVENANCE_DIR).is_dir():
        pushed_dirs.insert(0, PROVENANCE_DIR)

    if dry_run:
        return ParitySyncResult(
            remote=chosen_remote,
            host=host,
            local_store=local_store.root,
            remote_store=remote_store_path,
            pushed_dirs=tuple(pushed_dirs),
            skipped_push_dirs=tuple(skipped_push_dirs),
            pulled_evidence=True,
            pulled_blobs=(),
            missing_blobs=(),
            transferred_files=0,
            duration_s=time.time() - t0,
            dry_run=True,
            ok=True,
            missing_required_blobs=(),
        )

    remote_dirs_to_create = [
        remote_store_path,
        f"{remote_store_path}/evidence",
        f"{remote_store_path}/{RECEIPTS_DIR}",
    ]
    remote_dirs_to_create.extend(f"{remote_store_path}/{sub}" for sub in pushed_dirs)
    remote_dirs_to_create.extend(f"{remote_store_path}/{chain}" for chain in _CHAINS)
    _ensure_remote_dirs(host, remote_dirs_to_create)

    transferred = 0
    remote_ahead: dict[str, int] = {}
    missing_declarations: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="bth-parity-sync-push-") as push_tmp:
        # Every chain is checked before anything is pushed.
        remote_copy = Path(push_tmp) / "remote"
        declared: set[str] = set()
        for chain, chain_root in _CHAINS.items():
            staged = remote_copy / chain
            staged.mkdir(parents=True)
            chain_src = _format_rsync_remote(host, f"{remote_store_path}/{chain}/")
            _run_rsync_cmd(
                _build_rsync_cmd(chain_src, f"{staged}/"),
                direction="check",
                remote_name=chosen_remote,
                src=chain_src,
                dst=f"{staged}/",
            )
            _collect_and_verify_staged_tree(staged, label=chain)
            ours = _read_chain(local_store.root / chain_root, where=f"The local {chain}/ chain")
            theirs = _read_chain(remote_copy / chain_root, where=f"The {host} {chain}/ chain")
            ahead = _compare_chain(chain, ours, theirs, host=host)
            if ahead:
                remote_ahead[chain] = ahead
            declared.update(e.declaration_sha256 for e in ours if e.kind == KIND_DECLARATION)

        # Blobs go before the entries that name them, so an interrupted push never leaves an entry
        # whose declaration cannot be read.
        blob_stage = ParityStore(Path(push_tmp) / "blobs")
        for sha in sorted(declared):
            if local_store.has(sha):
                atomic_write_bytes(blob_stage.blob_path(sha), local_store.get_bytes(sha))
            else:
                missing_declarations.add(sha)
        if blob_stage.root.is_dir():
            blob_src = f"{blob_stage.root}/"
            blob_dst = _format_rsync_remote(host, f"{remote_store_path}/")
            transferred += _run_rsync_cmd(
                _build_rsync_cmd(blob_src, blob_dst, extra_flags=_PUSH_FLAGS),
                direction="push",
                remote_name=chosen_remote,
                src=blob_src,
                dst=blob_dst,
            )

    for subdir in pushed_dirs:
        local_sub = local_store.root / subdir
        src = str(local_sub) + "/"
        dst = _format_rsync_remote(host, f"{remote_store_path}/{subdir}/")
        transferred += _run_rsync_cmd(
            _build_rsync_cmd(src, dst, extra_flags=_PUSH_FLAGS),
            direction="push",
            remote_name=chosen_remote,
            src=src,
            dst=dst,
        )

    pulled_blobs: list[str] = []
    missing_blobs: list[str] = []
    missing_required_blobs: list[str] = []

    with tempfile.TemporaryDirectory(prefix="bth-parity-sync-stage-") as stage_tmp:
        stage_root = Path(stage_tmp)
        stage_ev = stage_root / "evidence"
        stage_ev.mkdir(parents=True, exist_ok=True)
        ev_src = _format_rsync_remote(host, f"{remote_store_path}/evidence/")
        ev_dst = str(stage_ev) + "/"
        transferred += _run_rsync_cmd(
            _build_rsync_cmd(ev_src, ev_dst),
            direction="pull",
            remote_name=chosen_remote,
            src=ev_src,
            dst=ev_dst,
        )
        staged_ev_files = _collect_and_verify_staged_tree(stage_ev, label="evidence")

        # Receipts of parity-run runs: without them the pulled evidence names unknown runs.
        stage_receipts = stage_root / RECEIPTS_DIR
        stage_receipts.mkdir(parents=True, exist_ok=True)
        rc_src = _format_rsync_remote(host, f"{remote_store_path}/{RECEIPTS_DIR}/")
        rc_dst = str(stage_receipts) + "/"
        transferred += _run_rsync_cmd(
            _build_rsync_cmd(rc_src, rc_dst),
            direction="pull",
            remote_name=chosen_remote,
            src=rc_src,
            dst=rc_dst,
        )
        new_receipts, receipt_blobs = _staged_receipts(stage_receipts, local_store.root)

        local_evidence = local_store.root / "evidence"
        if os.path.islink(local_evidence):
            raise ParityBundleIntegrityError(
                f"Refusing symlinked local parity evidence directory: {local_evidence}"
            )
        req_stage, all_stage = collect_evidence_referenced_blobs(stage_ev)
        req_local, all_local = collect_evidence_referenced_blobs(local_evidence)
        required_shas = req_stage | req_local | receipt_blobs
        all_shas = all_stage | all_local | receipt_blobs

        blobs_to_pull = sorted(sha for sha in all_shas if not local_store.has(sha))
        verified_blobs: dict[str, bytes] = {}

        if blobs_to_pull:
            stage_blobs = stage_root / "blobs"
            stage_blobs.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="bth-parity-blobs-",
                suffix=".txt",
                delete=False,
            ) as tf:
                tmp_list_path = Path(tf.name)
                for sha in blobs_to_pull:
                    tf.write(f"{sha[:2]}/{sha}\n")
            try:
                blob_src = _format_rsync_remote(host, f"{remote_store_path}/")
                blob_dst = str(stage_blobs) + "/"
                transferred += _run_rsync_cmd(
                    _build_rsync_cmd(
                        blob_src,
                        blob_dst,
                        extra_flags=("--ignore-missing-args", f"--files-from={tmp_list_path}"),
                    ),
                    direction="pull",
                    remote_name=chosen_remote,
                    src=blob_src,
                    dst=blob_dst,
                )
            finally:
                with contextlib.suppress(OSError):
                    tmp_list_path.unlink(missing_ok=True)

            _collect_and_verify_staged_tree(stage_blobs, label="blobs")
            for sha in blobs_to_pull:
                staged_blob = stage_blobs / sha[:2] / sha
                if not os.path.lexists(staged_blob):
                    missing_blobs.append(sha)
                    continue
                data = staged_blob.read_bytes()
                actual = hashlib.sha256(data).hexdigest()
                if actual != sha:
                    raise ParityBundleIntegrityError(
                        f"Parity store blob corruption for {sha}: expected {sha}, got {actual}"
                    )
                verified_blobs[sha] = data

        # Commit only after ALL staged evidence entries and blobs verified cleanly.
        for sha, data in verified_blobs.items():
            local_store.put_bytes(data)
            pulled_blobs.append(sha)

        if staged_ev_files:
            local_evidence.mkdir(parents=True, exist_ok=True)
        for staged_file, rel_posix in staged_ev_files:
            dest_file = local_evidence.joinpath(*rel_posix.split("/"))
            if os.path.lexists(dest_file):
                if os.path.islink(dest_file):
                    raise ParityBundleIntegrityError(
                        f"Refusing symlink in local parity evidence: {dest_file}"
                    )
                continue
            atomic_write_bytes(dest_file, staged_file.read_bytes())

        for staged_file, rel_posix in new_receipts:
            dest_file = local_store.root.joinpath(RECEIPTS_DIR, *rel_posix.split("/"))
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(dest_file, staged_file.read_bytes())

        missing_required_blobs = sorted(
            {s for s in missing_blobs if s in required_shas} | missing_declarations
        )

    return ParitySyncResult(
        remote=chosen_remote,
        host=host,
        local_store=local_store.root,
        remote_store=remote_store_path,
        pushed_dirs=tuple(pushed_dirs),
        skipped_push_dirs=tuple(skipped_push_dirs),
        pulled_evidence=True,
        pulled_blobs=tuple(pulled_blobs),
        missing_blobs=tuple(missing_blobs),
        transferred_files=transferred,
        duration_s=time.time() - t0,
        dry_run=False,
        ok=len(missing_required_blobs) == 0,
        missing_required_blobs=tuple(missing_required_blobs),
        remote_ahead=remote_ahead,
    )
