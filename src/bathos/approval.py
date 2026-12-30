"""Human-only T2-32 campaign approval, commit-binding verification, and status inspection (#3633).

Wire-, file-, and git-compatible with ``aminx_ensemble.campaign.approval``,
``scripts/remote/approval_bind.py``, and ``xtrax.loop.campaign_approval_gate``.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.config import load_campaign_approval_config
from bathos.errors import (
    EXCEPTION_TO_CODE,
    ApprovalAgentRefusedError,
    ApprovalBindingMismatchError,
    ApprovalDuplicateError,
    ApprovalExpiredError,
    ApprovalMissingError,
    ApprovalOwnerMismatchError,
    BathosErrorCode,
    CampaignApprovalError,
)
from bathos.sidecar import parse_sidecar
from bathos.stepback.escalation import AGENT_ENV_VARS as _STEPBACK_AGENT_ENV_VARS
from bathos.telemetry import event as telemetry_event
from bathos.workspace import resolve_workspace

if TYPE_CHECKING:
    from bathos.closing import ApprovalChecker, ApprovalCheckResult, ClosingApprovalContext

# Module aliases matching aminx_ensemble / xtrax naming conventions.
NoMatchingApprovalError = ApprovalMissingError
DuplicateApprovalError = ApprovalDuplicateError
BindingMismatchError = ApprovalBindingMismatchError
OwnerMismatchError = ApprovalOwnerMismatchError

APPROVAL_AGENT_ENV_VARS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *_STEPBACK_AGENT_ENV_VARS,
            "CLAUDE_CODE_SESSION_ID",
            "BTH_AGENT_SESSION",
            "CODEX_CI",
            "CURSOR_AGENT",
            "OPENCODE_AGENT",
        )
    )
)

FRESHNESS_SKIP_ENV_VARS: tuple[str, ...] = (
    "XTRAX_FRESHNESS_SKIP_TTL",
    "XTRAX_FRESHNESS_SKIP_PROBE",
)

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_OWNER_LINE_RE = re.compile(r"^([^<>]+?)\s*<([^<>\s@]+@[^<>\s@]+)>$")
_FUTURE_SKEW = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class OwnerIdentity:
    """Parsed `<approvals_dir>/gates/OWNER` identity (and `#3324` integration seam)."""

    name: str
    email: str
    raw: str
    source: str = "owner_file"


@dataclass(frozen=True, slots=True)
class GateEntry:
    """Single `[[gates]]` ledger entry from `<approvals_dir>/gates/<batch>.gates.toml`."""

    id: str
    event_ref: str | None
    attested_at: str
    ttl_days: float
    attested_by: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class RequestCampaignEntry:
    """Single `[[campaign]]` entry inside `<approvals_dir>/<batch>.request.toml`."""

    campaign_id: str
    commit: str
    campaign_sha256: str
    sidecars: tuple[str, ...]
    sidecar_sha256: tuple[str, ...]
    script_sha256: tuple[str, ...]
    targets_sha256: str
    inputs_sha256: str
    proposed_note: str
    budget: dict[str, Any] = field(default_factory=dict)
    outcomes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """Parsed `<approvals_dir>/<batch>.request.toml`."""

    batch: str
    requested_at: str
    ttl_days: float
    campaigns: tuple[RequestCampaignEntry, ...]
    source_path: Path | None = None


@dataclass(frozen=True, slots=True)
class VerifiedCampaignApproval:
    """Verified T2-32 campaign approval record."""

    campaign_id: str
    batch: str
    approved_commit: str
    target_commit: str
    owner: OwnerIdentity
    gate_entry: GateEntry
    bind_fields: dict[str, str]
    campaign_path: str
    sidecars: tuple[str, ...]
    attested_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    """Result returned by `approve_batch_request`."""

    ok: bool
    batch: str
    campaign_ids: tuple[str, ...]
    approved_commit: str
    head_commit: str | None
    tag_name: str | None
    owner: OwnerIdentity
    gates_path: Path
    dry_run: bool
    bootstrapped_owner: bool
    renewed: bool
    pushed: bool
    expires_at: str
    verified: tuple[VerifiedCampaignApproval, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "batch": self.batch,
            "campaign_ids": list(self.campaign_ids),
            "approved_commit": self.approved_commit,
            "head_commit": self.head_commit,
            "tag_name": self.tag_name,
            "owner": self.owner.raw,
            "gates_path": str(self.gates_path),
            "dry_run": self.dry_run,
            "bootstrapped_owner": self.bootstrapped_owner,
            "renewed": self.renewed,
            "pushed": self.pushed,
            "expires_at": self.expires_at,
        }


# ---------------------------------------------------------------------------
# Low-level helpers & validation
# ---------------------------------------------------------------------------


def _emit_telemetry(event_name: str, **fields: Any) -> None:
    """Best-effort structured telemetry emission (never carries secret payloads)."""
    with contextlib.suppress(Exception):
        telemetry_event(event_name, **fields)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_ttl_days(value: Any, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CampaignApprovalError(
            f"{context}: ttl_days must be a positive finite number, got {value!r}"
        )
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0:
        raise CampaignApprovalError(
            f"{context}: ttl_days must be > 0 and finite, got {value!r}"
        )
    return fval


def _parse_iso_utc(
    raw: Any,
    context: str,
    *,
    exc_cls: type[CampaignApprovalError] = CampaignApprovalError,
) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        err = exc_cls(f"{context}: missing or invalid timestamp {raw!r}")
        raise err
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError as exc:
        err = exc_cls(f"{context}: invalid ISO-8601 timestamp {raw!r}: {exc}")
        raise err from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _check_no_freshness_skip() -> None:
    for var in FRESHNESS_SKIP_ENV_VARS:
        if var in os.environ:
            _emit_telemetry("approval.refused", reason="freshness_skip_env", env_var=var)
            raise CampaignApprovalError(
                f"Refusing approval: forbidden environment variable {var} is set"
            )


def detect_agent_env_vars() -> list[str]:
    """Return any non-empty agent/autonomous environment variable names."""
    return [var for var in APPROVAL_AGENT_ENV_VARS if os.environ.get(var)]


def require_human_approval_environment(*, interactive_tty: bool | None = None) -> None:
    """Enforce human-only pre-flight guards (agent env, freshness skip, interactive TTY)."""
    agent_vars = detect_agent_env_vars()
    if agent_vars:
        _emit_telemetry("approval.refused", reason="agent_env", env_vars=agent_vars)
        raise ApprovalAgentRefusedError(
            f"Campaign approval is human-only; refused because autonomous agent env var(s) "
            f"are set: {', '.join(agent_vars)}"
        )

    _check_no_freshness_skip()

    tty_ok = (sys.stdin.isatty() and sys.stdout.isatty()) if interactive_tty is None else bool(interactive_tty)
    if not tty_ok:
        _emit_telemetry("approval.refused", reason="non_tty")
        raise ApprovalAgentRefusedError(
            "Campaign approval requires an interactive terminal (TTY stdin and stdout)"
        )


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _git_run(
    args: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = None
    if env is not None:
        run_env = os.environ.copy()
        run_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=run_env,
    )


def _git_run_bytes(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )


def _git_checked(
    args: list[str],
    cwd: Path,
    *,
    exc_cls: type[CampaignApprovalError] = CampaignApprovalError,
    context: str = "",
    env: dict[str, str] | None = None,
) -> str:
    res = _git_run(args, cwd=cwd, env=env)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        prefix = f"{context}: " if context else ""
        err = exc_cls(f"{prefix}git {' '.join(args)} failed: {detail}")
        raise err
    return res.stdout


def _git_bytes_checked(
    args: list[str],
    cwd: Path,
    *,
    exc_cls: type[CampaignApprovalError] = CampaignApprovalError,
    context: str = "",
) -> bytes:
    res = _git_run_bytes(args, cwd=cwd)
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", errors="replace").strip() or f"exit code {res.returncode}"
        prefix = f"{context}: " if context else ""
        err = exc_cls(f"{prefix}git {' '.join(args)} failed: {detail}")
        raise err
    return res.stdout


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        root = Path(repo_root).resolve()
    else:
        root = resolve_workspace().fs_root.resolve()
    top = _git_checked(
        ["rev-parse", "--show-toplevel"],
        cwd=root,
        context="Repository check",
    ).strip()
    return Path(top).resolve()


def _normalize_repo_path(path: str | Path, repo_root: Path) -> str | None:
    raw = os.fspath(path)
    if not raw or "\\" in raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        resolved_root = repo_root.resolve()
        try:
            p = p.relative_to(repo_root)
        except ValueError:
            try:
                p = p.relative_to(resolved_root)
            except ValueError:
                return None
    norm = posixpath.normpath(p.as_posix())
    if norm in (".", "..") or norm.startswith("../") or posixpath.isabs(norm):
        return None
    return norm


def _canonical_repo_path(path: str | Path, repo_root: Path) -> str | None:
    root = os.path.realpath(repo_root)
    p = os.fspath(path)
    real = os.path.realpath(p if os.path.isabs(p) else os.path.join(root, p))
    rel = os.path.relpath(real, root)
    if rel in (".", "..") or rel.startswith(".." + os.sep):
        return None
    return Path(rel).as_posix()


def _canonical_repo_path_at_commit(
    path: str | Path,
    repo_root: Path,
    commit: str,
) -> str | None:
    norm = _normalize_repo_path(path, repo_root)
    if norm is None:
        p = Path(path)
        if p.is_absolute():
            real_root = Path(os.path.realpath(repo_root))
            try:
                norm = _normalize_repo_path(str(p.relative_to(real_root)), repo_root)
            except ValueError:
                return None
    if norm is None:
        return None

    parts = [pt for pt in norm.split("/") if pt]
    resolved: list[str] = []
    idx = 0
    steps = 0
    while idx < len(parts):
        part = parts[idx]
        if part in ("", "."):
            idx += 1
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
            idx += 1
            continue
        cand = "/".join([*resolved, part])
        ls_res = _git_run(["ls-tree", commit, "--", cand], cwd=repo_root)
        if ls_res.returncode != 0:
            raise ApprovalBindingMismatchError(
                f"git ls-tree failed resolving '{cand}' at {commit}: {ls_res.stderr.strip()}"
            )
        if ls_res.stdout.strip():
            first_line = ls_res.stdout.strip().splitlines()[0]
            mode, obj_type, _rest = first_line.split(None, 2)
            if mode == "120000" and obj_type == "blob":
                steps += 1
                if steps > 32:
                    return None
                blob = _git_bytes_checked(
                    ["cat-file", "blob", f"{commit}:{cand}"],
                    cwd=repo_root,
                    exc_cls=ApprovalBindingMismatchError,
                    context=f"Cannot read symlink '{cand}' at {commit}",
                )
                target = blob.decode("utf-8", errors="replace").strip()
                if posixpath.isabs(target):
                    return None
                parts = [*resolved, *target.split("/"), *parts[idx + 1 :]]
                resolved = []
                idx = 0
                continue
        resolved.append(part)
        idx += 1
    out = "/".join(resolved)
    if not out or out in (".", "..") or out.startswith("../"):
        return None
    return out


# ---------------------------------------------------------------------------
# Note, OWNER, Request, and Gate TOML parsers & formatters
# ---------------------------------------------------------------------------


def parse_bind_note(note: str) -> dict[str, str]:
    """Parse a `bind:` note string into key-value pairs (wire-compatible with aminx_ensemble)."""
    fields: dict[str, str] = {}
    raw = note.strip()
    if not raw.startswith("bind:"):
        return fields
    content = raw[len("bind:") :].strip()
    for item in content.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        key, val = item.split("=", 1)
        fields[key.strip()] = val.strip()
    return fields


def format_bind_note(
    *,
    campaign_sha256: str,
    sidecar_sha256: str | Sequence[str],
    script_sha256: str | Sequence[str],
    targets_sha256: str | Sequence[str],
    inputs_sha256: str | Sequence[str],
    approved_commit: str,
) -> str:
    """Format binding note byte-for-byte identically to `aminx_ensemble.campaign.approval.format_bind_note`."""
    sc_str = (
        sidecar_sha256
        if isinstance(sidecar_sha256, str)
        else ",".join(sidecar_sha256)
    )
    sp_str = (
        script_sha256
        if isinstance(script_sha256, str)
        else ",".join(script_sha256)
    )
    tg_str = (
        targets_sha256
        if isinstance(targets_sha256, str)
        else ",".join(targets_sha256)
    )
    in_str = (
        inputs_sha256
        if isinstance(inputs_sha256, str)
        else ",".join(inputs_sha256)
    )
    return (
        f"bind: campaign_sha256={campaign_sha256}; "
        f"sidecar_sha256={sc_str}; "
        f"script_sha256={sp_str}; "
        f"targets_sha256={tg_str}; "
        f"inputs_sha256={in_str}; "
        f"approved_commit={approved_commit}"
    )


def _parse_owner_text(raw_text: str, location: str, *, source: str = "owner_file") -> OwnerIdentity:
    lines = raw_text.splitlines()
    if len(lines) != 1:
        raise ApprovalOwnerMismatchError(
            f"OWNER file at {location} must be a single non-empty line 'Name <email>', "
            f"found {len(lines)} lines"
        )
    line = lines[0].strip()
    if not line:
        raise ApprovalOwnerMismatchError(f"OWNER file at {location} is empty")
    match = _OWNER_LINE_RE.fullmatch(line)
    if not match:
        raise ApprovalOwnerMismatchError(
            f"OWNER file at {location} must match 'Name <email@example.com>', got {line!r}"
        )
    name = match.group(1).strip()
    email = match.group(2).strip()
    if not name or not email:
        raise ApprovalOwnerMismatchError(
            f"OWNER file at {location} has empty name or email: {line!r}"
        )
    return OwnerIdentity(name=name, email=email, raw=f"{name} <{email}>", source=source)


def resolve_owner_identity(
    repo_root: Path | str,
    approvals_dir: str | Path | None = None,
) -> OwnerIdentity:
    """Resolve and validate `<approvals_dir>/gates/OWNER` into `OwnerIdentity`."""
    root = Path(repo_root).resolve()
    if approvals_dir is None:
        cfg = load_campaign_approval_config(root)
        app_dir = Path(cfg.approvals_dir)
    else:
        app_dir = Path(approvals_dir)
    owner_path = (app_dir if app_dir.is_absolute() else root / app_dir) / "gates" / "OWNER"
    if not owner_path.is_file():
        raise ApprovalOwnerMismatchError(f"Missing OWNER file at {owner_path}")
    try:
        text = owner_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ApprovalOwnerMismatchError(f"Cannot read OWNER file at {owner_path}: {exc}") from exc
    return _parse_owner_text(text, str(owner_path))


def _parse_str_list(raw: Any, field_name: str, context: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise CampaignApprovalError(f"{context}: '{field_name}' must be a list of strings")
    return tuple(raw)


def parse_request_toml(path: Path | str) -> ApprovalRequest:
    """Parse and validate `<approvals_dir>/<batch>.request.toml`."""
    req_path = Path(path)
    if not req_path.is_file():
        raise CampaignApprovalError(f"Approval request file not found: {req_path}")
    try:
        data = tomllib.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CampaignApprovalError(f"Failed to parse request TOML {req_path}: {exc}") from exc

    batch = data.get("batch")
    if not isinstance(batch, str) or not batch.strip():
        raise CampaignApprovalError(f"{req_path}: missing non-empty 'batch' string")
    req_at = data.get("requested_at")
    _parse_iso_utc(req_at, f"{req_path} requested_at")
    ttl_days = _validate_ttl_days(data.get("ttl_days"), f"{req_path}")

    raw_campaigns = data.get("campaign")
    if not isinstance(raw_campaigns, list) or not raw_campaigns:
        raise CampaignApprovalError(f"{req_path}: missing non-empty [[campaign]] array")

    entries: list[RequestCampaignEntry] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_campaigns):
        ctx = f"{req_path} [[campaign]][{idx}]"
        if not isinstance(item, dict):
            raise CampaignApprovalError(f"{ctx}: must be a table")
        cid = item.get("campaign_id")
        if not isinstance(cid, str) or not cid.strip():
            raise CampaignApprovalError(f"{ctx}: missing non-empty 'campaign_id'")
        if cid in seen_ids:
            raise CampaignApprovalError(f"{ctx}: duplicate campaign_id '{cid}' in request")
        seen_ids.add(cid)

        commit = item.get("commit")
        if not isinstance(commit, str) or not _HEX40_RE.fullmatch(commit):
            raise ApprovalBindingMismatchError(
                f"{ctx}: 'commit' must be a full 40-hex commit SHA, got {commit!r}"
            )
        camp_sha = item.get("campaign_sha256")
        if not isinstance(camp_sha, str) or not _HEX64_RE.fullmatch(camp_sha):
            raise ApprovalBindingMismatchError(
                f"{ctx}: 'campaign_sha256' must be a 64-hex SHA-256, got {camp_sha!r}"
            )

        sidecars = _parse_str_list(item.get("sidecars"), "sidecars", ctx)
        if not sidecars:
            raise CampaignApprovalError(f"{ctx}: 'sidecars' must be non-empty")
        sc_hashes = _parse_str_list(item.get("sidecar_sha256"), "sidecar_sha256", ctx)
        sp_hashes = _parse_str_list(item.get("script_sha256", []), "script_sha256", ctx)

        tg_sha = item.get("targets_sha256")
        in_sha = item.get("inputs_sha256")
        if not isinstance(tg_sha, str) or not isinstance(in_sha, str):
            raise CampaignApprovalError(
                f"{ctx}: 'targets_sha256' and 'inputs_sha256' must be strings"
            )
        proposed_note = item.get("proposed_note")
        if not isinstance(proposed_note, str) or not proposed_note.strip().startswith("bind:"):
            raise ApprovalBindingMismatchError(
                f"{ctx}: 'proposed_note' must be a valid 'bind: ...' string"
            )

        budget = item.get("budget", {})
        if not isinstance(budget, dict):
            raise CampaignApprovalError(f"{ctx}: 'budget' must be a table")
        outcomes = item.get("outcomes", {})
        if not isinstance(outcomes, dict):
            raise CampaignApprovalError(f"{ctx}: 'outcomes' must be a table")

        entries.append(
            RequestCampaignEntry(
                campaign_id=cid,
                commit=commit,
                campaign_sha256=camp_sha,
                sidecars=sidecars,
                sidecar_sha256=sc_hashes,
                script_sha256=sp_hashes,
                targets_sha256=tg_sha,
                inputs_sha256=in_sha,
                proposed_note=proposed_note,
                budget=dict(budget),
                outcomes=dict(outcomes),
            )
        )

    return ApprovalRequest(
        batch=batch,
        requested_at=str(req_at),
        ttl_days=ttl_days,
        campaigns=tuple(entries),
        source_path=req_path,
    )


def _parse_gates_data(data: dict[str, Any], source_desc: str) -> list[GateEntry]:
    raw_gates = data.get("gates")
    if raw_gates is None:
        return []
    if not isinstance(raw_gates, list):
        raise ApprovalMissingError(f"{source_desc}: 'gates' must be an array of tables")
    entries: list[GateEntry] = []
    for idx, item in enumerate(raw_gates):
        if not isinstance(item, dict):
            raise CampaignApprovalError(f"{source_desc}: [[gates]][{idx}] must be a table")
        gid = item.get("id")
        if not isinstance(gid, str) or not gid.strip():
            raise CampaignApprovalError(f"{source_desc}: [[gates]][{idx}] missing 'id'")
        event_ref = item.get("event_ref")
        if event_ref is not None and not isinstance(event_ref, str):
            raise CampaignApprovalError(f"{source_desc}: [[gates]][{idx}] event_ref must be str")
        attested_at = item.get("attested_at", "")
        attested_by = item.get("attested_by", "")
        note = item.get("note", "")
        if gid == "T2-32":
            if not isinstance(attested_at, str) or not attested_at.strip():
                raise CampaignApprovalError(
                    f"{source_desc}: T2-32 gate for {event_ref!r} missing attested_at"
                )
            ttl_days = _validate_ttl_days(
                item.get("ttl_days"), f"{source_desc} T2-32 ({event_ref})"
            )
            if not isinstance(attested_by, str) or not attested_by.strip():
                raise ApprovalOwnerMismatchError(
                    f"{source_desc}: T2-32 gate for {event_ref!r} missing attested_by"
                )
            if not isinstance(note, str):
                raise ApprovalBindingMismatchError(
                    f"{source_desc}: T2-32 gate for {event_ref!r} note must be a string"
                )
        else:
            raw_ttl = item.get("ttl_days", 0.0)
            ttl_days = 0.0 if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, (int, float)) else float(raw_ttl)
        entries.append(
            GateEntry(
                id=gid,
                event_ref=event_ref,
                attested_at=str(attested_at),
                ttl_days=ttl_days,
                attested_by=str(attested_by),
                note=str(note),
            )
        )
    return entries


def parse_gates_toml(path: Path | str) -> list[GateEntry]:
    """Parse `<approvals_dir>/gates/<batch>.gates.toml` into `GateEntry` records."""
    gates_path = Path(path)
    if not gates_path.is_file():
        raise ApprovalMissingError(f"Gates file not found: {gates_path}")
    try:
        data = tomllib.loads(gates_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ApprovalMissingError(f"Failed to parse gates file {gates_path}: {exc}") from exc
    return _parse_gates_data(data, str(gates_path))


# ---------------------------------------------------------------------------
# TOML serialization helpers (matching aminx_ensemble formatting)
# ---------------------------------------------------------------------------


def _format_toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key)


def _format_toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_toml_scalar(v) for v in value) + "]"
    return json.dumps(str(value))


def _append_toml_table(lines: list[str], prefix: tuple[str, ...], table: dict[str, Any]) -> None:
    scalars: list[tuple[str, Any]] = []
    nested: list[tuple[str, dict[str, Any]]] = []
    for key, val in table.items():
        if isinstance(val, dict):
            nested.append((str(key), val))
        else:
            scalars.append((str(key), val))

    if scalars or not nested:
        lines.append("[" + ".".join(_format_toml_key(part) for part in prefix) + "]")
        for key, val in scalars:
            lines.append(f"{_format_toml_key(key)} = {_format_toml_scalar(val)}")

    for key, subtable in nested:
        _append_toml_table(lines, (*prefix, key), subtable)


def _render_gates_toml(gate_dicts: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for item in gate_dicts:
        lines = ["[[gates]]"]
        scalars: list[tuple[str, Any]] = []
        nested: list[tuple[str, dict[str, Any]]] = []
        preferred_order = ("id", "event_ref", "attested_at", "ttl_days", "attested_by", "note")
        ordered_keys = [k for k in preferred_order if k in item] + [
            k for k in item if k not in preferred_order
        ]
        for key in ordered_keys:
            val = item[key]
            if isinstance(val, dict):
                nested.append((str(key), val))
            else:
                scalars.append((str(key), val))
        for key, val in scalars:
            lines.append(f"{_format_toml_key(key)} = {_format_toml_scalar(val)}")
        for key, sub in nested:
            _append_toml_table(lines, ("gates", key), sub)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n" if blocks else ""


# ---------------------------------------------------------------------------
# Campaign / sidecar / script / target / input extraction & digest checks
# ---------------------------------------------------------------------------


def _extract_campaign_sidecars(camp_data: dict[str, Any]) -> list[str]:
    raw_sidecars = camp_data.get("sidecar") or camp_data.get("sidecars")
    if isinstance(raw_sidecars, list):
        return [str(sc) for sc in raw_sidecars if sc]
    if isinstance(raw_sidecars, str) and raw_sidecars:
        return [raw_sidecars]
    return []


def _extract_sidecar_script_path(sc_data: dict[str, Any]) -> str | None:
    direct = sc_data.get("script_path") or sc_data.get("script")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for section in ("experiment", "metadata"):
        sub = sc_data.get(section)
        if isinstance(sub, dict):
            nested = sub.get("script_path") or sub.get("script")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _iter_layout_scripts(camp_data: dict[str, Any]) -> list[tuple[str, object]]:
    raw_layout = camp_data.get("layout") or camp_data.get("run_layout", [])
    if isinstance(raw_layout, dict):
        raw_tasks = raw_layout.get("tasks", [raw_layout])
    elif isinstance(raw_layout, list):
        raw_tasks = raw_layout
    else:
        raw_tasks = []

    entries: list[tuple[str, object]] = []
    for idx, item in enumerate(raw_tasks):
        if isinstance(item, dict) and "script" in item and item["script"] is not None:
            entries.append((str(item.get("name", f"task_{idx}")), item["script"]))
    return entries


def _is_approval_bound(camp_data: dict[str, Any]) -> bool:
    if camp_data.get("approval_required") is True:
        return True
    if camp_data.get("confirmatory") is True:
        return True
    return camp_data.get("campaign_mode") in ("confirmation", "sequential")


def _validate_confirmatory_mode(camp_data: dict[str, Any]) -> str | None:
    mode = camp_data.get("campaign_mode", "exploration")
    if "confirmatory" in camp_data:
        conf = camp_data.get("confirmatory")
        if mode in ("confirmation", "sequential") and not conf:
            return f"Mismatched campaign: campaign_mode='{mode}' but confirmatory=false"
        if mode == "exploration" and conf:
            return "Mismatched campaign: campaign_mode='exploration' but confirmatory=true"
    return None


def _git_blob_exists(repo_root: Path, commit: str, rel_path: str) -> bool:
    res = _git_run(["cat-file", "-e", f"{commit}:{rel_path}"], cwd=repo_root)
    return res.returncode == 0


def _read_blob_at_commit(
    repo_root: Path,
    commit: str,
    raw_path: str | Path,
    *,
    context: str,
    exc_cls: type[CampaignApprovalError] = ApprovalBindingMismatchError,
) -> tuple[str, bytes]:
    canon = _canonical_repo_path_at_commit(raw_path, repo_root, commit)
    if canon is None:
        err = exc_cls(f"{context}: path '{raw_path}' escapes repository at {commit}")
        raise err
    blob = _git_bytes_checked(
        ["cat-file", "blob", f"{commit}:{canon}"],
        cwd=repo_root,
        exc_cls=exc_cls,
        context=f"{context} ('{canon}' at {commit})",
    )
    return canon, blob


def _assert_working_tree_matches_blob(
    repo_root: Path,
    raw_path: str | Path,
    expected_sha: str,
    commit: str,
    *,
    context: str,
) -> None:
    canon_wt = _canonical_repo_path(raw_path, repo_root)
    if canon_wt is None:
        raise ApprovalBindingMismatchError(
            f"{context}: working-tree path '{raw_path}' escapes repository"
        )
    disk_file = repo_root / canon_wt
    if not disk_file.is_file():
        raise ApprovalBindingMismatchError(
            f"{context}: file not found in working tree: {disk_file}"
        )
    disk_sha = _sha256_bytes(disk_file.read_bytes())
    if disk_sha != expected_sha:
        raise ApprovalBindingMismatchError(
            f"{context}: '{raw_path}' differs from approved commit {commit} "
            f"(working={disk_sha}, committed={expected_sha})"
        )


def _resolve_and_hash_resource_list(
    raw_items: Any,
    repo_root: Path,
    commit: str,
    *,
    kind: str,
    check_working_tree: bool,
    exc_cls: type[CampaignApprovalError] = ApprovalBindingMismatchError,
) -> list[str]:
    """Hash declared `targets` or `inputs`: git blob at `C` when tracked, else working tree; fail closed if missing."""
    if raw_items is None:
        return []
    items = raw_items if isinstance(raw_items, list) else [raw_items]
    hashes: list[str] = []
    for raw_item in items:
        if not isinstance(raw_item, str) or not raw_item.strip():
            err = exc_cls(f"Declared {kind} path must be a non-empty string, got {raw_item!r}")
            raise err
        canon_c = _canonical_repo_path_at_commit(raw_item, repo_root, commit)
        if canon_c is None:
            err = exc_cls(f"Declared {kind} path '{raw_item}' is outside the repository")
            raise err
        if _git_blob_exists(repo_root, commit, canon_c):
            blob = _git_bytes_checked(
                ["cat-file", "blob", f"{commit}:{canon_c}"],
                cwd=repo_root,
                exc_cls=exc_cls,
                context=f"Declared {kind} '{canon_c}' at {commit}",
            )
            c_sha = _sha256_bytes(blob)
            if check_working_tree:
                _assert_working_tree_matches_blob(
                    repo_root, raw_item, c_sha, commit, context=f"Declared {kind}"
                )
            hashes.append(c_sha)
        else:
            canon_wt = _canonical_repo_path(raw_item, repo_root)
            if canon_wt is None:
                err = exc_cls(f"Declared {kind} path '{raw_item}' resolves outside repository")
                raise err
            disk_file = repo_root / canon_wt
            if not disk_file.is_file():
                err = exc_cls(
                    f"Declared {kind} file '{raw_item}' not found at commit {commit} or working tree"
                )
                raise err
            hashes.append(_sha256_bytes(disk_file.read_bytes()))
    return hashes


def _resolve_sidecar_script_at_commit(
    script_rel: str,
    sc_canon: str,
    repo_root: Path,
    commit: str,
    *,
    check_working_tree: bool,
    exc_cls: type[CampaignApprovalError] = ApprovalBindingMismatchError,
) -> tuple[str, str]:
    """Resolve and hash a sidecar's declared script at `commit` (repo-relative or sidecar-dir-relative)."""
    candidates = [script_rel]
    sc_parent = posixpath.dirname(sc_canon)
    if sc_parent:
        candidates.append(posixpath.join(sc_parent, script_rel))

    for cand in candidates:
        canon = _canonical_repo_path_at_commit(cand, repo_root, commit)
        if canon is not None and _git_blob_exists(repo_root, commit, canon):
            blob = _git_bytes_checked(
                ["cat-file", "blob", f"{commit}:{canon}"],
                cwd=repo_root,
                exc_cls=exc_cls,
                context=f"Bound script '{canon}' at {commit}",
            )
            c_sha = _sha256_bytes(blob)
            if check_working_tree:
                _assert_working_tree_matches_blob(
                    repo_root, cand, c_sha, commit, context="Bound script"
                )
            return canon, c_sha

    err = exc_cls(
        f"Bound script '{script_rel}' declared by sidecar '{sc_canon}' not found at commit {commit}"
    )
    raise err


def _find_campaign_at_commit(
    campaign_id: str,
    repo_root: Path,
    commit: str,
    campaigns_dir: str,
    *,
    campaign_path: Path | str | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Locate campaign TOML at `commit`, returning `(canon_rel, parsed_dict, sha256)`."""
    if campaign_path is not None:
        rel_norm = _normalize_repo_path(campaign_path, repo_root)
        if rel_norm is None:
            raise ApprovalBindingMismatchError(
                f"Campaign path '{campaign_path}' is outside repository"
            )
        canon, blob = _read_blob_at_commit(
            repo_root, commit, rel_norm, context=f"Campaign '{campaign_id}'"
        )
        try:
            data = tomllib.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ApprovalBindingMismatchError(
                f"Cannot parse campaign '{canon}' at {commit}: {exc}"
            ) from exc
        if data.get("campaign_id") != campaign_id:
            raise ApprovalBindingMismatchError(
                f"Campaign file '{canon}' has campaign_id={data.get('campaign_id')!r}, expected {campaign_id!r}"
            )
        return canon, data, _sha256_bytes(blob)

    ls_res = _git_checked(
        ["ls-tree", "-r", "--name-only", commit, "--", f"{campaigns_dir}/"],
        cwd=repo_root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"Listing {campaigns_dir}/ at {commit}",
    )
    prefix = f"{campaigns_dir}/"
    matches: list[tuple[str, dict[str, Any], str]] = []
    for raw_line in ls_res.splitlines():
        rel = raw_line.strip()
        if not rel or not rel.endswith(".toml") or "/" in rel[len(prefix) :]:
            continue
        canon, blob = _read_blob_at_commit(
            repo_root, commit, rel, context=f"Campaign scan '{rel}'"
        )
        try:
            data = tomllib.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ApprovalBindingMismatchError(
                f"Cannot parse campaign TOML '{canon}' at {commit}: {exc}"
            ) from exc
        if data.get("campaign_id") == campaign_id:
            matches.append((canon, data, _sha256_bytes(blob)))

    if not matches:
        raise ApprovalBindingMismatchError(
            f"Could not locate campaign TOML for '{campaign_id}' under {campaigns_dir}/ at {commit}"
        )
    if len(matches) > 1:
        paths = ", ".join(m[0] for m in matches)
        raise ApprovalBindingMismatchError(
            f"Multiple campaign TOMLs match '{campaign_id}' at {commit}: {paths}"
        )
    return matches[0]


def _verify_layout_scripts_at_commit(
    camp_data: dict[str, Any],
    repo_root: Path,
    commit: str,
    *,
    check_working_tree: bool,
) -> None:
    for task_name, raw_script in _iter_layout_scripts(camp_data):
        if not isinstance(raw_script, str) or not raw_script.strip():
            raise ApprovalBindingMismatchError(
                f"Layout task '{task_name}' script must be a non-empty path"
            )
        canon, blob = _read_blob_at_commit(
            repo_root,
            commit,
            raw_script,
            context=f"Layout task '{task_name}' script",
        )
        c_sha = _sha256_bytes(blob)
        if check_working_tree:
            _assert_working_tree_matches_blob(
                repo_root,
                raw_script,
                c_sha,
                commit,
                context=f"Layout task '{task_name}' script '{canon}'",
            )


def _compute_campaign_digests_at_commit(
    camp_data: dict[str, Any],
    camp_sha: str,
    repo_root: Path,
    commit: str,
    *,
    check_working_tree: bool,
) -> dict[str, Any]:
    """Compute campaign/sidecar/script/targets/inputs digests at `commit` (and check working tree)."""
    sidecar_list = _extract_campaign_sidecars(camp_data)
    if not sidecar_list:
        raise ApprovalBindingMismatchError("Campaign declares no sidecar paths")

    sc_hashes: list[str] = []
    sp_hashes: list[str] = []
    sc_blobs: list[tuple[str, bytes]] = []

    for sc_rel in sidecar_list:
        sc_canon, sc_blob = _read_blob_at_commit(
            repo_root, commit, sc_rel, context="Bound sidecar"
        )
        sc_sha = _sha256_bytes(sc_blob)
        if check_working_tree:
            _assert_working_tree_matches_blob(
                repo_root, sc_rel, sc_sha, commit, context="Bound sidecar"
            )
        sc_hashes.append(sc_sha)
        sc_blobs.append((sc_canon, sc_blob))

        try:
            sc_data = tomllib.loads(sc_blob.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ApprovalBindingMismatchError(
                f"Failed to parse bound sidecar '{sc_canon}' at {commit}: {exc}"
            ) from exc

        script_rel = _extract_sidecar_script_path(sc_data)
        if script_rel:
            _, sp_sha = _resolve_sidecar_script_at_commit(
                script_rel,
                sc_canon,
                repo_root,
                commit,
                check_working_tree=check_working_tree,
            )
            sp_hashes.append(sp_sha)

    _verify_layout_scripts_at_commit(
        camp_data, repo_root, commit, check_working_tree=check_working_tree
    )

    tg_hashes = _resolve_and_hash_resource_list(
        camp_data.get("targets", []),
        repo_root,
        commit,
        kind="targets",
        check_working_tree=check_working_tree,
    )
    in_hashes = _resolve_and_hash_resource_list(
        camp_data.get("inputs", []),
        repo_root,
        commit,
        kind="inputs",
        check_working_tree=check_working_tree,
    )

    return {
        "campaign_sha256": camp_sha,
        "sidecars": tuple(sidecar_list),
        "sidecar_sha256": sc_hashes,
        "script_sha256": sp_hashes,
        "targets_sha256": tg_hashes,
        "inputs_sha256": in_hashes,
        "sidecar_blobs": sc_blobs,
    }


def _split_bind_hashes(raw: str | None) -> list[str]:
    if not raw or raw.strip() in ("", "none"):
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


# ---------------------------------------------------------------------------
# Commit identity & C..R diff allowlist verification
# ---------------------------------------------------------------------------


def _verify_last_commit_identity(
    repo_root: Path,
    target_commit: str,
    rel_path: str,
    owner_email: str,
    *,
    label: str,
) -> None:
    log_out = _git_checked(
        ["log", "-1", "--format=%ae%x00%ce", target_commit, "--", rel_path],
        cwd=repo_root,
        exc_cls=ApprovalOwnerMismatchError,
        context=f"{label} commit identity check",
    ).strip("\n")
    if not log_out.strip("\x00 \n"):
        raise ApprovalOwnerMismatchError(
            f"{label} '{rel_path}' is not committed at {target_commit}"
        )
    parts = log_out.split("\x00")
    if len(parts) != 2:
        raise ApprovalOwnerMismatchError(
            f"Unparseable commit identity for {label} '{rel_path}': {log_out!r}"
        )
    author_email, committer_email = (p.strip() for p in parts)
    if author_email != owner_email or committer_email != owner_email:
        raise ApprovalOwnerMismatchError(
            f"{label} '{rel_path}' last commit author/committer ({author_email!r}, "
            f"{committer_email!r}) does not match OWNER email ({owner_email!r})"
        )


def _verify_range_gates_commit_identities(
    repo_root: Path,
    c_commit: str,
    r_commit: str,
    gates_dir: str,
    owner_email: str,
) -> None:
    if c_commit == r_commit:
        return
    log_out = _git_checked(
        ["log", "--format=%H%x00%ae%x00%ce", f"{c_commit}..{r_commit}", "--", f"{gates_dir}/"],
        cwd=repo_root,
        exc_cls=ApprovalOwnerMismatchError,
        context=f"Commit identity audit for {gates_dir}/ in {c_commit}..{r_commit}",
    )
    for line in log_out.splitlines():
        if not line.strip("\x00 "):
            continue
        parts = line.split("\x00")
        if len(parts) != 3:
            raise ApprovalOwnerMismatchError(
                f"Unparseable commit identity record in {c_commit}..{r_commit}: {line!r}"
            )
        sha, ae, ce = (p.strip() for p in parts)
        if ae != owner_email or ce != owner_email:
            raise ApprovalOwnerMismatchError(
                f"Commit {sha} touching {gates_dir}/ in {c_commit}..{r_commit} has "
                f"author/committer ({ae!r}, {ce!r}) != OWNER ({owner_email!r})"
            )


def _parse_git_diff_z_name_status(raw: bytes) -> list[tuple[str, str]]:
    """Parse `git diff -z --no-renames --name-status` output."""
    if not raw:
        return []
    tokens = [tok for tok in raw.decode("utf-8", errors="surrogateescape").split("\x00") if tok != ""]
    if len(tokens) % 2 != 0:
        raise ApprovalBindingMismatchError(
            f"Malformed git diff --name-status output ({len(tokens)} tokens)"
        )
    return [(tokens[i], tokens[i + 1]) for i in range(0, len(tokens), 2)]


def _is_direct_batch_child(path: str, parent_dir: str, suffix: str) -> bool:
    prefix = f"{parent_dir}/"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return False
    stem = path[len(prefix) : -len(suffix)]
    return bool(stem) and "/" not in stem


def _verify_c_to_r_diff_allowlist(
    repo_root: Path,
    c_commit: str,
    r_commit: str,
    approvals_dir: str,
    owner_rel: str,
) -> None:
    diff_bytes = _git_bytes_checked(
        ["diff", "-z", "--no-renames", "--name-status", c_commit, r_commit],
        cwd=repo_root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"Diff allowlist {c_commit}..{r_commit}",
    )
    gates_dir = f"{approvals_dir}/gates"
    for status, changed_path in _parse_git_diff_z_name_status(diff_bytes):
        if changed_path == owner_rel:
            if status != "A":
                raise ApprovalBindingMismatchError(
                    f"Diff {c_commit}..{r_commit} mutates/deletes OWNER ({status} {changed_path}); "
                    "OWNER may only be added once (A) when absent at approved_commit"
                )
            if _git_blob_exists(repo_root, c_commit, owner_rel):
                raise ApprovalBindingMismatchError(
                    f"OWNER already existed at {c_commit} yet diff {c_commit}..{r_commit} modified it"
                )
            continue
        if _is_direct_batch_child(changed_path, approvals_dir, ".request.toml"):
            if status not in ("A", "M"):
                raise ApprovalBindingMismatchError(
                    f"Forbidden diff status '{status}' for request file '{changed_path}' in {c_commit}..{r_commit}"
                )
            continue
        if _is_direct_batch_child(changed_path, gates_dir, ".gates.toml"):
            if status not in ("A", "M"):
                raise ApprovalBindingMismatchError(
                    f"Forbidden diff status '{status}' for gate file '{changed_path}' in {c_commit}..{r_commit}"
                )
            continue
        raise ApprovalBindingMismatchError(
            f"Commit diff between approved_commit {c_commit} and {r_commit} touches forbidden path: "
            f"{status} {changed_path}"
        )


def _assert_gates_dir_clean_against_head(repo_root: Path, gates_dir: str) -> None:
    status_out = _git_checked(
        ["status", "--porcelain", "--untracked-files=all", "--", gates_dir],
        cwd=repo_root,
        exc_cls=CampaignApprovalError,
        context=f"Checking {gates_dir} cleanliness",
    )
    if status_out.strip():
        raise CampaignApprovalError(
            f"Approval gates directory '{gates_dir}' has uncommitted or untracked changes:\n"
            f"{status_out.strip()}"
        )


# ---------------------------------------------------------------------------
# Core verification API (FR-1, FR-2)
# ---------------------------------------------------------------------------


def _infer_batch_from_request_dir(
    repo_root: Path,
    approvals_dir: str,
    campaign_id: str,
) -> str | None:
    req_dir = repo_root / approvals_dir
    if not req_dir.is_dir():
        return None
    for req_file in sorted(req_dir.glob("*.request.toml")):
        try:
            req = parse_request_toml(req_file)
        except CampaignApprovalError:
            continue
        if any(c.campaign_id == campaign_id for c in req.campaigns):
            return req.batch
    return None


def verify_campaign_approval(
    campaign_id: str,
    *,
    repo_root: Path | str | None = None,
    batch: str | None = None,
    campaign_path: Path | str | None = None,
    gates_path: Path | str | None = None,
    commit_or_tag: str | None = None,
    now: datetime | None = None,
    timestamps: Sequence[datetime | str] | None = None,
    check_working_tree: bool | None = None,
    approvals_dir: str | None = None,
    campaigns_dir: str | None = None,
) -> VerifiedCampaignApproval:
    """Verify T2-32 approval, OWNER commit identity, C..R allowlist, SHA-256 bindings, and TTL."""
    _check_no_freshness_skip()
    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)
    eff_approvals_dir = (
        _normalize_repo_path(approvals_dir, root) if approvals_dir else cfg.approvals_dir
    )
    eff_campaigns_dir = (
        _normalize_repo_path(campaigns_dir, root) if campaigns_dir else cfg.campaigns_dir
    )
    if eff_approvals_dir is None or eff_campaigns_dir is None:
        raise CampaignApprovalError("Invalid approvals_dir or campaigns_dir")

    target_spec = commit_or_tag if commit_or_tag else "HEAD"
    r_commit = _git_checked(
        ["rev-parse", "--verify", f"{target_spec}^{{commit}}"],
        cwd=root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"Resolving target commit '{target_spec}'",
    ).strip()
    if not _HEX40_RE.fullmatch(r_commit):
        raise ApprovalBindingMismatchError(f"Resolved invalid target commit SHA: {r_commit!r}")

    live_checkout = (commit_or_tag is None) if check_working_tree is None else check_working_tree
    gates_dir = f"{eff_approvals_dir}/gates"
    owner_rel = f"{gates_dir}/OWNER"

    if live_checkout:
        _assert_gates_dir_clean_against_head(root, gates_dir)

    # Read and validate OWNER at R (and live checkout if checking HEAD)
    if not _git_blob_exists(root, r_commit, owner_rel):
        raise ApprovalOwnerMismatchError(f"Missing OWNER file '{owner_rel}' at commit {r_commit}")
    _, owner_blob = _read_blob_at_commit(
        root, r_commit, owner_rel, context="OWNER", exc_cls=ApprovalOwnerMismatchError
    )
    owner = _parse_owner_text(
        owner_blob.decode("utf-8", errors="replace"),
        f"{owner_rel}@{r_commit[:8]}",
    )
    if live_checkout:
        live_owner = resolve_owner_identity(root, eff_approvals_dir)
        if live_owner.raw != owner.raw:
            raise ApprovalOwnerMismatchError(
                f"Working-tree OWNER {live_owner.raw!r} differs from committed OWNER {owner.raw!r}"
            )

    _verify_last_commit_identity(root, r_commit, owner_rel, owner.email, label="OWNER")

    # Determine batch and gates_rel
    eff_batch = batch
    if gates_path is not None:
        gp_norm = _normalize_repo_path(gates_path, root)
        if gp_norm is None or not _is_direct_batch_child(gp_norm, gates_dir, ".gates.toml"):
            raise ApprovalMissingError(
                f"Gates path '{gates_path}' must lie directly under '{gates_dir}/*.gates.toml'"
            )
        gates_rel = gp_norm
        if eff_batch is None:
            eff_batch = Path(gp_norm).name.removesuffix(".gates.toml")
    else:
        if eff_batch is None:
            # Try locating campaign TOML at R to read approval_batch / batch
            with contextlib.suppress(CampaignApprovalError):
                _, r_camp_data, _ = _find_campaign_at_commit(
                    campaign_id,
                    root,
                    r_commit,
                    eff_campaigns_dir,
                    campaign_path=campaign_path,
                )
                eff_batch = str(
                    r_camp_data.get("approval_batch") or r_camp_data.get("batch") or "default"
                )
        if eff_batch is None:
            eff_batch = _infer_batch_from_request_dir(root, eff_approvals_dir, campaign_id) or "default"
        gates_rel = f"{gates_dir}/{eff_batch}.gates.toml"

    if not _git_blob_exists(root, r_commit, gates_rel):
        raise ApprovalMissingError(f"Gates file '{gates_rel}' not found at commit {r_commit}")
    _, gates_blob = _read_blob_at_commit(
        root, r_commit, gates_rel, context="Gates file", exc_cls=ApprovalMissingError
    )
    try:
        gates_data = tomllib.loads(gates_blob.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ApprovalMissingError(f"Failed to parse gates file '{gates_rel}' at {r_commit}: {exc}") from exc

    gate_entries = _parse_gates_data(gates_data, f"{gates_rel}@{r_commit[:8]}")
    matching = [g for g in gate_entries if g.id == "T2-32" and g.event_ref == campaign_id]
    if len(matching) == 0:
        raise ApprovalMissingError(
            f"No T2-32 approval found for campaign '{campaign_id}' in '{gates_rel}' at {r_commit}"
        )
    if len(matching) > 1:
        raise ApprovalDuplicateError(
            f"Found {len(matching)} T2-32 approval entries for campaign '{campaign_id}' in '{gates_rel}' (expected 1)"
        )
    entry = matching[0]

    # Verify attested_by and gates file commit %ae%x00%ce
    att_match = _OWNER_LINE_RE.fullmatch(entry.attested_by.strip())
    att_email = att_match.group(2).strip() if att_match else entry.attested_by.strip()
    if entry.attested_by.strip() != owner.raw and att_email != owner.email:
        raise ApprovalOwnerMismatchError(
            f"attested_by {entry.attested_by!r} does not match OWNER {owner.raw!r}"
        )

    _verify_last_commit_identity(root, r_commit, gates_rel, owner.email, label="Gates file")

    # Parse bind note and verify approved_commit C
    bind_fields = parse_bind_note(entry.note)
    c_commit = bind_fields.get("approved_commit", "")
    if not _HEX40_RE.fullmatch(c_commit):
        raise ApprovalBindingMismatchError(
            f"Attestation note missing valid 40-hex 'approved_commit': {entry.note!r}"
        )
    obj_type = _git_checked(
        ["cat-file", "-t", c_commit],
        cwd=root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"Validating approved_commit {c_commit}",
    ).strip()
    if obj_type != "commit":
        raise ApprovalBindingMismatchError(
            f"approved_commit {c_commit} is git object type '{obj_type}', expected 'commit'"
        )
    if not bind_fields.get("campaign_sha256"):
        raise ApprovalBindingMismatchError(
            f"Attestation note missing required 'campaign_sha256': {entry.note!r}"
        )

    _git_checked(
        ["merge-base", "--is-ancestor", c_commit, r_commit],
        cwd=root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"approved_commit {c_commit} is not an ancestor of {r_commit}",
    )

    _verify_c_to_r_diff_allowlist(root, c_commit, r_commit, eff_approvals_dir, owner_rel)
    _verify_range_gates_commit_identities(root, c_commit, r_commit, gates_dir, owner.email)

    # Locate campaign at C and verify SHA-256 bindings
    camp_rel, camp_data, camp_sha = _find_campaign_at_commit(
        campaign_id,
        root,
        c_commit,
        eff_campaigns_dir,
        campaign_path=campaign_path,
    )
    if live_checkout:
        _assert_working_tree_matches_blob(
            root, camp_rel, camp_sha, c_commit, context="Campaign TOML"
        )
    if camp_sha != bind_fields["campaign_sha256"]:
        raise ApprovalBindingMismatchError(
            f"Campaign TOML SHA256 mismatch: expected {bind_fields['campaign_sha256']}, got {camp_sha}"
        )

    digests = _compute_campaign_digests_at_commit(
        camp_data,
        camp_sha,
        root,
        c_commit,
        check_working_tree=live_checkout,
    )

    expected_sc = _split_bind_hashes(bind_fields.get("sidecar_sha256"))
    if not expected_sc or sorted(digests["sidecar_sha256"]) != sorted(expected_sc):
        raise ApprovalBindingMismatchError(
            f"Sidecar SHA256 mismatch: expected {expected_sc}, got {digests['sidecar_sha256']}"
        )

    expected_sp = _split_bind_hashes(bind_fields.get("script_sha256"))
    if sorted(digests["script_sha256"]) != sorted(expected_sp):
        raise ApprovalBindingMismatchError(
            f"Script SHA256 mismatch: expected {expected_sp}, got {digests['script_sha256']}"
        )

    expected_tg = _split_bind_hashes(bind_fields.get("targets_sha256"))
    if sorted(digests["targets_sha256"]) != sorted(expected_tg):
        raise ApprovalBindingMismatchError(
            f"Targets SHA256 mismatch: expected {expected_tg}, got {digests['targets_sha256']}"
        )

    expected_in = _split_bind_hashes(bind_fields.get("inputs_sha256"))
    if sorted(digests["inputs_sha256"]) != sorted(expected_in):
        raise ApprovalBindingMismatchError(
            f"Inputs SHA256 mismatch: expected {expected_in}, got {digests['inputs_sha256']}"
        )

    # Enforce timestamps & TTL
    att_time = _parse_iso_utc(
        entry.attested_at, f"{gates_rel} T2-32 ({campaign_id})", exc_cls=ApprovalExpiredError
    )
    ref_now = now.astimezone(UTC) if (now and now.tzinfo) else (now.replace(tzinfo=UTC) if now else datetime.now(UTC))
    if att_time > ref_now + _FUTURE_SKEW:
        raise ApprovalExpiredError(
            f"Attestation attested_at {entry.attested_at} is in the future (> {ref_now.isoformat()} + 10m)"
        )
    expires_at = att_time + timedelta(days=entry.ttl_days)

    if timestamps is not None:
        # When timestamps == [] (direct invocation with 0 runs), skip per-run timestamp TTL checks.
        for raw_ts in timestamps:
            ts_dt = (
                raw_ts.astimezone(UTC)
                if isinstance(raw_ts, datetime) and raw_ts.tzinfo is not None
                else (
                    raw_ts.replace(tzinfo=UTC)
                    if isinstance(raw_ts, datetime)
                    else _parse_iso_utc(raw_ts, "Run timestamp", exc_cls=ApprovalExpiredError)
                )
            )
            if ts_dt < att_time or ts_dt > expires_at:
                raise ApprovalExpiredError(
                    f"Run timestamp {ts_dt.isoformat()} falls outside approval TTL window "
                    f"[{att_time.isoformat()}, {expires_at.isoformat()}]"
                )
    elif ref_now > expires_at:
        raise ApprovalExpiredError(
            f"Approval expired at {expires_at.isoformat()} (attested_at={att_time.isoformat()}, "
            f"ttl_days={entry.ttl_days}, now={ref_now.isoformat()})"
        )

    return VerifiedCampaignApproval(
        campaign_id=campaign_id,
        batch=eff_batch,
        approved_commit=c_commit,
        target_commit=r_commit,
        owner=owner,
        gate_entry=entry,
        bind_fields=bind_fields,
        campaign_path=camp_rel,
        sidecars=digests["sidecars"],
        attested_at=att_time,
        expires_at=expires_at,
    )


def verify_batch_approval(
    repo_root: Path | str,
    batch: str,
    *,
    commit_or_tag: str | None = None,
    now: datetime | None = None,
    check_working_tree: bool | None = None,
) -> list[VerifiedCampaignApproval]:
    """Verify every `[[campaign]]` entry in `<approvals_dir>/<batch>.request.toml`."""
    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)
    req_path = root / cfg.approvals_dir / f"{batch}.request.toml"
    req = parse_request_toml(req_path)
    if req.batch != batch:
        raise CampaignApprovalError(
            f"Request file '{req_path}' declares batch={req.batch!r}, expected {batch!r}"
        )
    results: list[VerifiedCampaignApproval] = []
    for entry in req.campaigns:
        verified = verify_campaign_approval(
            entry.campaign_id,
            repo_root=root,
            batch=batch,
            commit_or_tag=commit_or_tag,
            now=now,
            check_working_tree=check_working_tree,
        )
        if verified.approved_commit != entry.commit:
            raise ApprovalBindingMismatchError(
                f"Gate approved_commit {verified.approved_commit} does not match request commit {entry.commit}"
            )
        results.append(verified)
    return results


# ---------------------------------------------------------------------------
# Request builder (FR-2)
# ---------------------------------------------------------------------------


def _build_campaign_request_lines(
    camp_file: Path,
    root: Path,
    c_commit: str,
) -> tuple[str, list[str]]:
    camp_rel = _normalize_repo_path(camp_file, root)
    if camp_rel is None:
        raise CampaignApprovalError(f"Campaign path '{camp_file}' is outside repository")
    canon_camp, camp_blob = _read_blob_at_commit(
        root, c_commit, camp_rel, context="Campaign TOML", exc_cls=CampaignApprovalError
    )
    camp_sha = _sha256_bytes(camp_blob)
    _assert_working_tree_matches_blob(
        root, camp_rel, camp_sha, c_commit, context="Campaign TOML"
    )

    try:
        camp_data = tomllib.loads(camp_blob.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CampaignApprovalError(f"Cannot parse campaign TOML '{canon_camp}': {exc}") from exc

    campaign_id = camp_data.get("campaign_id")
    if not isinstance(campaign_id, str) or not campaign_id.strip():
        raise CampaignApprovalError(f"Campaign '{canon_camp}' has no campaign_id")
    batch = str(camp_data.get("approval_batch") or camp_data.get("batch") or "default")
    design = camp_data.get("design")

    sidecar_list = _extract_campaign_sidecars(camp_data)
    if not sidecar_list:
        raise CampaignApprovalError(f"Campaign '{campaign_id}' declares no sidecar paths")

    sidecar_hashes: list[str] = []
    script_hashes: list[str] = []
    held_outcomes: dict[str, Any] = {}

    for sc_rel in sidecar_list:
        sc_canon, sc_blob = _read_blob_at_commit(
            root, c_commit, sc_rel, context="Sidecar", exc_cls=CampaignApprovalError
        )
        sc_sha = _sha256_bytes(sc_blob)
        _assert_working_tree_matches_blob(
            root, sc_rel, sc_sha, c_commit, context="Sidecar"
        )
        sidecar_hashes.append(sc_sha)

        sc_data = tomllib.loads(sc_blob.decode("utf-8"))
        if "outcomes" in sc_data:
            held_outcomes[sc_rel] = sc_data["outcomes"]
        elif "outcome" in sc_data:
            held_outcomes[sc_rel] = sc_data["outcome"]

        script_rel = _extract_sidecar_script_path(sc_data)
        if script_rel:
            _, sp_sha = _resolve_sidecar_script_at_commit(
                script_rel,
                sc_canon,
                root,
                c_commit,
                check_working_tree=True,
                exc_cls=CampaignApprovalError,
            )
            script_hashes.append(sp_sha)

    _verify_layout_scripts_at_commit(camp_data, root, c_commit, check_working_tree=True)

    raw_targets = camp_data.get("targets", [])
    tg_list = raw_targets if isinstance(raw_targets, list) else [raw_targets]
    if design == "paired_deterministic" and len(tg_list) == 0:
        targets_hashes_val = "none"
    else:
        tg_hashes = _resolve_and_hash_resource_list(
            tg_list,
            root,
            c_commit,
            kind="targets",
            check_working_tree=True,
            exc_cls=CampaignApprovalError,
        )
        targets_hashes_val = ",".join(tg_hashes) or "none"

    in_hashes = _resolve_and_hash_resource_list(
        camp_data.get("inputs", []),
        root,
        c_commit,
        kind="inputs",
        check_working_tree=True,
        exc_cls=CampaignApprovalError,
    )
    inputs_hashes_val = ",".join(in_hashes) or "none"

    note = format_bind_note(
        campaign_sha256=camp_sha,
        sidecar_sha256=sidecar_hashes,
        script_sha256=script_hashes,
        targets_sha256=targets_hashes_val,
        inputs_sha256=inputs_hashes_val,
        approved_commit=c_commit,
    )

    lines = [
        "[[campaign]]",
        f"campaign_id = {json.dumps(str(campaign_id))}",
        f"commit = {json.dumps(c_commit)}",
        f"campaign_sha256 = {json.dumps(camp_sha)}",
        f"sidecars = {_format_toml_scalar(sidecar_list)}",
        f"sidecar_sha256 = {_format_toml_scalar(sidecar_hashes)}",
        f"script_sha256 = {_format_toml_scalar(script_hashes)}",
        f"targets_sha256 = {json.dumps(targets_hashes_val)}",
        f"inputs_sha256 = {json.dumps(inputs_hashes_val)}",
        f"proposed_note = {json.dumps(note)}",
        "",
        "[campaign.budget]",
        f"n_members = {camp_data.get('n_members', 0)}",
        f"node_profile = {json.dumps(str(camp_data.get('node_profile', 'titanix')))}",
        f"expected_wall_time = {json.dumps(str(camp_data.get('expected_wall_time', '01:00:00')))}",
    ]
    if held_outcomes:
        lines.append("")
        for sc_k, oc_v in held_outcomes.items():
            if isinstance(oc_v, dict):
                _append_toml_table(lines, ("campaign", "outcomes", str(sc_k)), oc_v)
            else:
                lines.append("[campaign.outcomes]")
                lines.append(f"{_format_toml_key(str(sc_k))} = {_format_toml_scalar(oc_v)}")
    else:
        lines.extend(["", "[campaign.outcomes]"])

    return batch, lines


def build_approval_request(
    campaign_paths: Sequence[Path | str] | Path | str,
    *,
    batch: str | None = None,
    output_path: Path | None = None,
    ttl_days: float | None = None,
    repo_root: Path | None = None,
) -> Path:
    """Build `<approvals_dir>/<batch>.request.toml` without touching `gates/` or `OWNER`."""
    paths_seq = (
        [campaign_paths]
        if isinstance(campaign_paths, (str, Path))
        else list(campaign_paths)
    )
    if not paths_seq:
        raise CampaignApprovalError("No campaign paths supplied for approval request")

    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)
    eff_ttl = _validate_ttl_days(
        cfg.default_ttl_days if ttl_days is None else ttl_days,
        "build_approval_request",
    )
    c_commit = _git_checked(
        ["rev-parse", "--verify", "HEAD^{commit}"],
        cwd=root,
        context="Resolving HEAD commit",
    ).strip()

    inferred_batches: list[str] = []
    campaign_blocks: list[list[str]] = []
    for raw_cp in paths_seq:
        cp = Path(raw_cp)
        cp = (root / cp).resolve() if not cp.is_absolute() else cp.resolve()
        camp_batch, block_lines = _build_campaign_request_lines(cp, root, c_commit)
        inferred_batches.append(camp_batch)
        campaign_blocks.append(block_lines)

    batch_name = batch or inferred_batches[0]
    if any(b != batch_name for b in inferred_batches):
        raise CampaignApprovalError(
            f"Mixed approval_batch values {inferred_batches} cannot share request batch '{batch_name}'"
        )

    out_file = (
        Path(output_path)
        if output_path is not None
        else (root / cfg.approvals_dir / f"{batch_name}.request.toml")
    )
    lines = [
        f"# Approval request for batch '{batch_name}'",
        f"batch = {json.dumps(batch_name)}",
        f"requested_at = {json.dumps(datetime.now(UTC).isoformat())}",
        f"ttl_days = {eff_ttl}",
    ]
    for block in campaign_blocks:
        lines.append("")
        lines.extend(block)

    _atomic_write_text(out_file, "\n".join(lines) + "\n")
    return out_file


# ---------------------------------------------------------------------------
# Sidecar [premises] inspection for signer & status summary (Track B seam)
# ---------------------------------------------------------------------------


def _extract_premises_from_blob(
    sc_blob: bytes,
    sc_rel: str,
    *,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Parse Sidecar.premises (via `parse_sidecar` when available) + raw TOML `[premises]`."""
    entries: list[dict[str, Any]] = []
    raw_text = sc_blob.decode("utf-8", errors="replace")
    try:
        sc_data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError:
        return entries

    # Parse via bathos.sidecar.parse_sidecar so Track B Sidecar.premises is honored when present.
    sidecar_obj = None
    with tempfile.NamedTemporaryFile(
        mode="wb", suffix=".bth.toml", delete=True, dir=str(repo_root) if repo_root else None
    ) as tmp:
        tmp.write(sc_blob)
        tmp.flush()
        with contextlib.suppress(Exception):
            sidecar_obj = parse_sidecar(Path(tmp.name))

    raw_premises = getattr(sidecar_obj, "premises", ()) if sidecar_obj is not None else ()
    if raw_premises:
        for p in raw_premises:
            decided_by = str(getattr(p, "decided_by", "unverified"))
            assumes = tuple(getattr(p, "assumes_premises", ()) or ())
            sens = getattr(p, "sensitivity_check", None)
            entries.append(
                {
                    "id": str(getattr(p, "id", "")),
                    "sidecar": sc_rel,
                    "decided_by": decided_by,
                    "exclusion": str(getattr(p, "exclusion", "") or ""),
                    "scope_restriction": str(getattr(p, "scope_restriction", "") or ""),
                    "reason": str(getattr(p, "reason", "") or ""),
                    "consequence": str(getattr(p, "consequence", "") or ""),
                    "assumes_premises": list(assumes),
                    "sensitivity_check": sens,
                    "source": str(getattr(p, "source", "") or ""),
                    "effective_status": str(getattr(p, "effective_status", "") or decided_by),
                }
            )
    else:
        raw_tbl = sc_data.get("premises")
        parsed_items: list[dict[str, Any]] = []
        if isinstance(raw_tbl, list):
            parsed_items = [dict(item) for item in raw_tbl if isinstance(item, dict)]
        elif isinstance(raw_tbl, dict):
            for key, val in raw_tbl.items():
                if isinstance(val, dict):
                    merged = dict(val)
                    merged.setdefault("id", str(key))
                    parsed_items.append(merged)
        for item in parsed_items:
            decided_by = str(item.get("decided_by", "unverified"))
            assumes = item.get("assumes_premises") or []
            if not isinstance(assumes, list):
                assumes = []
            entries.append(
                {
                    "id": str(item.get("id", "")),
                    "sidecar": sc_rel,
                    "decided_by": decided_by,
                    "exclusion": str(item.get("exclusion", "") or ""),
                    "scope_restriction": str(item.get("scope_restriction", "") or ""),
                    "reason": str(item.get("reason", "") or ""),
                    "consequence": str(item.get("consequence", "") or ""),
                    "assumes_premises": [str(a) for a in assumes],
                    "sensitivity_check": item.get("sensitivity_check"),
                    "source": str(item.get("source", "") or ""),
                    "effective_status": decided_by,
                }
            )

    # Resolve conditional_owner_ruling across local assumes_premises dependencies.
    by_id = {e["id"]: e for e in entries if e["id"]}
    for e in entries:
        if (
            e["decided_by"] == "owner_ruling"
            and e["assumes_premises"]
            and any(
                by_id.get(dep, {}).get("decided_by", "unverified") != "owner_ruling"
                for dep in e["assumes_premises"]
            )
        ):
            e["effective_status"] = "conditional_owner_ruling"
        e["warning"] = _premise_warning_flags(e)
    return entries


def _premise_warning_flags(entry: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    eff = entry.get("effective_status") or entry.get("decided_by")
    decided = entry.get("decided_by")
    sens = entry.get("sensitivity_check")
    if decided == "inherited":
        flags.append("inherited")
    if eff == "conditional_owner_ruling":
        flags.append("conditional_owner_ruling")
    elif decided != "owner_ruling":
        flags.append(f"non_owner:{decided}")
    if sens == "not run" or (sens is None and eff != "owner_ruling"):
        flags.append("sensitivity_unrun")
    return flags


def _collect_effective_premises_for_campaign(
    campaign_id: str,
    *,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Optionally enrich with `bathos.premises.effective_premises` when Track B & catalog exist."""
    try:
        premises_mod = importlib.import_module("bathos.premises")
        effective_premises = getattr(premises_mod, "effective_premises")
    except (ImportError, AttributeError):
        return []
    try:
        from bathos.query import list_runs
    except ImportError:
        return []

    eff_cat = catalog_dir
    if eff_cat is None:
        env_cat = os.environ.get("BTH_CATALOG_DIR")
        if env_cat:
            eff_cat = Path(env_cat)
    if eff_cat is None or not eff_cat.exists():
        return []

    out: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        members = list_runs(eff_cat, limit=100_000)  # filtered below, so take them all
        runs = [r for r in members if r.campaign_id == campaign_id]
        seen: set[tuple[str, str]] = set()
        for r in runs:
            for ep in effective_premises(r.id, catalog_dir=eff_cat, workspace_root=workspace_root):
                d = ep.to_dict() if hasattr(ep, "to_dict") else dict(ep)
                key = (str(d.get("id", "")), str(d.get("origin_run_id", r.id)))
                if key not in seen:
                    seen.add(key)
                    d["warning"] = _premise_warning_flags(d)
                    out.append(d)
    return out


# ---------------------------------------------------------------------------
# Human-only OWNER bootstrap & interactive approval CLI engine (FR-3)
# ---------------------------------------------------------------------------


def _read_git_user_identity(repo_root: Path) -> OwnerIdentity:
    name = _git_checked(
        ["config", "--get", "user.name"],
        cwd=repo_root,
        exc_cls=ApprovalOwnerMismatchError,
        context="Reading git config user.name",
    ).strip()
    email = _git_checked(
        ["config", "--get", "user.email"],
        cwd=repo_root,
        exc_cls=ApprovalOwnerMismatchError,
        context="Reading git config user.email",
    ).strip()
    if not name or not email:
        raise ApprovalOwnerMismatchError(
            "git config user.name and user.email must both be set to bootstrap/sign OWNER"
        )
    return _parse_owner_text(f"{name} <{email}>", "git config", source="git_config")


def bootstrap_owner(
    repo_root: Path | str,
    approvals_dir: str | Path | None = None,
    *,
    name: str | None = None,
    email: str | None = None,
    commit: bool = False,
    interactive_tty: bool | None = None,
) -> OwnerIdentity:
    """Create `<approvals_dir>/gates/OWNER` (human-only) from git config or explicit name/email."""
    require_human_approval_environment(interactive_tty=interactive_tty)
    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)
    eff_approvals = (
        _normalize_repo_path(approvals_dir, root) if approvals_dir else cfg.approvals_dir
    )
    if eff_approvals is None:
        raise CampaignApprovalError(f"Invalid approvals_dir: {approvals_dir!r}")

    owner_rel = f"{eff_approvals}/gates/OWNER"
    owner_path = root / owner_rel
    if owner_path.exists():
        raise ApprovalOwnerMismatchError(f"OWNER already exists at {owner_path}")

    if name is not None or email is not None:
        if not name or not email:
            raise ApprovalOwnerMismatchError("Both name and email are required to bootstrap OWNER")
        owner = _parse_owner_text(f"{name} <{email}>", "bootstrap_owner")
    else:
        owner = _read_git_user_identity(root)

    _atomic_write_text(owner_path, f"{owner.raw}\n")
    _emit_telemetry("approval.owner_bootstrapped", owner=owner.raw, path=owner_rel, committed=commit)

    if commit:
        env = {
            "GIT_AUTHOR_NAME": owner.name,
            "GIT_AUTHOR_EMAIL": owner.email,
            "GIT_COMMITTER_NAME": owner.name,
            "GIT_COMMITTER_EMAIL": owner.email,
        }
        _git_checked(["add", "--", owner_rel], cwd=root, exc_cls=ApprovalOwnerMismatchError)
        _git_checked(
            ["commit", "--only", "-m", "chore(gates): bootstrap campaign approval OWNER", "--", owner_rel],
            cwd=root,
            exc_cls=ApprovalOwnerMismatchError,
            env=env,
        )
    return owner


def resolve_request_target(
    target: str | Path,
    repo_root: Path,
    approvals_dir: str | None = None,
) -> Path:
    """Resolve `<target>` as either a `.request.toml` path or a bare batch name."""
    cfg = load_campaign_approval_config(repo_root)
    eff_approvals = approvals_dir or cfg.approvals_dir
    target_str = str(target).strip()
    if not target_str:
        raise CampaignApprovalError("Approval target batch or .request.toml path is required")

    cand = Path(target_str)
    if cand.is_absolute():
        if not cand.is_file():
            raise CampaignApprovalError(f"Approval request file not found: {cand}")
        return cand.resolve()

    if "/" in target_str or target_str.endswith(".toml"):
        direct = (repo_root / cand).resolve()
        if direct.is_file():
            return direct
        cwd_direct = cand.resolve()
        if cwd_direct.is_file():
            return cwd_direct
        raise CampaignApprovalError(f"Approval request file not found: {direct}")

    by_batch = (repo_root / eff_approvals / f"{target_str}.request.toml").resolve()
    if not by_batch.is_file():
        raise CampaignApprovalError(
            f"Approval request for batch '{target_str}' not found at {by_batch}"
        )
    return by_batch


def _parse_porcelain_paths(porcelain_z: bytes) -> list[str]:
    """Parse `git status --porcelain=v1 -z` into affected repo-relative paths."""
    if not porcelain_z:
        return []
    parts = porcelain_z.decode("utf-8", errors="surrogateescape").split("\x00")
    paths: list[str] = []
    idx = 0
    while idx < len(parts):
        entry = parts[idx]
        if not entry:
            idx += 1
            continue
        status = entry[:2]
        path = entry[3:]
        paths.append(path)
        if "R" in status or "C" in status:
            idx += 2
        else:
            idx += 1
    return paths


def _assert_clean_worktree_for_approval(
    repo_root: Path,
    approvals_dir: str,
    batch: str,
) -> bool:
    """Refuse staged changes, dirty `gates/`, or dirty/untracked files outside `<batch>.request.toml`.

    Returns True iff `<approvals_dir>/<batch>.request.toml` itself has uncommitted/untracked changes.
    """
    staged = _git_checked(
        ["diff", "--cached", "--name-only"],
        cwd=repo_root,
        context="Checking git index for staged changes",
    ).strip()
    if staged:
        raise CampaignApprovalError(
            f"Git index has staged changes; commit or unstage before approving:\n{staged}"
        )

    gates_dir = f"{approvals_dir}/gates"
    _assert_gates_dir_clean_against_head(repo_root, gates_dir)

    allowed_req_rel = f"{approvals_dir}/{batch}.request.toml"
    status_bytes = _git_bytes_checked(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo_root,
        context="Checking working tree cleanliness",
    )
    dirty_paths = _parse_porcelain_paths(status_bytes)
    req_dirty = False
    disallowed: list[str] = []
    for p in dirty_paths:
        if p == allowed_req_rel:
            req_dirty = True
        else:
            disallowed.append(p)
    if disallowed:
        raise CampaignApprovalError(
            "Working tree has dirty/untracked files outside "
            f"'{allowed_req_rel}': {', '.join(disallowed)}"
        )
    return req_dirty


def _next_renewal_tag(repo_root: Path, base_tag: str) -> str:
    rev = 2
    while True:
        cand = f"{base_tag}-r{rev}"
        res = _git_run(["rev-parse", "--verify", f"refs/tags/{cand}"], cwd=repo_root)
        if res.returncode != 0:
            return cand
        rev += 1


def _format_approval_summary(
    req: ApprovalRequest,
    owner: OwnerIdentity,
    head_commit: str,
    eff_ttl: float,
    expires_at: datetime,
    campaign_summaries: list[dict[str, Any]],
    *,
    bootstrapped_owner: bool,
    renew: bool,
    dry_run: bool,
) -> str:
    lines: list[str] = [
        "=" * 72,
        f"Campaign Approval Summary (batch: {req.batch})",
        "=" * 72,
        f"OWNER:           {owner.raw}" + (" [BOOTSTRAP]" if bootstrapped_owner else ""),
        f"HEAD commit:     {head_commit}",
        f"TTL (days):      {eff_ttl}",
        f"Expires (UTC):   {expires_at.isoformat()}",
        f"Mode:            {'DRY-RUN' if dry_run else ('RENEW' if renew else 'NEW APPROVAL')}",
    ]
    for item in campaign_summaries:
        lines.extend(
            [
                "-" * 72,
                f"Campaign ID:     {item['campaign_id']}",
                f"Approved Commit: {item['approved_commit']}",
                f"Campaign File:   {item['campaign_path']} (sha256={item['campaign_sha256'][:16]}...)",
            ]
        )
        budget = item.get("budget", {})
        lines.append(
            "Budget:          "
            f"n_members={budget.get('n_members', '?')}, "
            f"node_profile={budget.get('node_profile', '?')}, "
            f"expected_wall_time={budget.get('expected_wall_time', '?')}"
        )
        lines.append("Digests:")
        lines.append(f"  campaign_sha256: {item['campaign_sha256']}")
        lines.append(f"  sidecar_sha256:  {','.join(item['sidecar_sha256'])}")
        lines.append(
            f"  script_sha256:   {','.join(item['script_sha256']) if item['script_sha256'] else 'none'}"
        )
        lines.append(f"  targets_sha256:  {item['targets_sha256']}")
        lines.append(f"  inputs_sha256:   {item['inputs_sha256']}")

        outcomes = item.get("outcomes", {})
        if outcomes:
            lines.append("Held Outcomes:")
            for sc_rel, sc_outcomes in outcomes.items():
                if isinstance(sc_outcomes, dict):
                    for oc_name, oc_body in sc_outcomes.items():
                        if isinstance(oc_body, dict):
                            cond = oc_body.get("condition", "")
                            dec = oc_body.get("decision", "")
                            is_res = oc_body.get("is_residual", False)
                            lines.append(
                                f"  [{sc_rel} :: {oc_name}] condition={cond!r} "
                                f"decision={dec!r} is_residual={is_res}"
                            )
                        else:
                            lines.append(f"  [{sc_rel} :: {oc_name}] {oc_body!r}")
                else:
                    lines.append(f"  [{sc_rel}] {sc_outcomes!r}")

        premises = item.get("premises", [])
        if premises:
            lines.append("Scope Premises & Warnings:")
            for pr in premises:
                flags = pr.get("warning", [])
                warn_tag = f" [WARNING: {', '.join(flags)}]" if flags else ""
                scope_txt = pr.get("exclusion") or pr.get("scope_restriction") or ""
                lines.append(
                    f"  - {pr.get('id', '?')} ({pr.get('effective_status', pr.get('decided_by', '?'))})"
                    f"{warn_tag}: {scope_txt} | sensitivity_check={pr.get('sensitivity_check')!r}"
                )
        else:
            lines.append("Scope Premises:  (none declared)")

    lines.append("=" * 72)
    return "\n".join(lines)


def approve_batch_request(
    target: str | Path,
    *,
    repo_root: Path | None = None,
    ttl_days: float | None = None,
    renew: bool = False,
    bootstrap_owner: bool = False,
    tag_prefix: str | None = None,
    force_tag: bool = False,
    dry_run: bool = False,
    push: bool = False,
    remote: str = "origin",
    interactive_tty: bool | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    catalog_dir: Path | None = None,
) -> ApprovalResult:
    """Human-only interactive batch approval: verify bindings, prompt confirmation, commit & tag as OWNER."""
    require_human_approval_environment(interactive_tty=interactive_tty)
    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)

    req_path = resolve_request_target(target, root, approvals_dir=cfg.approvals_dir)
    req_rel = _normalize_repo_path(req_path, root)
    expected_req_rel = f"{cfg.approvals_dir}/{req_path.name}"
    if req_rel != expected_req_rel or not req_path.name.endswith(".request.toml"):
        raise CampaignApprovalError(
            f"Approval request '{req_path}' must reside at '{cfg.approvals_dir}/<batch>.request.toml'"
        )
    req = parse_request_toml(req_path)
    expected_batch_from_filename = req_path.name.removesuffix(".request.toml")
    if req.batch != expected_batch_from_filename:
        raise CampaignApprovalError(
            f"Request file '{req_rel}' declares batch={req.batch!r}, expected {expected_batch_from_filename!r}"
        )

    eff_ttl = _validate_ttl_days(req.ttl_days if ttl_days is None else ttl_days, "approve")
    eff_tag_prefix = tag_prefix.strip() if (tag_prefix and tag_prefix.strip()) else cfg.tag_prefix

    req_dirty = _assert_clean_worktree_for_approval(root, cfg.approvals_dir, req.batch)

    head_commit = _git_checked(
        ["rev-parse", "--verify", "HEAD^{commit}"],
        cwd=root,
        context="Resolving HEAD commit",
    ).strip()

    # Check or bootstrap OWNER
    owner_rel = cfg.owner_rel
    owner_path = root / owner_rel
    git_identity = _read_git_user_identity(root)
    bootstrapped = False
    if owner_path.is_file():
        owner = resolve_owner_identity(root, cfg.approvals_dir)
        _verify_last_commit_identity(root, head_commit, owner_rel, owner.email, label="OWNER")
        if git_identity.email != owner.email:
            raise ApprovalOwnerMismatchError(
                f"git config user.email ({git_identity.email!r}) does not match OWNER email ({owner.email!r})"
            )
    else:
        if not bootstrap_owner:
            raise ApprovalOwnerMismatchError(
                f"Missing OWNER file at '{owner_rel}'; pass --bootstrap-owner to initialize "
                f"OWNER from git config ({git_identity.raw})"
            )
        owner = git_identity
        bootstrapped = True

    # Load existing gates ledger if present
    gates_rel = f"{cfg.approvals_dir}/gates/{req.batch}.gates.toml"
    gates_path = root / gates_rel
    existing_gate_dicts: list[dict[str, Any]] = []
    if gates_path.is_file():
        try:
            raw_gates_data = tomllib.loads(gates_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise CampaignApprovalError(f"Failed to parse existing gates file {gates_path}: {exc}") from exc
        raw_list = raw_gates_data.get("gates", [])
        if not isinstance(raw_list, list):
            raise CampaignApprovalError(f"Existing gates file {gates_path} 'gates' is not a list")
        existing_gate_dicts = [dict(g) for g in raw_list if isinstance(g, dict)]
        # Parse through strict validator too
        _parse_gates_data(raw_gates_data, str(gates_path))

    # Verify every [[campaign]] block before prompting
    campaign_summaries: list[dict[str, Any]] = []
    replace_indices: dict[str, int | None] = {}

    for entry in req.campaigns:
        c_commit = entry.commit
        obj_type = _git_checked(
            ["cat-file", "-t", c_commit],
            cwd=root,
            exc_cls=ApprovalBindingMismatchError,
            context=f"Validating approved_commit {c_commit}",
        ).strip()
        if obj_type != "commit":
            raise ApprovalBindingMismatchError(
                f"approved_commit {c_commit} is '{obj_type}', expected 'commit'"
            )
        _git_checked(
            ["merge-base", "--is-ancestor", c_commit, head_commit],
            cwd=root,
            exc_cls=ApprovalBindingMismatchError,
            context=f"approved_commit {c_commit} is not an ancestor of HEAD ({head_commit})",
        )
        _verify_c_to_r_diff_allowlist(root, c_commit, head_commit, cfg.approvals_dir, owner_rel)
        _verify_range_gates_commit_identities(
            root, c_commit, head_commit, cfg.gates_dir, owner.email
        )

        camp_rel, camp_data, camp_sha = _find_campaign_at_commit(
            entry.campaign_id, root, c_commit, cfg.campaigns_dir
        )
        _assert_working_tree_matches_blob(
            root, camp_rel, camp_sha, c_commit, context="Campaign TOML"
        )
        if camp_sha != entry.campaign_sha256:
            raise ApprovalBindingMismatchError(
                f"Campaign '{entry.campaign_id}' SHA256 mismatch: request={entry.campaign_sha256}, "
                f"committed={camp_sha}"
            )

        digests = _compute_campaign_digests_at_commit(
            camp_data, camp_sha, root, c_commit, check_working_tree=True
        )
        if tuple(digests["sidecars"]) != entry.sidecars:
            raise ApprovalBindingMismatchError(
                f"Sidecar list mismatch for '{entry.campaign_id}': request={entry.sidecars}, "
                f"campaign={digests['sidecars']}"
            )
        if sorted(digests["sidecar_sha256"]) != sorted(entry.sidecar_sha256):
            raise ApprovalBindingMismatchError(
                f"Sidecar SHA256 mismatch for '{entry.campaign_id}': request={entry.sidecar_sha256}, "
                f"committed={digests['sidecar_sha256']}"
            )
        if sorted(digests["script_sha256"]) != sorted(entry.script_sha256):
            raise ApprovalBindingMismatchError(
                f"Script SHA256 mismatch for '{entry.campaign_id}': request={entry.script_sha256}, "
                f"committed={digests['script_sha256']}"
            )

        expected_tg = _split_bind_hashes(entry.targets_sha256)
        if sorted(digests["targets_sha256"]) != sorted(expected_tg):
            raise ApprovalBindingMismatchError(
                f"Targets SHA256 mismatch for '{entry.campaign_id}': request={expected_tg}, "
                f"computed={digests['targets_sha256']}"
            )
        expected_in = _split_bind_hashes(entry.inputs_sha256)
        if sorted(digests["inputs_sha256"]) != sorted(expected_in):
            raise ApprovalBindingMismatchError(
                f"Inputs SHA256 mismatch for '{entry.campaign_id}': request={expected_in}, "
                f"computed={digests['inputs_sha256']}"
            )

        expected_note = format_bind_note(
            campaign_sha256=camp_sha,
            sidecar_sha256=digests["sidecar_sha256"],
            script_sha256=digests["script_sha256"],
            targets_sha256=",".join(digests["targets_sha256"]) or "none",
            inputs_sha256=",".join(digests["inputs_sha256"]) or "none",
            approved_commit=c_commit,
        )
        if entry.proposed_note.strip() != expected_note:
            raise ApprovalBindingMismatchError(
                f"proposed_note mismatch for '{entry.campaign_id}': "
                f"request={entry.proposed_note!r}, expected={expected_note!r}"
            )

        matching_idx = [
            idx
            for idx, g in enumerate(existing_gate_dicts)
            if g.get("id") == "T2-32" and g.get("event_ref") == entry.campaign_id
        ]
        if len(matching_idx) > 1:
            raise ApprovalDuplicateError(
                f"Found {len(matching_idx)} existing T2-32 entries for '{entry.campaign_id}' in {gates_rel}"
            )
        if len(matching_idx) == 1 and not renew:
            raise ApprovalDuplicateError(
                f"T2-32 approval already exists for '{entry.campaign_id}' in {gates_rel}; "
                "pass --renew to replace it in-place"
            )
        replace_indices[entry.campaign_id] = matching_idx[0] if matching_idx else None

        premises: list[dict[str, Any]] = []
        for sc_canon, sc_blob in digests["sidecar_blobs"]:
            premises.extend(_extract_premises_from_blob(sc_blob, sc_canon, repo_root=root))
        eff_ep = _collect_effective_premises_for_campaign(
            entry.campaign_id, catalog_dir=catalog_dir, workspace_root=root
        )
        if eff_ep:
            # Append any inherited/effective premises not already listed identically
            seen_p = {(p.get("id"), p.get("effective_status")) for p in premises}
            for ep in eff_ep:
                if (ep.get("id"), ep.get("effective_status")) not in seen_p:
                    premises.append(ep)

        campaign_summaries.append(
            {
                "campaign_id": entry.campaign_id,
                "approved_commit": c_commit,
                "campaign_path": camp_rel,
                "campaign_sha256": camp_sha,
                "sidecar_sha256": digests["sidecar_sha256"],
                "script_sha256": digests["script_sha256"],
                "targets_sha256": entry.targets_sha256,
                "inputs_sha256": entry.inputs_sha256,
                "budget": entry.budget,
                "outcomes": entry.outcomes,
                "premises": premises,
                "proposed_note": expected_note,
            }
        )

    attested_at = datetime.now(UTC)
    expires_at = attested_at + timedelta(days=eff_ttl)
    summary_text = _format_approval_summary(
        req,
        owner,
        head_commit,
        eff_ttl,
        expires_at,
        campaign_summaries,
        bootstrapped_owner=bootstrapped,
        renew=renew,
        dry_run=dry_run,
    )

    emit = output_fn or print
    emit(summary_text)

    ask = prompt_fn or input
    prompt_label = f"Type 'approve {req.batch}' (or '{req.batch}') to confirm approval: "
    try:
        typed = ask(prompt_label)
    except (EOFError, KeyboardInterrupt):
        _emit_telemetry("approval.refused", reason="confirmation_aborted", batch=req.batch)
        raise CampaignApprovalError("Approval aborted by user/EOF before confirmation") from None

    if typed.strip() not in (f"approve {req.batch}", req.batch):
        _emit_telemetry("approval.refused", reason="confirmation_mismatch", batch=req.batch)
        raise CampaignApprovalError(
            f"Confirmation mismatch (got {typed.strip()!r}); aborted without modifying files or git"
        )

    if dry_run:
        return ApprovalResult(
            ok=True,
            batch=req.batch,
            campaign_ids=tuple(e.campaign_id for e in req.campaigns),
            approved_commit=req.campaigns[0].commit,
            head_commit=head_commit,
            tag_name=None,
            owner=owner,
            gates_path=gates_path,
            dry_run=True,
            bootstrapped_owner=bootstrapped,
            renewed=renew,
            pushed=False,
            expires_at=expires_at.isoformat(),
        )

    # Write OWNER (if bootstrapped) and gates TOML atomically
    if bootstrapped:
        _atomic_write_text(owner_path, f"{owner.raw}\n")
        _emit_telemetry("approval.owner_bootstrapped", owner=owner.raw, path=owner_rel)

    attested_iso = attested_at.isoformat()
    updated_gates = list(existing_gate_dicts)
    for item in campaign_summaries:
        cid = item["campaign_id"]
        new_gate = {
            "id": "T2-32",
            "event_ref": cid,
            "attested_at": attested_iso,
            "ttl_days": eff_ttl,
            "attested_by": owner.raw,
            "note": item["proposed_note"],
        }
        rep_idx = replace_indices[cid]
        if rep_idx is not None:
            updated_gates[rep_idx] = new_gate
        else:
            updated_gates.append(new_gate)

    _atomic_write_text(gates_path, _render_gates_toml(updated_gates))

    # Stage only target files and commit as OWNER
    files_to_commit = [gates_rel]
    if req_dirty:
        files_to_commit.append(req_rel)
    if bootstrapped:
        files_to_commit.append(owner_rel)

    owner_env = {
        "GIT_AUTHOR_NAME": owner.name,
        "GIT_AUTHOR_EMAIL": owner.email,
        "GIT_COMMITTER_NAME": owner.name,
        "GIT_COMMITTER_EMAIL": owner.email,
    }
    _git_checked(["add", "--", *files_to_commit], cwd=root)
    verb = "renew" if renew else "approve"
    _git_checked(
        [
            "commit",
            "--only",
            "-m",
            f"chore(gates): {verb} campaign batch '{req.batch}' (T2-32)",
            "--",
            *files_to_commit,
        ],
        cwd=root,
        env=owner_env,
    )
    new_head = _git_checked(["rev-parse", "--verify", "HEAD^{commit}"], cwd=root).strip()

    # Create annotated tag as OWNER
    base_tag = f"{eff_tag_prefix}/{req.batch}"
    tag_exists = _git_run(["rev-parse", "--verify", f"refs/tags/{base_tag}"], cwd=root).returncode == 0
    tag_args = ["tag", "-a"]
    if tag_exists:
        if force_tag:
            tag_name = base_tag
            tag_args.append("-f")
        elif renew:
            tag_name = _next_renewal_tag(root, base_tag)
        else:
            raise CampaignApprovalError(
                f"Approval tag '{base_tag}' already exists; pass --renew (creates -r<N>) or --force-tag"
            )
    else:
        tag_name = base_tag

    tag_msg = (
        f"T2-32 campaign batch approval: {req.batch}\n"
        f"OWNER: {owner.raw}\n"
        f"approved_commit: {req.campaigns[0].commit}\n"
        f"expires_at: {expires_at.isoformat()}\n"
    )
    _git_checked(
        [*tag_args, tag_name, "-m", tag_msg, new_head],
        cwd=root,
        env=owner_env,
    )

    # End-to-end post-commit verification on resulting HEAD
    verified = tuple(
        verify_batch_approval(root, req.batch, commit_or_tag=new_head, check_working_tree=True)
    )

    pushed = False
    if push:
        _git_checked(["push", remote, "HEAD", f"refs/tags/{tag_name}"], cwd=root)
        pushed = True

    _emit_telemetry(
        "approval.approved",
        batch=req.batch,
        campaign_ids=[e.campaign_id for e in req.campaigns],
        approved_commit=req.campaigns[0].commit,
        head_commit=new_head,
        tag_name=tag_name,
        owner_email=owner.email,
        renewed=renew,
        pushed=pushed,
    )

    return ApprovalResult(
        ok=True,
        batch=req.batch,
        campaign_ids=tuple(e.campaign_id for e in req.campaigns),
        approved_commit=req.campaigns[0].commit,
        head_commit=new_head,
        tag_name=tag_name,
        owner=owner,
        gates_path=gates_path,
        dry_run=False,
        bootstrapped_owner=bootstrapped,
        renewed=renew,
        pushed=pushed,
        expires_at=expires_at.isoformat(),
        verified=verified,
    )


# ---------------------------------------------------------------------------
# Read-only status inspection (FR-5)
# ---------------------------------------------------------------------------


def _scan_tags_for_batch(repo_root: Path, tag_prefix: str, batch: str) -> list[str]:
    res = _git_run(["tag", "-l", f"{tag_prefix}/{batch}*"], cwd=repo_root)
    if res.returncode != 0:
        return []
    exact = f"{tag_prefix}/{batch}"
    tags: list[str] = []
    for line in res.stdout.splitlines():
        t = line.strip()
        if t == exact or re.fullmatch(re.escape(exact) + r"-r\d+", t):
            tags.append(t)
    return sorted(tags)


def _classify_approval_error(exc: CampaignApprovalError) -> str:
    if isinstance(exc, ApprovalExpiredError):
        return "expired"
    if isinstance(exc, ApprovalBindingMismatchError):
        return "drifted"
    if isinstance(exc, ApprovalMissingError):
        return "pending"
    return "invalid"


def inspect_approval_status(
    repo_root: Path | str | None = None,
    *,
    batch: str = "",
    campaign_id: str = "",
) -> dict[str, Any]:
    """Read-only inspection of T2-32 approval state across requests, gates, campaigns, and tags."""
    root = _resolve_repo_root(repo_root)
    cfg = load_campaign_approval_config(root)
    now_utc = datetime.now(UTC)

    owner_obj: OwnerIdentity | None = None
    owner_error: str | None = None
    owner_path = root / cfg.owner_rel
    if owner_path.is_file():
        try:
            owner_obj = resolve_owner_identity(root, cfg.approvals_dir)
        except ApprovalOwnerMismatchError as exc:
            owner_error = str(exc)

    req_dir = root / cfg.approvals_dir
    gates_dir = root / cfg.gates_dir
    camp_dir = root / cfg.campaigns_dir

    # Discover campaign declarations in <campaigns_dir>/*.toml
    declared_campaigns: dict[str, dict[str, Any]] = {}
    if camp_dir.is_dir():
        for cp in sorted(camp_dir.glob("*.toml")):
            if not cp.is_file():
                continue
            try:
                cdata = tomllib.loads(cp.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                continue
            cid = cdata.get("campaign_id")
            if isinstance(cid, str) and cid.strip():
                declared_campaigns[cid] = {
                    "path": _normalize_repo_path(cp, root) or cp.name,
                    "data": cdata,
                    "batch": str(cdata.get("approval_batch") or cdata.get("batch") or "default"),
                    "approval_bound": _is_approval_bound(cdata),
                }

    items: list[dict[str, Any]] = []
    seen_campaigns: set[str] = set()

    # 1. Inspect all .request.toml files
    req_files = sorted(req_dir.glob("*.request.toml")) if req_dir.is_dir() else []
    for req_file in req_files:
        req_batch = req_file.name.removesuffix(".request.toml")
        if batch and req_batch != batch:
            continue
        try:
            req = parse_request_toml(req_file)
        except CampaignApprovalError as exc:
            if not campaign_id:
                items.append(
                    {
                        "campaign_id": None,
                        "batch": req_batch,
                        "status": "invalid",
                        "reasons": [str(exc)],
                        "drifted_paths": [],
                        "mismatched_digests": [],
                        "expires_at": None,
                        "days_remaining": None,
                        "tag_present": bool(_scan_tags_for_batch(root, cfg.tag_prefix, req_batch)),
                        "tags": _scan_tags_for_batch(root, cfg.tag_prefix, req_batch),
                        "owner": owner_obj.raw if owner_obj else None,
                        "awaiting": None,
                        "scope_premises": [],
                        "unrun_sensitivity_count": 0,
                    }
                )
            continue

        tags = _scan_tags_for_batch(root, cfg.tag_prefix, req.batch)
        gates_file = gates_dir / f"{req.batch}.gates.toml"
        for entry in req.campaigns:
            if campaign_id and entry.campaign_id != campaign_id:
                continue
            seen_campaigns.add(entry.campaign_id)

            # Parse sidecar [premises] from disk or commit C
            premises: list[dict[str, Any]] = []
            for sc_rel in entry.sidecars:
                sc_disk = root / sc_rel
                if sc_disk.is_file():
                    premises.extend(
                        _extract_premises_from_blob(
                            sc_disk.read_bytes(), sc_rel, repo_root=root
                        )
                    )
            unrun_sens = sum(
                1 for p in premises if "sensitivity_unrun" in p.get("warning", [])
            )

            # Check if a gate entry exists at all in gates_file
            has_gate_entry = False
            if gates_file.is_file():
                with contextlib.suppress(CampaignApprovalError):
                    g_entries = parse_gates_toml(gates_file)
                    has_gate_entry = any(
                        g.id == "T2-32" and g.event_ref == entry.campaign_id for g in g_entries
                    )

            if not has_gate_entry:
                # Pending approval (unless request itself already drifted from HEAD)
                reasons: list[str] = ["awaiting human `bth campaign approve`"]
                drifted_paths: list[str] = []
                mismatched_digests: list[str] = []
                status = "pending"
                if owner_error:
                    reasons.append(owner_error)
                try:
                    head_sha = _git_checked(
                        ["rev-parse", "--verify", "HEAD^{commit}"], cwd=root
                    ).strip()
                    _verify_c_to_r_diff_allowlist(
                        root, entry.commit, head_sha, cfg.approvals_dir, cfg.owner_rel
                    )
                    camp_rel, camp_data, camp_sha = _find_campaign_at_commit(
                        entry.campaign_id, root, entry.commit, cfg.campaigns_dir
                    )
                    _assert_working_tree_matches_blob(
                        root, camp_rel, camp_sha, entry.commit, context="Campaign TOML"
                    )
                    if camp_sha != entry.campaign_sha256:
                        raise ApprovalBindingMismatchError("campaign_sha256 mismatch")
                    _compute_campaign_digests_at_commit(
                        camp_data, camp_sha, root, entry.commit, check_working_tree=True
                    )
                except ApprovalBindingMismatchError as exc:
                    status = "drifted"
                    reasons = [str(exc)]
                    mismatched_digests.append(str(exc))
                except CampaignApprovalError as exc:
                    status = "invalid"
                    reasons = [str(exc)]

                items.append(
                    {
                        "campaign_id": entry.campaign_id,
                        "batch": req.batch,
                        "status": status,
                        "reasons": reasons,
                        "drifted_paths": drifted_paths,
                        "mismatched_digests": mismatched_digests,
                        "expires_at": None,
                        "days_remaining": None,
                        "tag_present": bool(tags),
                        "tags": tags,
                        "owner": owner_obj.raw if owner_obj else None,
                        "awaiting": owner_obj.raw if (owner_obj and status == "pending") else None,
                        "scope_premises": premises,
                        "unrun_sensitivity_count": unrun_sens,
                    }
                )
                continue

            # Gate entry exists: run full verification
            try:
                verified = verify_campaign_approval(
                    entry.campaign_id,
                    repo_root=root,
                    batch=req.batch,
                    now=now_utc,
                )
                days_rem = (verified.expires_at - now_utc).total_seconds() / 86400.0
                items.append(
                    {
                        "campaign_id": entry.campaign_id,
                        "batch": req.batch,
                        "status": "active",
                        "reasons": [],
                        "drifted_paths": [],
                        "mismatched_digests": [],
                        "expires_at": verified.expires_at.isoformat(),
                        "days_remaining": round(days_rem, 3),
                        "tag_present": bool(tags),
                        "tags": tags,
                        "owner": verified.owner.raw,
                        "awaiting": None,
                        "scope_premises": premises,
                        "unrun_sensitivity_count": unrun_sens,
                    }
                )
            except CampaignApprovalError as exc:
                cls_status = _classify_approval_error(exc)
                msg = str(exc)
                drifted_paths = [msg] if "touches forbidden path" in msg else []
                mismatched = [msg] if "SHA256 mismatch" in msg or "differs from approved commit" in msg else []
                exp_iso: str | None = None
                days_rem_val: float | None = None
                with contextlib.suppress(Exception):
                    for g in parse_gates_toml(gates_file):
                        if g.id == "T2-32" and g.event_ref == entry.campaign_id:
                            att = _parse_iso_utc(g.attested_at, "status")
                            exp = att + timedelta(days=g.ttl_days)
                            exp_iso = exp.isoformat()
                            days_rem_val = round((exp - now_utc).total_seconds() / 86400.0, 3)
                            break
                items.append(
                    {
                        "campaign_id": entry.campaign_id,
                        "batch": req.batch,
                        "status": cls_status,
                        "reasons": [msg],
                        "drifted_paths": drifted_paths,
                        "mismatched_digests": mismatched,
                        "expires_at": exp_iso,
                        "days_remaining": days_rem_val,
                        "tag_present": bool(tags),
                        "tags": tags,
                        "owner": owner_obj.raw if owner_obj else None,
                        "awaiting": None,
                        "scope_premises": premises,
                        "unrun_sensitivity_count": unrun_sens,
                    }
                )

    # 2. Check orphan gates files without a .request.toml
    if gates_dir.is_dir():
        for gf in sorted(gates_dir.glob("*.gates.toml")):
            g_batch = gf.name.removesuffix(".gates.toml")
            if batch and g_batch != batch:
                continue
            tags = _scan_tags_for_batch(root, cfg.tag_prefix, g_batch)
            try:
                g_entries = parse_gates_toml(gf)
            except CampaignApprovalError as exc:
                if not campaign_id:
                    items.append(
                        {
                            "campaign_id": None,
                            "batch": g_batch,
                            "status": "invalid",
                            "reasons": [str(exc)],
                            "drifted_paths": [],
                            "mismatched_digests": [],
                            "expires_at": None,
                            "days_remaining": None,
                            "tag_present": bool(tags),
                            "tags": tags,
                            "owner": owner_obj.raw if owner_obj else None,
                            "awaiting": None,
                            "scope_premises": [],
                            "unrun_sensitivity_count": 0,
                        }
                    )
                continue
            for ge in g_entries:
                if ge.id != "T2-32" or not ge.event_ref:
                    continue
                if campaign_id and ge.event_ref != campaign_id:
                    continue
                if ge.event_ref in seen_campaigns:
                    continue
                seen_campaigns.add(ge.event_ref)
                try:
                    verified = verify_campaign_approval(
                        ge.event_ref, repo_root=root, batch=g_batch, now=now_utc
                    )
                    days_rem = (verified.expires_at - now_utc).total_seconds() / 86400.0
                    items.append(
                        {
                            "campaign_id": ge.event_ref,
                            "batch": g_batch,
                            "status": "active",
                            "reasons": [],
                            "drifted_paths": [],
                            "mismatched_digests": [],
                            "expires_at": verified.expires_at.isoformat(),
                            "days_remaining": round(days_rem, 3),
                            "tag_present": bool(tags),
                            "tags": tags,
                            "owner": verified.owner.raw,
                            "awaiting": None,
                            "scope_premises": [],
                            "unrun_sensitivity_count": 0,
                        }
                    )
                except CampaignApprovalError as exc:
                    items.append(
                        {
                            "campaign_id": ge.event_ref,
                            "batch": g_batch,
                            "status": _classify_approval_error(exc),
                            "reasons": [str(exc)],
                            "drifted_paths": [],
                            "mismatched_digests": [],
                            "expires_at": None,
                            "days_remaining": None,
                            "tag_present": bool(tags),
                            "tags": tags,
                            "owner": owner_obj.raw if owner_obj else None,
                            "awaiting": None,
                            "scope_premises": [],
                            "unrun_sensitivity_count": 0,
                        }
                    )

    # 3. Unrequested approval-bound campaigns in <campaigns_dir>/*.toml
    for cid, info in declared_campaigns.items():
        if cid in seen_campaigns:
            continue
        if campaign_id and cid != campaign_id:
            continue
        if batch and info["batch"] != batch:
            continue
        if not info["approval_bound"] and cid != campaign_id:
            continue
        tags = _scan_tags_for_batch(root, cfg.tag_prefix, info["batch"])
        items.append(
            {
                "campaign_id": cid,
                "batch": info["batch"],
                "status": "unrequested",
                "reasons": [
                    f"No approval request found at {cfg.approvals_dir}/{info['batch']}.request.toml"
                ],
                "drifted_paths": [],
                "mismatched_digests": [],
                "expires_at": None,
                "days_remaining": None,
                "tag_present": bool(tags),
                "tags": tags,
                "owner": owner_obj.raw if owner_obj else None,
                "awaiting": None,
                "scope_premises": [],
                "unrun_sensitivity_count": 0,
            }
        )

    counts: dict[str, int] = {
        k: 0 for k in ("pending", "active", "expired", "drifted", "invalid", "unrequested")
    }
    for it in items:
        st = it["status"]
        counts[st] = counts.get(st, 0) + 1

    _emit_telemetry(
        "approval.status_checked",
        batch=batch or None,
        campaign_id=campaign_id or None,
        count=len(items),
    )

    return {
        "ok": True,
        "repo_root": str(root),
        "approvals_dir": cfg.approvals_dir,
        "campaigns_dir": cfg.campaigns_dir,
        "tag_prefix": cfg.tag_prefix,
        "owner": owner_obj.raw if owner_obj else None,
        "owner_error": owner_error,
        "counts": counts,
        "count": len(items),
        "items": items,
    }


# ---------------------------------------------------------------------------
# bathos.closing (#6871) Integration Seams (FR-6)
# ---------------------------------------------------------------------------


def _find_approval_bound_campaigns_for_sidecar_at_commit(
    sidecar_path: str,
    repo_root: Path,
    commit: str,
    campaigns_dir: str,
) -> list[str]:
    sc_canon = _canonical_repo_path_at_commit(sidecar_path, repo_root, commit)
    if sc_canon is None:
        raise ApprovalBindingMismatchError(
            f"Sidecar path '{sidecar_path}' is outside the repository"
        )
    ls_res = _git_checked(
        ["ls-tree", "-r", "--name-only", commit, "--", f"{campaigns_dir}/"],
        cwd=repo_root,
        exc_cls=ApprovalBindingMismatchError,
        context=f"Scanning {campaigns_dir}/ at {commit}",
    )
    prefix = f"{campaigns_dir}/"
    matches: list[str] = []
    for raw_line in ls_res.splitlines():
        rel = raw_line.strip()
        if not rel or not rel.endswith(".toml") or "/" in rel[len(prefix) :]:
            continue
        canon, blob = _read_blob_at_commit(
            repo_root, commit, rel, context=f"Campaign '{rel}' at {commit}"
        )
        try:
            cdata = tomllib.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ApprovalBindingMismatchError(
                f"Cannot parse campaign '{canon}' at {commit}: {exc}"
            ) from exc
        mismatch_err = _validate_confirmatory_mode(cdata)
        if mismatch_err:
            raise ApprovalBindingMismatchError(mismatch_err)
        if not _is_approval_bound(cdata):
            continue
        for decl_sc in _extract_campaign_sidecars(cdata):
            decl_canon = _canonical_repo_path_at_commit(decl_sc, repo_root, commit)
            if decl_canon is None:
                raise ApprovalBindingMismatchError(
                    f"Declared sidecar '{decl_sc}' in '{canon}' is outside the repository"
                )
            if decl_canon == sc_canon:
                matches.append(canon)
                break
    return matches


def _resolve_campaign_id_for_closing(
    campaign_spec: str,
    repo_root: Path,
    r_commit: str,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Resolve `group.campaign` (TOML path or campaign_id) at `r_commit`."""
    looks_like_path = (
        campaign_spec.endswith(".toml") or "/" in campaign_spec or "\\" in campaign_spec
    )
    if looks_like_path:
        rel_norm = _normalize_repo_path(campaign_spec, repo_root)
        if rel_norm is None:
            raise ApprovalBindingMismatchError(
                f"Campaign path '{campaign_spec}' is outside repository"
            )
        canon, blob = _read_blob_at_commit(
            repo_root, r_commit, rel_norm, context=f"Closing campaign '{campaign_spec}'"
        )
        try:
            cdata = tomllib.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ApprovalBindingMismatchError(
                f"Cannot parse campaign '{canon}' at {r_commit}: {exc}"
            ) from exc
        cid = cdata.get("campaign_id") or cdata.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise ApprovalBindingMismatchError(
                f"Campaign file '{canon}' at {r_commit} has no campaign_id"
            )
        return cid.strip(), canon, cdata
    return campaign_spec, None, None


def _closing_error_result(exc: CampaignApprovalError) -> ApprovalCheckResult:
    from bathos.closing import ApprovalCheckResult

    code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CAMPAIGN_APPROVAL_ERROR)
    return ApprovalCheckResult(
        ok=False,
        reason=str(exc),
        details={"error_code": code.value, "exception": type(exc).__name__},
    )


def closing_approval_checker(
    ctx: ClosingApprovalContext,
    *,
    commit_or_tag: str | None = None,
) -> ApprovalCheckResult:
    """`bathos.closing.ApprovalChecker` enforcing T2-32, OWNER, C..R diff, SHA-256s, and TTL."""
    from bathos.closing import ApprovalCheckResult

    try:
        _check_no_freshness_skip()
        repo_root = _resolve_repo_root(ctx.project_root)
        cfg = load_campaign_approval_config(repo_root)
    except CampaignApprovalError as exc:
        return _closing_error_result(exc)

    group = ctx.group
    timestamps = [r.timestamp for r in ctx.matched_runs if r.timestamp is not None]

    # Resolve target commit(s) R -> associated timestamps
    commit_batches: list[tuple[str, list[datetime]]] = []
    if commit_or_tag is not None:
        commit_batches.append((commit_or_tag, timestamps))
    elif ctx.matched_runs:
        by_hash: dict[str, list[datetime]] = {}
        for run in ctx.matched_runs:
            if run.git_dirty:
                return ApprovalCheckResult(
                    ok=False,
                    reason=f"Matched run '{run.id}' has git_dirty=True; cannot verify commit-bound approval",
                    details={"error_code": BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED.value},
                )
            if not run.git_hash or run.git_hash in ("", "unknown"):
                return ApprovalCheckResult(
                    ok=False,
                    reason=f"Matched run '{run.id}' lacks a valid git_hash; cannot verify commit-bound approval",
                    details={"error_code": BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED.value},
                )
            by_hash.setdefault(run.git_hash, [])
            if run.timestamp is not None:
                by_hash[run.git_hash].append(run.timestamp)
        for gh, ts_list in by_hash.items():
            commit_batches.append((gh, ts_list))
    else:
        # Empty matched_runs invoked directly (verify_closing skips min_runs=0 before calling).
        commit_batches.append(("HEAD", []))

    for target_ref, ts_for_commit in commit_batches:
        try:
            r_commit = _git_checked(
                ["rev-parse", "--verify", f"{target_ref}^{{commit}}"],
                cwd=repo_root,
                exc_cls=ApprovalBindingMismatchError,
                context=f"Resolving closing target commit '{target_ref}'",
            ).strip()

            if group.campaign:
                cid, camp_rel, camp_data = _resolve_campaign_id_for_closing(
                    group.campaign, repo_root, r_commit
                )
                verified = verify_campaign_approval(
                    cid,
                    repo_root=repo_root,
                    campaign_path=camp_rel,
                    commit_or_tag=r_commit,
                    timestamps=ts_for_commit,
                    check_working_tree=False,
                )
                if group.sidecar:
                    sc_canon = _canonical_repo_path_at_commit(group.sidecar, repo_root, r_commit)
                    if sc_canon is None:
                        raise ApprovalBindingMismatchError(
                            f"Group sidecar '{group.sidecar}' escapes repository at {r_commit}"
                        )
                    decl_canons = [
                        _canonical_repo_path_at_commit(s, repo_root, verified.approved_commit)
                        for s in verified.sidecars
                    ]
                    if sc_canon not in decl_canons:
                        raise ApprovalBindingMismatchError(
                            f"Sidecar '{group.sidecar}' is not declared by approved campaign '{cid}'"
                        )
                if camp_data is not None:
                    mismatch_err = _validate_confirmatory_mode(camp_data)
                    if mismatch_err:
                        raise ApprovalBindingMismatchError(mismatch_err)
            elif group.sidecar:
                bound = _find_approval_bound_campaigns_for_sidecar_at_commit(
                    group.sidecar, repo_root, r_commit, cfg.campaigns_dir
                )
                if bound:
                    raise ApprovalMissingError(
                        f"Sidecar '{group.sidecar}' is named by approval-bound campaign(s) "
                        f"{bound} at {r_commit}, but closing group omitted 'campaign'"
                    )
        except CampaignApprovalError as exc:
            return _closing_error_result(exc)

    return ApprovalCheckResult(ok=True)


def make_closing_approval_checker(*, commit_or_tag: str | None = None) -> ApprovalChecker:
    """Build an `ApprovalChecker` callback optionally pinned to `commit_or_tag`."""

    def _checker(ctx: ClosingApprovalContext) -> ApprovalCheckResult:
        return closing_approval_checker(ctx, commit_or_tag=commit_or_tag)

    return _checker


__all__ = [
    "APPROVAL_AGENT_ENV_VARS",
    "FRESHNESS_SKIP_ENV_VARS",
    "ApprovalAgentRefusedError",
    "ApprovalBindingMismatchError",
    "ApprovalDuplicateError",
    "ApprovalExpiredError",
    "ApprovalMissingError",
    "ApprovalOwnerMismatchError",
    "ApprovalRequest",
    "ApprovalResult",
    "BindingMismatchError",
    "CampaignApprovalError",
    "DuplicateApprovalError",
    "GateEntry",
    "NoMatchingApprovalError",
    "OwnerIdentity",
    "OwnerMismatchError",
    "RequestCampaignEntry",
    "VerifiedCampaignApproval",
    "approve_batch_request",
    "bootstrap_owner",
    "build_approval_request",
    "closing_approval_checker",
    "detect_agent_env_vars",
    "format_bind_note",
    "inspect_approval_status",
    "make_closing_approval_checker",
    "parse_bind_note",
    "parse_gates_toml",
    "parse_request_toml",
    "require_human_approval_environment",
    "resolve_owner_identity",
    "resolve_request_target",
    "verify_batch_approval",
    "verify_campaign_approval",
]
