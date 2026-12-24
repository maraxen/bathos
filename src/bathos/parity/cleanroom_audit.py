"""Clean-room trace audit (the transcript search), derived read log, spec leak scan & similarity scan (WP25).

Implements Parity Evidence Standard (spec 261123) §5.4–§5.5, §12.2 WP25, and
spec 261209 A15 / A24:
- Three collectors:
  1. Committing sessions via git commit trailers on declared implementation paths
     (requiring trailer-to-session mapping OR a person's judgement record; flagging
     undeclared committing sessions).
  2. Praxia dispatch records (``.praxia/dispatch_runs.jsonl``, ``dispatches.jsonl``,
     ``agent_results.jsonl``, and configurable overrides).
  3. Archived Claude Code transcripts parsed via
     ``cisternal.usage.transcript.discover_transcript_files``.
- Derived read log evaluating collected implementer tool calls against the WP24 deny policy.
- Deterministic spec leak scan (callable before ``spec_sha256`` is fixed and during audit)
  scanning spec text + redacted discrepancy views (including ``says`` values) with fixed
  flag ordering (A24) and person-judgement adjudication.
- Supplementary similarity scan (normalized token k-grams + Python AST shape) flagged
  as ``supplementary=True``.
- Level-achieved computation (§5.5) and content-addressed audit persistence in the parity
  store exposing ``level_achieved``, ``l3``, ``findings[]``, ``sessions[]``, and ``sha256``
  (A15) with zero ``pyarrow`` imports on the runtime writer path.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import subprocess
import tokenize
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from cisternal.usage.policy_hook import PathUrlPolicy, evaluate_policy, load_policy
from cisternal.usage.transcript import discover_transcript_files

from bathos.errors import CleanroomAuditError
from bathos.parity import cleanroom_git as cg
from bathos.parity.cleanroom_calls import (
    BROKEN_LINE_ADVICE,
    SPAWN_TOOLS,
    broken_lines_text,
    is_advisor,
    match_calls,
    merge_decisions,
    name_calls,
    never_ran,
    read_transcript_line,
    server_calls,
    server_result_ids,
    spawn_failed,
    unknown_types,
)
from bathos.parity.cleanroom_git import scrubbed_git_env
from bathos.parity.cleanroom_policy import (
    L2_REASON_TEXT,
    CleanroomDenyLogError,
    build_l2_evidence_bundle,
    deny_log_position_holds,
    find_cleanroom_marker,
    hook_decision_entries,
    is_surface_hook_wired,
    load_cleanroom_marker,
    load_session_latch,
    read_deny_log,
    withhold_l2,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    validate_safe_store_segment,
)

__all__ = [
    "CLEANROOM_AUDIT_SCHEMA_VERSION",
    "CLEANROOM_SPEC_SCAN_SCHEMA_VERSION",
    "audit_cleanroom_record",
    "SEARCH_IS_SEPARATE",
    "record_lacks_spec",
    "audit_currency",
    "cleanroom_audit_path",
    "collect_committing_sessions",
    "collect_dispatch_records",
    "collect_transcript_events",
    "derive_read_log",
    "load_cleanroom_audit",
    "scan_implementation_similarity",
    "scan_spec_leaks",
]

CLEANROOM_AUDIT_SCHEMA_VERSION = "cleanroom_audit.v3"
_READABLE_AUDIT_SCHEMAS = ("cleanroom_audit.v1", CLEANROOM_AUDIT_SCHEMA_VERSION)
CLEANROOM_SPEC_SCAN_SCHEMA_VERSION = "cleanroom_spec_scan.v1"

_LEVEL_ORDER = {"L1": 1, "L2-hook": 2, "L2-os": 3}
_ROLES = ("spec_author", "verifier", "implementer")
#: Tools that start a subagent, whose own transcript the audit also needs.

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_MAX_SIM_FILE_BYTES = 2 * 1024 * 1024

_TRAILER_SESSION_KEYS: tuple[str, ...] = (
    "bathos-session",
    "bathos_session",
    "cleanroom-session",
    "cleanroom_session",
    "praxia-session",
    "praxia_session",
    "session-id",
    "session_id",
    "session-key",
    "session_key",
)
_TRAILER_DISPATCH_KEYS: tuple[str, ...] = ("dispatch-id", "dispatch_id")
_TRAILER_AGENT_KEYS: tuple[str, ...] = ("agent-id", "agent_id")
_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {"Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "edit_file"}
)

_FILE_LINE_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.(?:py|rs|c|cc|cpp|h|hpp|jl|jax|ts|js)):L?(\d+)\b")
_GITHUB_BLOB_RE = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/blob/", re.IGNORECASE)
_BACKTICK_CODE_RE = re.compile(r"`([^`\n]{2,120})`")
_CODE_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\([^()\n]{0,80}\)")
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_CODE_ATTR_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_.]*\b")
_CODE_KEYWORD_RE = re.compile(
    r"\b(?:def|class|return|import|from|lambda|yield|elif|except|raise)\s+[A-Za-z_][A-Za-z0-9_]*"
)

_SOURCE_EXTENSIONS = frozenset({".py", ".c", ".cc", ".cpp", ".h", ".hpp", ".rs", ".jl"})
_WORD_OR_OP_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?|==|!=|<=|>=|->|[+\-*/=<>]+")
_PY_KEYWORDS = frozenset(
    {
        "False",
        "None",
        "True",
        "and",
        "as",
        "assert",
        "async",
        "await",
        "break",
        "class",
        "continue",
        "def",
        "del",
        "elif",
        "else",
        "except",
        "finally",
        "for",
        "from",
        "global",
        "if",
        "import",
        "in",
        "is",
        "lambda",
        "nonlocal",
        "not",
        "or",
        "pass",
        "raise",
        "return",
        "try",
        "while",
        "with",
        "yield",
    }
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256((_canonical_json(obj) + "\n").encode("utf-8")).hexdigest()


def cleanroom_audit_path(store: ParityStore, record_id: str) -> Path:
    """Return the index path ``<store>/cleanroom/audits/<record_id>.json``."""
    seg = validate_safe_store_segment(record_id, "record_id")
    return store.root / "cleanroom" / "audits" / f"{seg}.json"


def load_cleanroom_audit(store: ParityStore, record_id: str) -> dict[str, Any] | None:
    """Load and SHA-verify the persisted WP25 clean-room audit record for *record_id*."""
    idx_path = cleanroom_audit_path(store, record_id)
    if idx_path.is_symlink():
        raise CleanroomAuditError(f"Refusing symlinked clean-room audit file {idx_path}")
    if not idx_path.is_file():
        return None
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CleanroomAuditError(f"Corrupted clean-room audit file {idx_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise CleanroomAuditError(f"Clean-room audit file {idx_path} must be a JSON object")
    if raw.get("record_id") != record_id:
        raise CleanroomAuditError(
            f"Clean-room audit file {idx_path} record_id mismatch: {raw.get('record_id')!r} != {record_id!r}"
        )
    if raw.get("schema_version") not in _READABLE_AUDIT_SCHEMAS:
        raise CleanroomAuditError(
            f"Clean-room audit file {idx_path} invalid schema_version {raw.get('schema_version')!r}"
        )

    stored_sha = str(raw.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", stored_sha):
        raise CleanroomAuditError(
            f"Clean-room audit file {idx_path} has invalid sha256 {stored_sha!r}"
        )

    try:
        blob = store.get_bytes(stored_sha)
        blob_obj = json.loads(blob.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise CleanroomAuditError(
            f"Clean-room audit content blob {stored_sha} missing or corrupt: {exc}"
        ) from exc
    if not isinstance(blob_obj, dict):
        raise CleanroomAuditError(f"Clean-room audit blob {stored_sha} must be a JSON object")

    body = {k: v for k, v in raw.items() if k != "sha256"}
    if blob_obj != body:
        raise CleanroomAuditError(
            f"Clean-room audit {idx_path} payload disagrees with CAS blob {stored_sha}"
        )
    recomputed = _sha256_canonical(body)
    if recomputed != stored_sha:
        raise CleanroomAuditError(
            f"Clean-room audit {idx_path} sha256 mismatch: stored {stored_sha}, recomputed {recomputed}"
        )
    return raw


#: Said wherever a level and the search are printed together.
SEARCH_IS_SEPARATE = (
    "The transcript search is separate from the L levels: it is not a level and does not raise one."
)

#: Findings that show something wrong. Any other finding means that evidence is missing.
_VIOLATIONS = frozenset(
    {
        "CROSS_RECORD_LATCH_MISMATCH",
        "DECLARED_POLICY_MISMATCH",
        "POLICY_MISMATCH",
        "DENY_LOG_CHANGED",
        "DENY_NOT_IN_TRANSCRIPT",
        "DIRTY_IMPL_PATH",
        "POST_SEAL_ACTIVITY",
        "SPEC_LEAK_DETECTED",
        "UNDECLARED_COMMITTING_SESSION",
        "UNDECLARED_DISPATCH_SESSION",
        "UNDECLARED_TRANSCRIPT_EDITOR",
        "UNMAPPED_COMMIT",
        "UNSESSIONED_CHANGE",
        "UPSTREAM_ACCESS_IN_TRANSCRIPT",
        "UPSTREAM_ATTACHED_IN_TRANSCRIPT",
    }
)


def level_text(
    level: str | None,
    *,
    declared: bool,
    clean: bool,
    codes: Sequence[str],
    searched: tuple[int, int],
) -> str:
    """The level and the result of the transcript search, in words."""
    if level is None:
        level = (
            "none (the record declares no specification: provenance.spec_sha256)"
            if declared
            else "none (no readable declaration, so no specification)"
        )
    # the calls the search examined, of those that ran; hook decisions are counted elsewhere
    covered = f"arguments of {searched[0]} of {searched[1]} tool calls searched"
    if clean:
        return f"{level}; transcript search clean ({covered})"
    wrong = [c for c in codes if c in _VIOLATIONS]
    reasons = list(dict.fromkeys(wrong or codes))
    why = ", ".join(reasons[:3]) + (f" and {len(reasons) - 3} more" if len(reasons) > 3 else "")
    status = "not clean" if wrong else "incomplete"
    return f"{level}; transcript search {status} ({covered}): {why or 'no commit or session to search'}"


def _listed_sessions(declaration: Mapping[str, Any] | None) -> list[str]:
    """``provenance.implementer_sessions`` of the declaration, as written."""
    prov = (declaration or {}).get("provenance")
    listed = prov.get("implementer_sessions") if isinstance(prov, Mapping) else None
    if not isinstance(listed, list):
        return []
    return [s.strip() for s in listed if isinstance(s, str) and s.strip()]


#: Findings that say something declared, opened or logged is not in the evidence.
_UNACCOUNTED = frozenset(
    {
        "DECISION_NOT_IN_TRANSCRIPT",
        "DENY_LOG_CHANGED",
        "DENY_LOG_UNREADABLE",
        "DENY_NOT_IN_TRANSCRIPT",
        "NO_TOOL_CALLS",
        "RESULT_WITHOUT_CALL",
        "SEGMENT_UNSEALED",
        "SESSION_NOT_OPENED",
        "SUBAGENT_TRANSCRIPT_NOT_COLLECTED",
        "TRANSCRIPT_CORRUPT",
        "TRANSCRIPT_MISSING_OR_CORRUPT",
        "TRANSCRIPT_NOT_COLLECTED",
        "UNKNOWN_TRANSCRIPT_TYPE",
    }
)


def record_lacks_spec(store: ParityStore, record_id: str) -> bool:
    """Whether *record_id* has no level: the store holds no declaration of it that names a
    specification."""
    declaration, _opens, _seals = _load_declaration_and_sessions_from_store(store, record_id)
    return declaration is None or not _declared_spec_chain(declaration)


def _evidence_fingerprint(
    store: ParityStore,
    *,
    record_id: str,
    session_ids: Collection[str],
    worktree: Path | None,
    paths: Sequence[str],
    flag_ids: Collection[str],
) -> str:
    """A digest of what an audit of *record_id* read and can change afterwards.

    The record's declaration and session entries, its person judgements, its denials, the sessions
    logged under it and the uncommitted files under the declared paths. A judgement is the record's
    when it names the record or one of the spec flags in *flag_ids*. Allowed decisions are left
    out, so that a session that goes on after its seal does not make a stored audit old.
    """
    entries: list[str] = []
    if (store.root / "ledger").is_dir():
        from bathos.parity.ledger import KIND_CLEANROOM_SESSION, KIND_DECLARATION, read_entries

        entries = [
            str(e.entry_id)
            for e in read_entries(store.root)
            if e.record_id == record_id and e.kind in (KIND_DECLARATION, KIND_CLEANROOM_SESSION)
        ]
    try:
        logged = read_deny_log(store)
    except CleanroomDenyLogError:
        logged = []
    mine = set(session_ids)
    denials = sum(
        1
        for e in logged
        if e.get("decision") == "deny"
        and not e.get("is_probe")
        and (e.get("record_id") == record_id or e.get("session_id") in mine)
    )
    try:
        dirty = (
            list(cg.dirty_paths(worktree, paths))
            if worktree is not None and worktree.is_dir()
            else None
        )
    except cg.CleanroomGitError:
        dirty = None
    return _sha256_canonical(
        {
            "entries": entries,
            "judgements": [
                j
                for j in _load_person_judgements(store)
                if any(name in _canonical_json(j) for name in (record_id, *flag_ids))
            ],
            "denials": denials,
            "logged_sessions": sorted(
                {str(e.get("session_id")) for e in logged if e.get("record_id") == record_id}
            ),
            "dirty": dirty,
        }
    )


def audit_currency(store: ParityStore, audit: Mapping[str, Any]) -> list[str]:
    """Why the level of a stored *audit* may not be shown as current; empty when it may.

    A stored audit speaks for the format, the HEAD, the declared spec and the evidence it was
    computed from.
    """
    if audit.get("schema_version") != CLEANROOM_AUDIT_SCHEMA_VERSION:
        return [
            f"the audit has the older format {audit.get('schema_version')}: run "
            "`bth cleanroom audit` again"
        ]
    used = audit.get("inputs") or {}
    reasons: list[str] = []
    worktree = str(used.get("worktree") or "")
    try:
        head = cg.head_commit(Path(worktree)) if worktree and Path(worktree).is_dir() else ""
    except cg.CleanroomGitError:
        head = ""
    if not head:
        reasons.append(f"HEAD could not be checked in the audited worktree {worktree!r}")
    elif head != used.get("worktree_head"):
        reasons.append(
            f"HEAD of {worktree} is {head[:12]}, and the audit read "
            f"{str(used.get('worktree_head'))[:12]}"
        )
    declaration, _opens, _seals = _load_declaration_and_sessions_from_store(
        store, str(audit.get("record_id"))
    )
    chain = _declared_spec_chain(declaration)
    if (chain[-1] if chain else None) != used.get("declared_spec_sha256"):
        reasons.append("the declared spec has changed since the audit")
    now = _evidence_fingerprint(
        store,
        record_id=str(audit.get("record_id")),
        session_ids=[str(s.get("session_id")) for s in audit.get("sessions") or ()],
        worktree=Path(worktree) if worktree else None,
        paths=[str(p) for p in used.get("impl_paths") or ()],
        flag_ids=[
            str(f["flag_id"]) for f in (audit.get("spec_leak_scan") or {}).get("flags") or ()
        ],
    )
    if now != used.get("evidence_sha256"):
        reasons.append(
            "the record's declaration, sessions, judgements, denials or uncommitted files have "
            "changed since the audit: run `bth cleanroom audit` again"
        )
    return reasons


# --------------------------------------------------------------------------- ledger & judgement helpers (lazy)


def _load_declaration_and_sessions_from_store(
    store: ParityStore,
    record_id: str,
) -> tuple[Mapping[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read declaration, cleanroom_session opens, and seals from the parity ledger lazily."""
    if not (store.root / "ledger").is_dir():
        return None, [], []
    import tomllib

    from bathos.parity.ledger import KIND_CLEANROOM_SESSION, KIND_DECLARATION, read_entries

    entries = read_entries(store.root)
    decl_entry = None
    opens: list[dict[str, Any]] = []
    seals: list[dict[str, Any]] = []
    for e in entries:
        if e.record_id != record_id:
            continue
        if e.kind == KIND_DECLARATION:
            decl_entry = e
        elif e.kind == KIND_CLEANROOM_SESSION:
            try:
                pl = json.loads(e.payload)
            except ValueError:
                continue
            if pl.get("event") == "open":
                opens.append(pl)
            elif pl.get("event") == "seal":
                seals.append(pl)

    declaration: Mapping[str, Any] | None = None
    if decl_entry is not None:
        try:
            declaration = tomllib.loads(
                store.get_bytes(decl_entry.declaration_sha256).decode("utf-8")
            )
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            declaration = None
    return declaration, opens, seals


def _has_symlink_below(path: Path, root: Path) -> bool:
    """Return True if *path* or any intermediate directory down from *root* is a symlink."""
    cur = path
    while cur != root:
        if cur.is_symlink():
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


_NEGATIVE_JUDGEMENT_CHOICES: frozenset[str] = frozenset(
    {
        "withdrawn",
        "leak_confirmed",
        "blocked",
        "denied",
        "fail",
        "reject",
        "rejected",
        "unsafe",
        "unverified",
    }
)


def _is_valid_person_judgement(j: Mapping[str, Any]) -> bool:
    actor = j.get("actor")
    if not isinstance(actor, Mapping) or str(actor.get("kind") or "").strip() != "person":
        return False
    if not str(j.get("wrong_if") or "").strip():
        return False
    choice = str(j.get("choice") or "").strip().lower()
    return bool(choice) and choice not in _NEGATIVE_JUDGEMENT_CHOICES


def _load_person_judgements(store: ParityStore) -> list[dict[str, Any]]:
    """Read all active, chain-verified person-authored judgements from the store lazily."""
    j_root = store.root / "judgements"
    if not (j_root / "ledger").is_dir():
        return []
    from bathos.parity.ledger import ParityLedgerError, read_entries, verify_chain

    try:
        verdict = verify_chain(j_root)
    except ParityLedgerError as exc:
        raise CleanroomAuditError(f"Judgement ledger integrity check failed: {exc}") from exc
    if not verdict.ok:
        raise CleanroomAuditError(
            f"Judgement ledger chain verification failed at {j_root}: "
            f"{verdict.reason or verdict.first_broken}"
        )

    parsed_rows: list[dict[str, Any]] = []
    superseded_ids: set[str] = set()
    for e in read_entries(j_root):
        try:
            pl = json.loads(e.payload)
        except ValueError as exc:
            raise CleanroomAuditError(
                f"Malformed judgement ledger entry {e.entry_id}: {exc}"
            ) from exc
        if not isinstance(pl, Mapping):
            continue
        row = dict(pl)
        sup_target = str(row.get("supersedes") or "").strip()
        if sup_target:
            superseded_ids.add(sup_target)
        parsed_rows.append(row)

    out: list[dict[str, Any]] = []
    for row in parsed_rows:
        jid = str(row.get("id") or row.get("judgement_id") or "").strip()
        if jid and jid in superseded_ids:
            continue
        if str(row.get("superseded_by") or "").strip():
            continue
        if _is_valid_person_judgement(row):
            out.append(row)
    return out


# --------------------------------------------------------------------------- Collector 1: git commits & trailers


def _parse_commit_trailers(message: str) -> dict[str, str]:
    """Parse git trailers from the final contiguous trailer paragraph."""
    trailers: dict[str, str] = {}
    lines = message.rstrip().splitlines()
    if not lines:
        return trailers
    idx = len(lines) - 1
    while idx >= 0 and not lines[idx].strip():
        idx -= 1
    saw_trailer = False
    while idx >= 0:
        line = lines[idx]
        if not line.strip():
            if saw_trailer:
                break
            idx -= 1
            continue
        m = re.match(r"^\s*([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.+?)\s*$", line)
        if m:
            saw_trailer = True
            trailers.setdefault(m.group(1).lower(), m.group(2).strip())
            idx -= 1
        elif saw_trailer and (line.startswith(" ") or line.startswith("\t")):
            idx -= 1
        else:
            break
    return trailers


def _commit_has_person_judgement(
    commit_sha: str,
    record_id: str,
    person_judgements: Sequence[Mapping[str, Any]],
) -> str | None:
    """The id of the person judgement that attributes *commit_sha*, if there is one."""
    short = commit_sha[:12]
    accepted_subjects = {
        f"commit:{commit_sha}",
        f"commit:{short}",
        f"record:{record_id}/commit:{commit_sha}",
        f"record:{record_id}/commit:{short}",
    }
    for j in person_judgements:
        # ``issue_clean_room`` is the step that a clean-room attribution is recorded under
        if (
            _is_valid_person_judgement(j)
            and j.get("step") == "issue_clean_room"
            and str(j.get("subject") or "").strip() in accepted_subjects
        ):
            return str(j.get("id") or j.get("judgement_id") or "judgement")
    return None


def collect_committing_sessions(
    repo_root: Path,
    *,
    record_id: str,
    impl_paths: Sequence[str],
    declared_session_ids: Collection[str],
    declared_session_keys: Collection[str] = (),
    declared_agent_ids: Collection[str] = (),  # noqa: ARG001 — kept for caller compatibility
    declared_pairs: Collection[tuple[str, str]] = (),
    declared_dispatch_ids: Collection[str] = (),
    dispatch_expected_pairs: Mapping[str, tuple[str, str]] | None = None,
    base_commit: str = "",
    person_judgements: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Collector 1: map every commit touching *impl_paths* to a declared session or person judgement."""
    repo = Path(repo_root).resolve()
    if not repo.is_dir():
        return {
            "commits": [],
            "sessions": [],
            "findings": [
                {
                    "code": "UNVERIFIED_COMMIT_HISTORY",
                    "severity": "fail",
                    "supplementary": False,
                    "message": f"Worktree/repo root does not exist: {repo}",
                }
            ],
            "all_mapped": False,
        }
    if not impl_paths:
        return {
            "commits": [],
            "sessions": [],
            "findings": [
                {
                    "code": "UNVERIFIED_COMMIT_HISTORY",
                    "severity": "fail",
                    "supplementary": False,
                    "message": "No declared implementation paths to verify commit history",
                }
            ],
            "all_mapped": False,
        }

    eff_base = base_commit.strip()
    if eff_base.startswith("-"):
        return {
            "commits": [],
            "sessions": [],
            "findings": [
                {
                    "code": "UNVERIFIED_COMMIT_HISTORY",
                    "severity": "fail",
                    "supplementary": False,
                    "message": f"Invalid base_commit ref {eff_base!r}",
                }
            ],
            "all_mapped": False,
        }

    if eff_base:
        anc = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", eff_base, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            env=scrubbed_git_env(),
            timeout=30,
        )
        if anc.returncode != 0:
            return {
                "commits": [],
                "sessions": [],
                "findings": [
                    {
                        "code": "UNVERIFIED_COMMIT_HISTORY",
                        "severity": "fail",
                        "supplementary": False,
                        "message": f"base_commit {eff_base!r} is not an ancestor of HEAD in {repo}: {anc.stderr.strip()}",
                    }
                ],
                "all_mapped": False,
            }

    status_proc = subprocess.run(
        ["git", "-C", str(repo), "--literal-pathspecs", "status", "--porcelain", "--", *impl_paths],
        capture_output=True,
        text=True,
        check=False,
        env=scrubbed_git_env(),
        timeout=30,
    )
    findings: list[dict[str, Any]] = []
    if status_proc.returncode != 0:
        findings.append(
            {
                "code": "UNVERIFIED_COMMIT_HISTORY",
                "severity": "fail",
                "supplementary": False,
                "message": f"git status failed in {repo}: {status_proc.stderr.strip()}",
            }
        )
    else:
        dirty_lines = [ln.strip() for ln in status_proc.stdout.splitlines() if ln.strip()]
        if dirty_lines:
            findings.append(
                {
                    "code": "DIRTY_IMPL_PATH",
                    "severity": "fail",
                    "supplementary": False,
                    "files": dirty_lines,
                    "message": f"Uncommitted changes under declared implementation paths in {repo}: {dirty_lines}",
                }
            )

    rev_range = f"{eff_base}..HEAD" if eff_base else "HEAD"
    sep_rec = "\x1e"
    sep_fld = "\x1f"
    cmd = [
        "git",
        "-C",
        str(repo),
        "--literal-pathspecs",
        "log",
        "-m",
        "--full-history",
        f"--format={sep_rec}%H{sep_fld}%B{sep_fld}",
        "--name-only",
        rev_range,
        "--",
        *impl_paths,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            env=scrubbed_git_env(),
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CleanroomAuditError(f"git log failed in {repo}: {exc}") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        findings.append(
            {
                "code": "UNVERIFIED_COMMIT_HISTORY",
                "severity": "fail",
                "supplementary": False,
                "message": f"git log failed in {repo}: {stderr}",
            }
        )
        return {"commits": [], "sessions": [], "findings": findings, "all_mapped": False}

    commits: list[dict[str, Any]] = []
    sessions_seen: dict[tuple[str, str], dict[str, Any]] = {}
    all_mapped = len(findings) == 0

    declared_ids = {str(x) for x in declared_session_ids if str(x)}
    declared_keys = {str(x) for x in declared_session_keys if str(x)}
    declared_dids = {str(x) for x in declared_dispatch_ids if str(x)}
    pair_set: set[tuple[str, str]] = {(str(s), str(a)) for s, a in declared_pairs if str(s)}
    if not pair_set:
        for sid in declared_ids:
            pair_set.add((sid, ""))
    did_map = dict(dispatch_expected_pairs or {})

    for chunk in proc.stdout.split(sep_rec):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(sep_fld)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        body = parts[1]
        files = [
            ln.strip() for ln in (parts[2] if len(parts) > 2 else "").splitlines() if ln.strip()
        ]
        trailers = _parse_commit_trailers(body)

        sess_ref = ""
        for k in _TRAILER_SESSION_KEYS:
            if k in trailers:
                sess_ref = trailers[k]
                break
        dispatch_id = next((trailers[k] for k in _TRAILER_DISPATCH_KEYS if k in trailers), "")
        agent_id = next((trailers[k] for k in _TRAILER_AGENT_KEYS if k in trailers), "")

        judgement_id = _commit_has_person_judgement(sha, record_id, person_judgements)

        if sess_ref:
            valid_id = bool(_SESSION_ID_RE.match(sess_ref))
            exp_did_pair = did_map.get(dispatch_id) if dispatch_id else None
            did_ok = bool(dispatch_id) and (
                dispatch_id in declared_dids
                and (
                    exp_did_pair == (sess_ref, agent_id)
                    if exp_did_pair is not None
                    else ((sess_ref, agent_id) in pair_set)
                )
            )
            is_declared = valid_id and (
                (sess_ref, agent_id) in pair_set
                or (
                    sess_ref in declared_keys
                    and (not agent_id or (sess_ref, agent_id) in pair_set)
                    and ((sess_ref, agent_id) in pair_set)
                )
                or did_ok
            )
            if is_declared:
                mapped_via = "trailer"
                sessions_seen.setdefault(
                    (sess_ref, agent_id),
                    {
                        "session_id": sess_ref,
                        "agent_id": agent_id,
                        "dispatch_id": dispatch_id,
                        "working_dir": str(repo),
                        "collector": "git_trailer",
                        "declared": True,
                    },
                )
            elif judgement_id is not None:
                mapped_via = "judgement"
            else:
                all_mapped = False
                mapped_via = "undeclared_session"
                if valid_id:
                    sessions_seen.setdefault(
                        (sess_ref, agent_id),
                        {
                            "session_id": sess_ref,
                            "agent_id": agent_id,
                            "dispatch_id": dispatch_id,
                            "working_dir": str(repo),
                            "collector": "git_trailer",
                            "declared": False,
                        },
                    )
                findings.append(
                    {
                        "code": "UNDECLARED_COMMITTING_SESSION",
                        "severity": "fail",
                        "supplementary": False,
                        "commit": sha,
                        "session_id": sess_ref,
                        "agent_id": agent_id,
                        "files": files,
                        "message": (
                            f"Commit {sha[:12]} touching {files} carries undeclared/invalid session "
                            f"trailer {sess_ref!r} (agent={agent_id!r})"
                        ),
                    }
                )
        elif judgement_id is not None:
            mapped_via = "judgement"
        else:
            all_mapped = False
            mapped_via = "unmapped"
            findings.append(
                {
                    "code": "UNMAPPED_COMMIT",
                    "severity": "fail",
                    "supplementary": False,
                    "commit": sha,
                    "files": files,
                    "message": (
                        f"Commit {sha[:12]} touching declared implementation path(s) {files} has no "
                        "session trailer and no person judgement"
                    ),
                }
            )

        commits.append(
            {
                "sha": sha,
                "files": files,
                "session_ref": sess_ref,
                "agent_id": agent_id,
                "dispatch_id": dispatch_id,
                "judgement_id": judgement_id,
                "mapped_via": mapped_via,
            }
        )

    if not commits:
        all_mapped = False
        findings.append(
            {
                "code": "UNVERIFIED_COMMIT_HISTORY",
                "severity": "fail",
                "supplementary": False,
                "message": (
                    f"No commits touching declared path(s) {list(impl_paths)} found in {rev_range}"
                ),
            }
        )

    return {
        "commits": commits,
        "sessions": list(sessions_seen.values()),
        "findings": findings,
        "all_mapped": all_mapped,
    }


# --------------------------------------------------------------------------- Collector 2: praxia dispatch records


def _resolve_dispatch_files(
    repo_root: Path | None,
    explicit_files: Sequence[Path | str],
) -> list[Path]:
    candidates: list[Path] = [Path(p).resolve() for p in explicit_files if str(p).strip()]
    if repo_root is not None:
        roots = [repo_root.resolve()]
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
                capture_output=True,
                text=True,
                check=False,
                env=scrubbed_git_env(),
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                common = Path(proc.stdout.strip())
                if not common.is_absolute():
                    common = (repo_root / common).resolve()
                primary = common.resolve().parent
                if primary not in roots:
                    roots.append(primary)
        except (OSError, subprocess.SubprocessError):
            pass
        for r in roots:
            for name in ("dispatch_runs.jsonl", "dispatches.jsonl", "agent_results.jsonl"):
                cand = r / ".praxia" / name
                if cand.is_file() and cand.resolve() not in candidates:
                    candidates.append(cand.resolve())
    return [c for c in candidates if c.is_file()]


def collect_dispatch_records(
    *,
    record_id: str,
    repo_root: Path | None,
    declared_session_ids: Collection[str],
    declared_dispatch_ids: Collection[str] = (),
    declared_pairs: Collection[tuple[str, str]] = (),
    dispatch_expected_pairs: Mapping[str, tuple[str, str]] | None = None,
    explicit_files: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Collector 2: read praxia dispatch / agent result records."""
    explicit_resolved: list[Path] = []
    findings: list[dict[str, Any]] = []
    for raw_p in explicit_files:
        if not str(raw_p).strip():
            continue
        p = Path(raw_p)
        if p.is_symlink():
            findings.append(
                {
                    "code": "DISPATCH_RECORD_INVALID",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(p),
                    "message": f"Refusing symlinked dispatch file: {p}",
                }
            )
            continue
        rp = p.resolve()
        if not rp.is_file():
            findings.append(
                {
                    "code": "DISPATCH_RECORD_INVALID",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(rp),
                    "message": f"Explicit dispatch record file not found: {rp}",
                }
            )
            continue
        explicit_resolved.append(rp)

    files = _resolve_dispatch_files(repo_root, explicit_resolved)
    repo_real = os.path.realpath(repo_root) if repo_root is not None else ""
    declared_sids = {str(s) for s in declared_session_ids if str(s)}
    declared_dids = {str(d) for d in declared_dispatch_ids if str(d)}
    pair_set: set[tuple[str, str]] = {(str(s), str(a)) for s, a in declared_pairs if str(s)}
    if not pair_set:
        for s in declared_sids:
            pair_set.add((s, ""))
    did_map = dict(dispatch_expected_pairs or {})

    # Pair mint (session_id/cwd) and join (agent_id) by dispatch_id across all files.
    mint_by_did: dict[str, dict[str, str]] = {}
    join_agents: dict[str, str] = {}
    raw_records: list[dict[str, Any]] = []
    for path in files:
        if path.is_symlink():
            findings.append(
                {
                    "code": "DISPATCH_RECORD_INVALID",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(path),
                    "message": f"Refusing symlinked dispatch file: {path}",
                }
            )
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="strict").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(
                {
                    "code": "DISPATCH_RECORD_INVALID",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(path),
                    "message": f"Unreadable dispatch file {path}: {exc}",
                }
            )
            continue
        for lineno, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError as exc:
                findings.append(
                    {
                        "code": "DISPATCH_RECORD_INVALID",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(path),
                        "line": lineno,
                        "message": f"Malformed dispatch JSONL at {path}:{lineno}: {exc}",
                    }
                )
                continue
            if not isinstance(rec, dict):
                findings.append(
                    {
                        "code": "DISPATCH_RECORD_INVALID",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(path),
                        "line": lineno,
                        "message": f"Dispatch JSONL line must be object at {path}:{lineno}",
                    }
                )
                continue
            raw_records.append(rec)
            did = str(rec.get("dispatch_id") or "").strip()
            kind = str(rec.get("kind") or rec.get("event") or "").strip()
            if did and kind == "mint":
                mint_by_did[did] = {
                    "session_id": str(rec.get("session_id") or "").strip(),
                    "cwd": str(
                        rec.get("working_dir") or rec.get("cwd") or rec.get("worktree") or ""
                    ).strip(),
                    "record_id": str(rec.get("record_id") or "").strip(),
                    "role": str(rec.get("role") or "").strip(),
                    "surface": str(rec.get("surface") or "").strip(),
                }
            elif did and kind == "join" and rec.get("agent_id"):
                join_agents[did] = str(rec["agent_id"]).strip()

    sessions: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in raw_records:
        did = str(rec.get("dispatch_id") or "").strip()
        mint_info = mint_by_did.get(did, {})
        sid = str(rec.get("session_id") or mint_info.get("session_id") or "").strip()
        aid = str(rec.get("agent_id") or join_agents.get(did, "")).strip()
        cwd = str(
            rec.get("working_dir")
            or rec.get("cwd")
            or rec.get("worktree")
            or mint_info.get("cwd")
            or ""
        ).strip()
        rec_rid = str(rec.get("record_id") or mint_info.get("record_id") or "").strip()
        role = str(rec.get("role") or mint_info.get("role") or "").strip()
        surface = str(rec.get("surface") or mint_info.get("surface") or "").strip()

        cwd_real = os.path.realpath(cwd) if cwd else ""
        in_worktree = bool(
            repo_real
            and cwd_real
            and (cwd_real == repo_real or cwd_real.startswith(repo_real.rstrip(os.sep) + os.sep))
        )
        matches_record = rec_rid == record_id
        pair_declared = bool(sid) and (sid, aid) in pair_set
        did_declared = False
        if did and did in declared_dids:
            exp_did_pair = did_map.get(did)
            if exp_did_pair is not None:
                did_declared = (sid, aid) == exp_did_pair or (not sid and not aid)
            else:
                did_declared = (sid, aid) in pair_set or not sid
        matches_declared = pair_declared or did_declared
        if not (matches_record or matches_declared or in_worktree):
            continue

        if sid or aid:
            is_declared = matches_declared or (not in_worktree and not matches_record)
            sessions.setdefault(
                (sid, aid),
                {
                    "session_id": sid,
                    "agent_id": aid,
                    "dispatch_id": did,
                    "working_dir": cwd_real or cwd,
                    "surface": surface,
                    "role": role,
                    "collector": "praxia_dispatch",
                    "declared": is_declared,
                },
            )
            if (in_worktree or matches_record) and not matches_declared:
                findings.append(
                    {
                        "code": "UNDECLARED_DISPATCH_SESSION",
                        "severity": "fail",
                        "supplementary": False,
                        "session_id": sid,
                        "agent_id": aid,
                        "dispatch_id": did,
                        "working_dir": cwd_real,
                        "message": (
                            f"Undeclared praxia dispatch session {sid!r} (agent={aid!r}, dispatch={did!r}) "
                            f"in worktree {cwd_real or cwd!r}"
                        ),
                    }
                )

    return {
        "files": [str(f) for f in files],
        "sessions": list(sessions.values()),
        "findings": findings,
    }


# --------------------------------------------------------------------------- Collector 3: archived transcripts


def _extract_tool_calls_from_record(
    rec: Mapping[str, Any], payload: Mapping[str, Any]
) -> list[tuple[str, Any, str, bool]]:
    """(name, input, block id, counted) for each tool call that *rec* shows.

    A ``message`` counts as a call only in an ``assistant`` record. Claude Code also writes request
    copies of the same message (``api-request-blob``), often with other input: those are returned
    with ``counted`` False, to be scanned for access and not counted.
    """
    calls: list[tuple[str, Any, str, bool]] = []
    # Shape 1: Claude Code assistant message with content blocks
    msg = rec.get("message")
    if isinstance(msg, Mapping):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "tool_use":
                    name = str(block.get("name") or block.get("tool_name") or "").strip()
                    if name:
                        calls.append(
                            (
                                name,
                                block.get("input") or block.get("tool_input") or {},
                                str(block.get("id") or ""),
                                rec.get("type") in (None, "assistant"),
                            )
                        )
    # Shape 2: direct tool_use event / payload
    if rec.get("type") == "tool_use" or rec.get("event") == "tool_use":
        src = payload if isinstance(payload, Mapping) else rec
        name = str(src.get("name") or src.get("tool_name") or src.get("tool") or "").strip()
        if name:
            tool_input = src.get("input") or src.get("tool_input") or src.get("args") or {}
            calls.append((name, tool_input, str(src.get("tool_use_id") or ""), True))
    # Shape 3: top-level tool_name / tool_input record (only if not Shape 2)
    elif "tool_name" in rec or "tool" in rec:
        name = str(rec.get("tool_name") or rec.get("tool") or "").strip()
        if name:
            tool_input = rec.get("tool_input") or rec.get("input") or rec.get("args") or {}
            calls.append((name, tool_input, str(rec.get("tool_use_id") or ""), True))
    return calls


def _tool_results(rec: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(tool_use_id, result) for each tool result that a ``user`` record holds."""
    msg = rec.get("message")
    if rec.get("type") != "user" or not isinstance(msg, Mapping):
        return []
    blocks = msg.get("content")
    extra = rec.get("toolUseResult")
    agent_id = str(extra.get("agentId") or "") if isinstance(extra, Mapping) else ""
    out: list[tuple[str, dict[str, Any]]] = []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, Mapping) or block.get("type") != "tool_result":
            continue
        content = block.get("content")
        if isinstance(content, list):
            content = "".join(str(c.get("text") or "") for c in content if isinstance(c, Mapping))
        out.append(
            (
                str(block.get("tool_use_id") or ""),
                {
                    "is_error": bool(block.get("is_error")),
                    "text": str(content or ""),
                    "agent_id": agent_id,
                },
            )
        )
    return out


_BASH_INPUT = re.compile(r"<bash-input>(.*?)(?:</bash-input>|\Z)", re.DOTALL)


def _user_commands(rec: Mapping[str, Any]) -> list[str]:
    """The shell commands that the user ran with ``!``, as a ``user`` record holds them.

    Claude Code runs these itself: no tool call is made and no hook sees them. Only text that
    starts with the tag counts, so that a message or a summary that quotes it does not.
    """
    att = rec.get("attachment")
    if (
        rec.get("type") == "attachment"
        and isinstance(att, Mapping)
        and att.get("type") == "queued_command"
        and att.get("commandMode") == "bash"
    ):
        return [str(att.get("prompt") or "")]
    msg = rec.get("message")
    if rec.get("type") != "user" or not isinstance(msg, Mapping) or rec.get("isCompactSummary"):
        return []
    content = msg.get("content")
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [
            str(b.get("text") or "")
            for b in content
            if isinstance(b, Mapping) and b.get("type") == "text"
        ]
    else:
        return []
    out: list[str] = []
    for text in texts:
        found = _BASH_INPUT.match(text.lstrip())
        if found:
            out.append(found.group(1))
    return out


def _attached_paths(rec: Mapping[str, Any]) -> list[str]:
    """Paths of the files that an ``attachment`` record puts into the conversation.

    Hook attachments are left out: a denial message quotes the path that was denied.
    """
    att = rec.get("attachment")
    if rec.get("type") != "attachment" or not isinstance(att, Mapping):
        return []
    if str(att.get("type") or "").startswith("hook_"):
        return []
    entries = [att]
    for key in ("files", "skills", "reloadTexts"):
        listed = att.get(key)
        if isinstance(listed, list):
            entries.extend(e for e in listed if isinstance(e, Mapping))
    values = (
        e.get(k) for e in entries for k in ("filename", "path", "filePath", "displayPath", "uri")
    )
    return sorted(
        {
            unquote(urlsplit(v).path) if v.startswith("file:") else v
            for v in values
            if isinstance(v, str) and v.strip()
        }
    )


def _extract_write_target_paths(tool_input: Any) -> list[str]:
    if not isinstance(tool_input, Mapping):
        return []
    targets: list[str] = []
    for k in ("file_path", "path", "target_file", "notebook_path"):
        v = tool_input.get(k)
        if isinstance(v, str) and v.strip():
            targets.append(v.strip())
    return targets


def _path_matches_impl_paths(target: str, impl_paths: Sequence[str], worktree: Path | None) -> bool:
    if not impl_paths or not target.strip():
        return False
    norm_target = target.strip().replace("\\", "/")
    if worktree is not None:
        raw_p = Path(target.strip())
        t_real = os.path.realpath(raw_p if raw_p.is_absolute() else (worktree / raw_p))
        for raw_ip in impl_paths:
            ip = raw_ip.strip().replace("\\", "/").lstrip("./")
            if not ip:
                continue
            cand_real = os.path.realpath(worktree / ip)
            if t_real == cand_real or t_real.startswith(cand_real.rstrip(os.sep) + os.sep):
                return True
        return False

    clean_t = norm_target.lstrip("./")
    for raw_ip in impl_paths:
        ip = raw_ip.strip().replace("\\", "/").lstrip("./").rstrip("/")
        if not ip:
            continue
        if clean_t == ip or clean_t.startswith(ip + "/"):
            return True
    return False


def collect_transcript_events(
    *,
    store: ParityStore | None = None,
    transcript_paths: Sequence[Path | str] = (),
    archive_dir: Path | str | None = None,
    seal_entries: Sequence[Mapping[str, Any]] = (),
    declared_session_ids: Collection[str] = (),
    declared_pairs: Collection[tuple[str, str]] = (),
    impl_paths: Sequence[str] = (),
    worktree: Path | None = None,
) -> dict[str, Any]:
    """Collector 3: parse archived Claude Code transcripts line by line."""
    resolved_files: list[Path] = []
    seen_paths: set[str] = set()
    findings: list[dict[str, Any]] = []
    cas_expected_shas: dict[str, str] = {}

    def _add_file(
        p: Path,
        *,
        expected_sha: str = "",
        explicit: bool = False,
        symlink_root: Path | None = None,
    ) -> None:
        is_sym = _has_symlink_below(p, symlink_root) if symlink_root is not None else p.is_symlink()
        if is_sym or (explicit and p.parent.is_symlink()):
            findings.append(
                {
                    "code": "TRANSCRIPT_CORRUPT",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(p),
                    "message": f"Refusing symlinked transcript path or parent dir: {p}",
                }
            )
            return
        if not p.is_file():
            if explicit or expected_sha:
                findings.append(
                    {
                        "code": "TRANSCRIPT_MISSING_OR_CORRUPT",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(p),
                        "sha256": expected_sha or None,
                        "message": f"Transcript file missing: {p}",
                    }
                )
            return
        rp = os.path.realpath(p)
        if expected_sha:
            cas_expected_shas[rp] = expected_sha
        if rp not in seen_paths:
            seen_paths.add(rp)
            resolved_files.append(p)

    for raw_p in transcript_paths:
        if str(raw_p).strip():
            cand = Path(raw_p).expanduser()
            _add_file(
                cand if (cand.is_symlink() or cand.parent.is_symlink()) else cand.resolve(),
                explicit=True,
            )

    if archive_dir is not None and str(archive_dir).strip():
        arch_raw = Path(archive_dir).expanduser()
        if arch_raw.is_symlink():
            findings.append(
                {
                    "code": "TRANSCRIPT_CORRUPT",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(arch_raw),
                    "message": f"Refusing symlinked transcript archive_dir: {arch_raw}",
                }
            )
        else:
            arch = arch_raw.resolve()
            if arch.is_dir():
                for _slug, tf in discover_transcript_files(arch):
                    _add_file(tf, symlink_root=arch)
                for direct in sorted(arch.glob("*.jsonl")):
                    _add_file(direct, symlink_root=arch)
                for sub in sorted(arch.glob("*/subagents/*.jsonl")):
                    _add_file(sub, symlink_root=arch)

    if store is not None:
        for seal in seal_entries:
            sha = str(seal.get("transcript_sha256") or "").strip().lower()
            if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
                findings.append(
                    {
                        "code": "TRANSCRIPT_MISSING_OR_CORRUPT",
                        "severity": "fail",
                        "supplementary": False,
                        "sha256": sha,
                        "message": f"Invalid transcript_sha256 in seal entry: {sha!r}",
                    }
                )
                continue
            if sha:
                _add_file(store.blob_path(sha), expected_sha=sha, explicit=True)
        tdir = store.root / "cleanroom" / "transcripts"
        if tdir.is_dir():
            for jf in sorted(tdir.rglob("*.jsonl")):
                _add_file(jf, symlink_root=tdir)

    declared_sids = {str(s) for s in declared_session_ids if str(s)}
    pair_set: set[tuple[str, str]] = {(str(s), str(a)) for s, a in declared_pairs if str(s)}
    if not pair_set:
        for s in declared_sids:
            pair_set.add((s, ""))

    sessions: dict[tuple[str, str], dict[str, Any]] = {}
    tool_calls: list[dict[str, Any]] = []
    scan_calls: list[dict[str, Any]] = []
    user_commands: list[dict[str, Any]] = []
    seen_commands: set[str] = set()
    server: dict[tuple[str, str], dict[str, Any]] = {}
    answered: set[tuple[str, str]] = set()
    started: set[tuple[str, str]] = set()
    named_sessions: set[str] = set()
    named_agents: set[str] = set()
    spoke: set[str] = set()  # agents with a record of their own, not only a notice about them
    unknown: dict[tuple[str, str], set[str]] = {}
    results: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seen_calls: set[tuple[Any, ...]] = set()

    for tf in resolved_files:
        rp = os.path.realpath(tf)
        exp_sha = cas_expected_shas.get(rp)
        if exp_sha and store is not None:
            try:
                raw_bytes = store.get_bytes(exp_sha)
                raw_text = raw_bytes.decode("utf-8")
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                findings.append(
                    {
                        "code": "TRANSCRIPT_MISSING_OR_CORRUPT",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(tf),
                        "sha256": exp_sha,
                        "message": f"CAS transcript blob {exp_sha} failed SHA verification: {exc}",
                    }
                )
                continue
        else:
            try:
                raw_text = tf.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError) as exc:
                findings.append(
                    {
                        "code": "TRANSCRIPT_CORRUPT",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(tf),
                        "message": f"Unreadable transcript file {tf}: {exc}",
                    }
                )
                continue

        # Read every line here, so that a broken one is named and never drops the rest unsaid.
        records: list[dict[str, Any]] = []
        broken: list[int] = []
        salvaged = 0
        nonempty = 0
        # only "\n" ends a JSONL line: a JSON string may hold U+2028, which splitlines() splits
        for lineno, raw_line in enumerate(raw_text.split("\n"), start=1):
            if not raw_line.strip():
                continue
            nonempty += 1
            found, whole = read_transcript_line(raw_line)
            records.extend(found)
            if not whole:
                broken.append(lineno)
                salvaged += bool(found)
        if nonempty == 0:
            findings.append(
                {
                    "code": "TRANSCRIPT_CORRUPT",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(tf),
                    "message": f"Transcript file {tf} is empty",
                }
            )
            continue
        if broken:
            findings.append(
                _fail_finding(
                    "TRANSCRIPT_CORRUPT",
                    f"{tf}: {broken_lines_text(broken)}. A broken line may hold a tool call, so "
                    f"neither L2 nor a clean search is given. {salvaged} of them held a complete "
                    f"record beside the cut one, and it was read. {BROKEN_LINE_ADVICE}",
                    path=str(tf),
                    line=broken[0],
                    lines=broken,
                )
            )

        file_sid = ""
        file_aid = ""
        file_cwd = ""
        lines_seen: dict[str, int] = {}
        for rec in records:
            stamp = str(rec.get("timestamp") or rec.get("ts") or "") or None
            payload = rec.get("payload") or rec.get("data") or rec
            line_sha = _sha256_canonical(rec)
            lines_seen[line_sha] = lines_seen.get(line_sha, 0) + 1
            sid = str(rec.get("sessionId") or rec.get("session_id") or file_sid).strip()
            aid = str(rec.get("agentId") or rec.get("agent_id") or file_aid).strip()
            cwd = str(rec.get("cwd") or file_cwd).strip()
            if sid:
                file_sid = sid
            if aid:
                file_aid = aid
            if cwd:
                file_cwd = cwd
            eff_sid = sid or file_sid
            eff_aid = aid or file_aid
            is_decl = bool(eff_sid) and (
                (eff_sid, eff_aid) in pair_set or (not pair_set and eff_sid in declared_sids)
            )
            if eff_sid:
                sessions.setdefault(
                    (eff_sid, eff_aid),
                    {
                        "session_id": eff_sid,
                        "agent_id": eff_aid,
                        "working_dir": cwd or file_cwd,
                        "transcript": str(tf),
                        "collector": "transcript",
                        "declared": is_decl if (declared_sids or pair_set) else False,
                    },
                )
            for part, (kind, name) in enumerate(unknown_types(rec)):
                unknown.setdefault((kind, name), set()).add(f"{line_sha}/{part}")
            where_from = {
                "session_id": eff_sid,
                "agent_id": eff_aid,
                "cwd": cwd or file_cwd,
                "timestamp": stamp,
                "transcript": str(tf),
            }
            for call in server_calls(rec):
                server.setdefault((eff_sid, call["id"] or line_sha), {**where_from, **call})
            answered.update((eff_sid, i) for i in server_result_ids(rec) if i)
            if rec.get("type") == "call-started" and rec.get("toolUseId"):
                started.add((eff_sid, str(rec["toolUseId"])))
            if rec.get("type") == "derived-from":
                named_sessions.update(
                    str(e["id"])
                    for e in rec.get("sessions") or []
                    if isinstance(e, Mapping) and e.get("id")
                )
            elif rec.get("type") == "fork-context-ref" and rec.get("parentSessionId"):
                named_sessions.add(str(rec["parentSessionId"]))
            elif rec.get("type") == "started" and rec.get("agentId"):
                named_agents.add(str(rec["agentId"]))
            if eff_aid and rec.get("type") not in ("started", "launched", "result"):
                spoke.add(eff_aid)
            for command in _user_commands(rec):
                if line_sha in seen_commands:
                    continue
                user_commands.append(
                    {
                        "session_id": eff_sid,
                        "agent_id": eff_aid,
                        "cwd": cwd or file_cwd,
                        "timestamp": stamp,
                        "transcript": str(tf),
                        "tool_name": "Bash",
                        "tool_input": {"command": command},
                        "tool_use_id": "",
                    }
                )
            seen_commands.add(line_sha)
            for tid, result in _tool_results(rec):
                results.setdefault((eff_sid, tid), []).append(result)
            where = {
                "session_id": eff_sid,
                "agent_id": eff_aid,
                "cwd": cwd or file_cwd,
                "timestamp": stamp,
                "transcript": str(tf),
            }
            for attached in _attached_paths(rec):
                scan_calls.append(
                    {
                        **where,
                        "tool_name": "Read",
                        "tool_input": {"file_path": attached},
                        "tool_use_id": "",
                        "attached": True,
                    }
                )
            for call_index, (tool_name, tool_input, block_id, counted) in enumerate(
                _extract_tool_calls_from_record(rec, payload)
            ):
                call = {
                    **where,
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "tool_use_id": block_id,
                    "digest": _argument_digest(tool_name, tool_input),
                }
                # one call per block id; without an id, per line, so a copied file adds nothing
                call_key = (
                    (eff_sid, block_id)
                    if block_id
                    else (eff_sid, eff_aid, line_sha, lines_seen[line_sha], call_index)
                )
                if not counted or call_key in seen_calls:
                    scan_calls.append(call)
                else:
                    seen_calls.add(call_key)
                    tool_calls.append(call)
                if (
                    not is_decl
                    and tool_name in _WRITE_TOOL_NAMES
                    and any(
                        _path_matches_impl_paths(tp, impl_paths, worktree)
                        for tp in _extract_write_target_paths(tool_input)
                    )
                ):
                    findings.append(
                        {
                            "code": "UNDECLARED_TRANSCRIPT_EDITOR",
                            "severity": "fail",
                            "supplementary": False,
                            "session_id": eff_sid,
                            "agent_id": eff_aid,
                            "tool": tool_name,
                            "transcript": str(tf),
                            "message": (
                                f"Undeclared transcript session {eff_sid!r} (agent={eff_aid!r}) edited "
                                f"declared implementation path via {tool_name} in {tf}"
                            ),
                        }
                    )

    # a block that only a request copy holds still shows a call: count it, once per id
    # except a copy that compaction numbered again: it repeats a counted call and has no result
    recorded = {(c["session_id"], c["tool_name"], c["digest"]) for c in tool_calls}
    copies_only: list[dict[str, Any]] = []
    for call in scan_calls:
        key = (call["session_id"], call["tool_use_id"])
        renumbered = (
            call["tool_use_id"].startswith("earliercard_")
            and key not in results
            and (call["session_id"], call["tool_name"], call["digest"]) in recorded
        )
        if call["tool_use_id"] and key not in seen_calls and not renumbered:
            seen_calls.add(key)
            tool_calls.append(call)
        else:
            copies_only.append(call)
    scan_calls = copies_only
    for call in tool_calls:
        found = results.get((call["session_id"], call["tool_use_id"]), [])
        # two different results for one call say nothing about it
        agreed = bool(found) and all(r == found[0] for r in found)
        call["result"] = found[0] if call["tool_use_id"] and agreed else None
    counted_inputs = {(c["session_id"], c["tool_name"], c["digest"]) for c in tool_calls}
    scan_calls = [
        c
        for c in scan_calls
        if c.get("attached") or (c["session_id"], c["tool_name"], c["digest"]) not in counted_inputs
    ]

    for (kind, name), places in sorted(unknown.items()):
        findings.append(
            _fail_finding(
                "UNKNOWN_TRANSCRIPT_TYPE",
                f"{len(places)} {kind}(s) of type {name!r} are not understood by this reader, so "
                "what they hold was not searched. A newer bathos may read them.",
                type_kind=kind,
                type_name=name,
                count=len(places),
            )
        )
    own_files = {s for s, a in sessions if not a}  # a fork does not stand for its parent
    for sid in sorted(named_sessions - own_files):
        findings.append(
            _fail_finding(
                "TRANSCRIPT_NOT_COLLECTED",
                f"A transcript says it took its context from session {sid!r}, whose transcript "
                "was not collected.",
                session_id=sid,
            )
        )
    for aid in sorted(named_agents - spoke):
        findings.append(
            _fail_finding(
                "SUBAGENT_TRANSCRIPT_NOT_COLLECTED",
                f"A transcript says subagent {aid!r} started, and its transcript was not collected.",
                agent_id=aid,
            )
        )
    shown = seen_calls | set(server)
    return {
        "server_calls": list(server.values()),
        "user_commands": user_commands,
        "orphan_results": sorted(
            k for k in {*results, *started, *answered} if k[1] and k not in shown
        ),
        "transcripts": [str(f) for f in resolved_files],
        "sessions": list(sessions.values()),
        "tool_calls": tool_calls,
        "scan_calls": scan_calls,
        "findings": findings,
    }


# --------------------------------------------------------------------------- Derived read log


def derive_read_log(
    tool_calls: Sequence[Mapping[str, Any]],
    *,
    policy: PathUrlPolicy | None = None,
    policies_by_session: Mapping[str, PathUrlPolicy | None] | None = None,
    default_cwd: str = "",
    allow_missing_policy: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Scan collected transcript tool calls against the WP24 deny policy.

    Evaluates in ``enforce`` mode so any path, URL, or web identifying-string match
    surfaces as an upstream access finding. Fails closed when policy is unavailable
    and ``allow_missing_policy`` is ``False``.
    """
    entries: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    missing_policy_sessions: set[str] = set()

    for call in tool_calls:
        sid = str(call.get("session_id") or "")
        aid = str(call.get("agent_id") or "")
        cwd = str(call.get("cwd") or default_cwd or "")
        tname = str(call.get("tool_name") or "")
        tinput = call.get("tool_input")

        sess_policy = (
            policies_by_session.get(sid, policy) if policies_by_session is not None else policy
        )
        if sess_policy is None:
            if not allow_missing_policy and sid not in missing_policy_sessions:
                missing_policy_sessions.add(sid)
                findings.append(
                    {
                        "code": "POLICY_UNAVAILABLE",
                        "severity": "fail",
                        "supplementary": False,
                        "session_id": sid,
                        "message": f"Deny policy unavailable to scan transcript tool calls for session {sid!r}",
                    }
                )
            continue

        enforce_policy = PathUrlPolicy(
            denied_paths=sess_policy.denied_paths,
            denied_urls=sess_policy.denied_urls,
            identifying_strings=sess_policy.identifying_strings,
            write_denied_paths=sess_policy.write_denied_paths,
            mode="enforce",
            policy_sha256=sess_policy.policy_sha256,
            record_id=sess_policy.record_id,
        )
        decision = evaluate_policy(
            {
                "session_id": sid,
                "agent_id": aid or None,
                "tool_name": tname,
                "tool_input": tinput,
                "cwd": cwd or str(Path(str(call.get("transcript") or ".")).resolve().parent),
            },
            enforce_policy,
            cwd=cwd or None,
        )
        upstream_access = not decision.allowed
        if call.get("attached"):
            if upstream_access:
                findings.append(
                    _fail_finding(
                        "UPSTREAM_ATTACHED_IN_TRANSCRIPT",
                        f"Transcript for session {sid!r} holds an attached file that the policy "
                        f"denies: {decision.reason or decision.matched_rule}",
                        session_id=sid,
                        agent_id=aid,
                        matched_rule=decision.matched_rule,
                    )
                )
            continue
        row = {
            "session_id": sid,
            "agent_id": aid,
            "tool": tname,
            "decision": decision.decision,
            "upstream_access": upstream_access,
            "matched_rule": decision.matched_rule,
            "reason": decision.reason,
            "argument_digest": decision.argument_digest,
            "identifying_matches": list(decision.identifying_matches),
        }
        entries.append(row)
        if upstream_access:
            findings.append(
                {
                    "code": "UPSTREAM_ACCESS_IN_TRANSCRIPT",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "agent_id": aid,
                    "tool": tname,
                    "matched_rule": decision.matched_rule,
                    "message": (
                        f"Transcript for session {sid!r} (agent={aid!r}) accessed upstream via {tname}: "
                        f"{decision.reason or decision.matched_rule}"
                    ),
                }
            )
    return entries, findings


# --------------------------------------------------------------------------- Spec leak scan (deterministic, A24)


def _tokenize_plain(text: str) -> list[str]:
    return [m.group(0) for m in _WORD_OR_OP_RE.finditer(text)]


def _collect_upstream_corpus(
    upstream_root: Path | None,
    upstream_files: Sequence[str],
    upstream_identifiers: Sequence[str],
) -> tuple[set[str], set[str], set[tuple[str, ...]], set[str]]:
    basenames: set[str] = set()
    rel_paths: set[str] = set()
    identifiers: set[str] = {
        str(i).strip() for i in upstream_identifiers if len(str(i).strip()) >= 3
    }
    ngrams: set[tuple[str, ...]] = set()

    for uf in upstream_files:
        s = str(uf).strip()
        if s:
            rel_paths.add(s)
            basenames.add(Path(s).name)

    if upstream_root is not None and upstream_root.is_dir():
        for root, dirs, files in os.walk(upstream_root):
            dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__", ".venv"})
            for fname in sorted(files):
                fpath = Path(root) / fname
                rel = str(fpath.relative_to(upstream_root))
                rel_paths.add(rel)
                basenames.add(fname)
                if fpath.suffix in _SOURCE_EXTENSIONS:
                    try:
                        src = fpath.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    toks = _tokenize_plain(src)
                    for i in range(max(0, len(toks) - 4)):
                        ngrams.add(tuple(toks[i : i + 5]))
                    if fpath.suffix == ".py":
                        try:
                            tree = ast.parse(src)
                        except SyntaxError:
                            tree = None
                        if tree is not None:
                            for node in ast.walk(tree):
                                if (
                                    isinstance(
                                        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                                    )
                                    and len(node.name) >= 4
                                ):
                                    identifiers.add(node.name)
    return basenames, rel_paths, ngrams, identifiers


def _scan_text_block(
    *,
    text: str,
    source_kind: str,
    location: str,
    basenames: set[str],
    rel_paths: set[str],
    identifiers: set[str],
    upstream_ngrams: set[tuple[str, ...]],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if not text.strip():
        return hits

    for m in _FILE_LINE_RE.finditer(text):
        hits.append(
            {
                "source_kind": source_kind,
                "location": location,
                "rule": "file_line_ref",
                "matched_term": m.group(0),
                "excerpt": text[:160],
            }
        )
    for m in _GITHUB_BLOB_RE.finditer(text):
        hits.append(
            {
                "source_kind": source_kind,
                "location": location,
                "rule": "github_blob_ref",
                "matched_term": m.group(0),
                "excerpt": text[:160],
            }
        )
    for rp in sorted(rel_paths):
        if len(rp) >= 5 and rp in text:
            hits.append(
                {
                    "source_kind": source_kind,
                    "location": location,
                    "rule": "upstream_filename",
                    "matched_term": rp,
                    "excerpt": text[:160],
                }
            )
    for bn in sorted(basenames):
        if (
            "." in bn
            and len(bn) >= 5
            and re.search(rf"(?<![A-Za-z0-9_]){re.escape(bn)}(?![A-Za-z0-9_])", text)
        ):
            hits.append(
                {
                    "source_kind": source_kind,
                    "location": location,
                    "rule": "upstream_filename",
                    "matched_term": bn,
                    "excerpt": text[:160],
                }
            )

    # Code expressions in spec / discrepancy says values
    for m in _BACKTICK_CODE_RE.finditer(text):
        inner = m.group(1).strip()
        if (
            _CODE_CALL_RE.search(inner)
            or _CODE_ATTR_RE.search(inner)
            or _CODE_KEYWORD_RE.search(inner)
            or "=" in inner
        ):
            hits.append(
                {
                    "source_kind": source_kind,
                    "location": location,
                    "rule": "code_expression",
                    "matched_term": inner,
                    "excerpt": text[:160],
                }
            )
    for m in _CODE_CALL_RE.finditer(text):
        hits.append(
            {
                "source_kind": source_kind,
                "location": location,
                "rule": "code_expression",
                "matched_term": m.group(0),
                "excerpt": text[:160],
            }
        )
    for m in _CODE_KEYWORD_RE.finditer(text):
        hits.append(
            {
                "source_kind": source_kind,
                "location": location,
                "rule": "code_expression",
                "matched_term": m.group(0),
                "excerpt": text[:160],
            }
        )
    for ident in sorted(identifiers):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(ident)}(?![A-Za-z0-9_])", text):
            hits.append(
                {
                    "source_kind": source_kind,
                    "location": location,
                    "rule": "upstream_identifier",
                    "matched_term": ident,
                    "excerpt": text[:160],
                }
            )
    if upstream_ngrams:
        toks = _tokenize_plain(text)
        for i in range(max(0, len(toks) - 4)):
            gram = tuple(toks[i : i + 5])
            if gram in upstream_ngrams:
                hits.append(
                    {
                        "source_kind": source_kind,
                        "location": location,
                        "rule": "token_ngram_overlap",
                        "matched_term": " ".join(gram),
                        "excerpt": text[:160],
                    }
                )
    return hits


def scan_spec_leaks(
    *,
    spec_text: str = "",
    discrepancy_doc: Mapping[str, Any] | None = None,
    upstream_root: Path | str | None = None,
    upstream_files: Sequence[str] = (),
    upstream_identifiers: Sequence[str] = (),
    adjudications: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Deterministic spec & redacted-discrepancy leak scan (WP25, A24).

    Safe to call before ``spec_sha256`` is fixed. Produces a fixed, canonically sorted
    ``flags[]`` list with deterministic ``flag_id = "<scan_output_sha256>:<ordinal>"``.
    """
    up_root = Path(upstream_root).resolve() if upstream_root else None
    basenames, rel_paths, up_ngrams, id_set = _collect_upstream_corpus(
        up_root, upstream_files, upstream_identifiers
    )

    raw_hits: list[dict[str, Any]] = []
    if spec_text:
        line_rules_seen: set[tuple[str, str]] = set()
        for lineno, line in enumerate(spec_text.splitlines(), start=1):
            lhits = _scan_text_block(
                text=line,
                source_kind="spec",
                location=f"spec:L{lineno}",
                basenames=basenames,
                rel_paths=rel_paths,
                identifiers=id_set,
                upstream_ngrams=up_ngrams,
            )
            for h in lhits:
                line_rules_seen.add((h["rule"], h["matched_term"]))
            raw_hits.extend(lhits)
        # Scan fenced code blocks & normalized multi-line spec text for cross-line n-gram / block leaks.
        for bidx, bm in enumerate(_FENCED_BLOCK_RE.finditer(spec_text), start=1):
            bhits = _scan_text_block(
                text=bm.group(1),
                source_kind="spec_block",
                location=f"spec:block:{bidx}",
                basenames=basenames,
                rel_paths=rel_paths,
                identifiers=id_set,
                upstream_ngrams=up_ngrams,
            )
            for h in bhits:
                if (h["rule"], h["matched_term"]) not in line_rules_seen:
                    raw_hits.append(h)
        normalized_spec = " ".join(spec_text.splitlines())
        full_hits = _scan_text_block(
            text=normalized_spec,
            source_kind="spec_full",
            location="spec:full",
            basenames=basenames,
            rel_paths=rel_paths,
            identifiers=id_set,
            upstream_ngrams=up_ngrams,
        )
        for h in full_hits:
            if (h["rule"], h["matched_term"]) not in line_rules_seen:
                raw_hits.append(h)

    if isinstance(discrepancy_doc, Mapping):
        for idx, entry in enumerate(discrepancy_doc.get("discrepancy") or ()):
            if not isinstance(entry, Mapping):
                continue
            did = str(entry.get("id") or f"index:{idx}")
            for field_name in ("topic", "reason"):
                val = entry.get(field_name)
                if isinstance(val, str) and val.strip():
                    raw_hits.extend(
                        _scan_text_block(
                            text=val,
                            source_kind="discrepancy",
                            location=f"{did}.{field_name}",
                            basenames=basenames,
                            rel_paths=rel_paths,
                            identifiers=id_set,
                            upstream_ngrams=up_ngrams,
                        )
                    )
            for lidx, loc in enumerate(entry.get("locations") or ()):
                if not isinstance(loc, Mapping):
                    continue
                for loc_field, skind in (
                    ("says", "discrepancy_says"),
                    ("quote", "discrepancy_says"),
                    ("at", "discrepancy_at"),
                    ("locator", "discrepancy_at"),
                ):
                    lval = loc.get(loc_field)
                    if isinstance(lval, str) and lval.strip():
                        raw_hits.extend(
                            _scan_text_block(
                                text=lval,
                                source_kind=skind,
                                location=f"{did}.locations[{lidx}].{loc_field}",
                                basenames=basenames,
                                rel_paths=rel_paths,
                                identifiers=id_set,
                                upstream_ngrams=up_ngrams,
                            )
                        )

            def _scan_nested_text(root_val: Any, root_loc: str, skind: str) -> None:
                stack: list[tuple[str, Any]] = [(root_loc, root_val)]
                while stack:
                    loc_path, cur = stack.pop()
                    if isinstance(cur, str) and cur.strip():
                        raw_hits.extend(
                            _scan_text_block(
                                text=cur,
                                source_kind=skind,
                                location=loc_path,
                                basenames=basenames,
                                rel_paths=rel_paths,
                                identifiers=id_set,
                                upstream_ngrams=up_ngrams,
                            )
                        )
                    elif isinstance(cur, Mapping):
                        for ck, cv in cur.items():
                            stack.append((f"{loc_path}.{ck}", cv))
                    elif isinstance(cur, list):
                        for ci, cv in enumerate(cur):
                            stack.append((f"{loc_path}[{ci}]", cv))

            for extra_key, skind in (
                ("predicted_cells", "discrepancy_predicted_cells"),
                ("setting", "discrepancy_setting"),
            ):
                extra_val = entry.get(extra_key)
                if extra_val is not None:
                    _scan_nested_text(extra_val, f"{did}.{extra_key}", skind)
        raw_attrs = discrepancy_doc.get("attribution")
        if isinstance(raw_attrs, list):
            for aidx, attr in enumerate(raw_attrs):
                stack = [(f"attribution[{aidx}]", attr)]
                while stack:
                    loc_path, cur = stack.pop()
                    if isinstance(cur, str) and cur.strip():
                        raw_hits.extend(
                            _scan_text_block(
                                text=cur,
                                source_kind="discrepancy_attribution",
                                location=loc_path,
                                basenames=basenames,
                                rel_paths=rel_paths,
                                identifiers=id_set,
                                upstream_ngrams=up_ngrams,
                            )
                        )
                    elif isinstance(cur, Mapping):
                        for ck, cv in cur.items():
                            stack.append((f"{loc_path}.{ck}", cv))
                    elif isinstance(cur, list):
                        for ci, cv in enumerate(cur):
                            stack.append((f"{loc_path}[{ci}]", cv))

    # Deduplicate and sort deterministically (A24)
    deduped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for h in raw_hits:
        key = (h["source_kind"], h["location"], h["rule"], h["matched_term"])
        deduped.setdefault(key, h)
    sorted_hits = [deduped[k] for k in sorted(deduped)]

    spec_sha = hashlib.sha256(spec_text.encode("utf-8")).hexdigest() if spec_text else ""
    disc_sha = _sha256_canonical(discrepancy_doc) if discrepancy_doc is not None else ""
    scan_output_sha = _sha256_canonical(
        {
            "schema_version": CLEANROOM_SPEC_SCAN_SCHEMA_VERSION,
            "spec_sha256": spec_sha,
            "discrepancy_sha256": disc_sha,
            "hits": sorted_hits,
        }
    )

    adjudicated_ids: dict[str, str] = {}
    for adj in adjudications:
        if not isinstance(adj, Mapping) or not _is_valid_person_judgement(adj):
            continue
        jid = str(adj.get("id") or adj.get("judgement_id") or "judgement")
        subj = str(adj.get("subject") or "").strip()
        if subj:
            adjudicated_ids[subj] = jid
            if subj.startswith("spec_flag:"):
                adjudicated_ids[subj[len("spec_flag:") :]] = jid
        for fid in adj.get("flag_ids") or ():
            adjudicated_ids[str(fid)] = jid

    flags: list[dict[str, Any]] = []
    for ordinal, hit in enumerate(sorted_hits):
        fid = f"{scan_output_sha}:{ordinal}"
        jid = adjudicated_ids.get(fid)
        flags.append(
            {
                "flag_id": fid,
                "ordinal": ordinal,
                **hit,
                "adjudicated": jid is not None,
                "judgement_id": jid,
            }
        )

    unadjudicated_count = sum(1 for f in flags if not f["adjudicated"])
    return {
        "schema_version": CLEANROOM_SPEC_SCAN_SCHEMA_VERSION,
        "scan_output_sha256": scan_output_sha,
        "spec_sha256": spec_sha,
        "discrepancy_sha256": disc_sha,
        "clean": unadjudicated_count == 0,
        "flag_count": len(flags),
        "unadjudicated_count": unadjudicated_count,
        "flags": flags,
    }


# --------------------------------------------------------------------------- Supplementary similarity scan


def _normalize_python_tokens(src: str) -> list[str]:
    """Tokenize Python source stripping comments & docstrings, normalizing identifiers."""
    tokens: list[str] = []
    try:
        tok_gen = tokenize.generate_tokens(io.StringIO(src).readline)
        prev_type = tokenize.INDENT
        for tok_type, tok_str, _s, _e, _line in tok_gen:
            if tok_type in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
            ):
                continue
            if tok_type == tokenize.STRING and prev_type in (
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.NEWLINE,
                tokenize.ENCODING,
            ):
                prev_type = tok_type
                continue
            if tok_type == tokenize.NAME:
                tokens.append(tok_str if tok_str in _PY_KEYWORDS else "ID")
            elif tok_type == tokenize.NUMBER:
                tokens.append("NUM")
            elif tok_type == tokenize.STRING:
                tokens.append("STR")
            else:
                tokens.append(tok_str)
            prev_type = tok_type
    except (tokenize.TokenError, IndentationError, SyntaxError):
        tokens = [
            ("ID" if t[0].isalpha() and t not in _PY_KEYWORDS else t) for t in _tokenize_plain(src)
        ]
    return tokens


def _ast_function_shapes(src: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return ``(func_name, normalized_ast_node_sequence)`` for Python functions/methods."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, IndentationError, ValueError):
        return []
    shapes: list[tuple[str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            seq: list[str] = []
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant):
                    seq.append(f"Const:{type(sub.value).__name__}")
                elif isinstance(sub, ast.BinOp):
                    seq.append(f"BinOp:{type(sub.op).__name__}")
                elif isinstance(sub, ast.Compare):
                    seq.append("Compare:" + ",".join(type(o).__name__ for o in sub.ops))
                else:
                    seq.append(type(sub).__name__)
            if len(seq) >= 6:
                shapes.append((node.name, tuple(seq)))
    return shapes


def _jaccard_ngrams(a: Sequence[str], b: Sequence[str], n: int = 5) -> float:
    if len(a) < n or len(b) < n:
        return 0.0
    sa = {tuple(a[i : i + n]) for i in range(len(a) - n + 1)}
    sb = {tuple(b[i : i + n]) for i in range(len(b) - n + 1)}
    union = sa | sb
    return (len(sa & sb) / len(union)) if union else 0.0


def scan_implementation_similarity(
    *,
    impl_root: Path | str,
    impl_paths: Sequence[str],
    upstream_root: Path | str,
    token_threshold: float = 0.35,
    ast_threshold: float = 0.80,
) -> dict[str, Any]:
    """Supplementary token n-gram + AST-shape similarity scan (WP25 item 4)."""
    imp_dir = Path(impl_root).resolve()
    up_dir = Path(upstream_root).resolve()
    if not imp_dir.is_dir() or not up_dir.is_dir():
        return {"ran": False, "flags": [], "supplementary": True}

    def _safe_rel(p: Path, root: Path) -> str:
        try:
            return str(p.relative_to(root))
        except ValueError:
            return str(p)

    def _collect_source_files(base: Path, rel_roots: Sequence[str] | None) -> list[Path]:
        found: list[Path] = []
        base_real = Path(os.path.realpath(base))
        targets = [base / r for r in rel_roots] if rel_roots else [base]
        for t in targets:
            if t.is_symlink():
                continue
            rt = Path(os.path.realpath(t))
            if not rt.is_relative_to(base_real):
                continue
            if rt.is_file() and rt.suffix in _SOURCE_EXTENSIONS:
                found.append(rt)
            elif rt.is_dir():
                for root, dirs, files in os.walk(rt, followlinks=False):
                    dirs[:] = sorted(
                        d
                        for d in dirs
                        if d not in {".git", "__pycache__", ".venv"}
                        and not (Path(root) / d).is_symlink()
                    )
                    for f in sorted(files):
                        fp = Path(root) / f
                        if not fp.is_symlink() and fp.suffix in _SOURCE_EXTENSIONS:
                            found.append(fp)
        return sorted(set(found))

    def _read_bounded_source(p: Path) -> str | None:
        try:
            if p.stat().st_size > _MAX_SIM_FILE_BYTES:
                return None
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    impl_files = _collect_source_files(imp_dir, impl_paths or None)
    up_files = _collect_source_files(up_dir, None)

    up_data: list[tuple[str, list[str], list[tuple[str, tuple[str, ...]]]]] = []
    for uf in up_files:
        src = _read_bounded_source(uf)
        if src is None:
            continue
        toks = _normalize_python_tokens(src) if uf.suffix == ".py" else _tokenize_plain(src)
        shapes = _ast_function_shapes(src) if uf.suffix == ".py" else []
        up_data.append((_safe_rel(uf, up_dir), toks, shapes))

    flags: list[dict[str, Any]] = []
    for inf in impl_files:
        src = _read_bounded_source(inf)
        if src is None:
            continue
        rel_impl = _safe_rel(inf, imp_dir)
        toks = _normalize_python_tokens(src) if inf.suffix == ".py" else _tokenize_plain(src)
        shapes = _ast_function_shapes(src) if inf.suffix == ".py" else []

        for rel_up, up_toks, up_shapes in up_data:
            tok_sim = _jaccard_ngrams(toks, up_toks, n=5)
            ast_match: tuple[str, str, float] | None = None
            for fn_a, sh_a in shapes:
                for fn_b, sh_b in up_shapes:
                    # Exact or near-exact normalized AST shape similarity (Jaccard over 3-grams of AST nodes)
                    s_sim = 1.0 if sh_a == sh_b else _jaccard_ngrams(sh_a, sh_b, n=3)
                    if s_sim >= ast_threshold and (ast_match is None or s_sim > ast_match[2]):
                        ast_match = (fn_a, fn_b, s_sim)
            if tok_sim >= token_threshold or ast_match is not None:
                flags.append(
                    {
                        "code": "SIMILARITY_MATCH",
                        "severity": "advisory",
                        "supplementary": True,
                        "impl_file": rel_impl,
                        "upstream_file": rel_up,
                        "token_ngram_similarity": round(tok_sim, 4),
                        "ast_similarity": round(ast_match[2], 4) if ast_match else 0.0,
                        "impl_function": ast_match[0] if ast_match else None,
                        "upstream_function": ast_match[1] if ast_match else None,
                        "message": (
                            f"Supplementary similarity flag: {rel_impl} vs upstream {rel_up} "
                            f"(token={tok_sim:.2f}, ast={ast_match[2] if ast_match else 0.0:.2f})"
                        ),
                    }
                )

    flags.sort(key=lambda f: (str(f["impl_file"]), str(f["upstream_file"])))
    return {
        "ran": True,
        "supplementary": True,
        "flag_count": len(flags),
        "flags": flags,
    }


# --------------------------------------------------------------------------- Evidence completeness


def _declared_spec_chain(declaration: Mapping[str, Any] | None) -> list[str]:
    """``provenance.spec_sha256`` as a list; a single string is a chain of one."""
    if not isinstance(declaration, Mapping):
        return []
    from bathos.parity.provenance import extract_spec_sha256_chain

    prov = declaration.get("provenance")
    if isinstance(prov, Mapping) and isinstance(prov.get("spec_sha256"), str):
        return [prov["spec_sha256"]]
    return extract_spec_sha256_chain(declaration)


def _readable_session_entries(store: ParityStore, record_id: str) -> list[Any]:
    """The record's session entries, without those whose payload is not a JSON object."""
    if not (store.root / "ledger").is_dir():
        return []
    # imported here: the ledger loads pyarrow, which this module must not load on import
    from bathos.parity.cleanroom_session import session_entries

    entries = []
    for e in session_entries(store, record_id):
        try:
            if isinstance(json.loads(e.payload), dict):
                entries.append(e)
        except ValueError:
            continue
    return entries


def _fail_finding(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "code": code,
        "severity": "fail",
        "supplementary": False,
        **extra,
        "message": message,
    }


def _norm_rel(path: Any) -> str:
    out = str(path).strip().replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out.rstrip("/")


def _declared_policy_shas(store: ParityStore, record_id: str) -> set[str]:
    """``provenance.deny_policy_sha256`` of every declaration version of the record."""
    if not (store.root / "ledger").is_dir():
        return set()
    import tomllib

    from bathos.parity.ledger import KIND_DECLARATION, read_entries

    shas: set[str] = set()
    for e in read_entries(store.root):
        if e.record_id != record_id or e.kind != KIND_DECLARATION:
            continue
        try:
            doc = tomllib.loads(store.get_bytes(e.declaration_sha256).decode("utf-8"))
        except (OSError, ValueError):
            continue
        prov = doc.get("provenance")
        if isinstance(prov, Mapping):
            sha = str(prov.get("deny_policy_sha256") or "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", sha):
                shas.add(sha)
    return shas


def _segment_windows(
    store: ParityStore, record_id: str
) -> tuple[dict[str, list[tuple[int, int]]], list[dict[str, Any]], dict[str, set[str]]]:
    """Per implementer session, the deny log byte range of each sealed segment.

    Also returns the findings for segments whose range is not known, and per session the L2
    reasons they give.
    """
    opens: dict[tuple[str, int], tuple[str, Any]] = {}
    seals: dict[tuple[str, int], Any] = {}
    for e in _readable_session_entries(store, record_id):
        p = json.loads(e.payload)
        if p.get("role") != "implementer" or p.get("evidence_only"):
            continue
        key = (str(p.get("session_key")), int(p.get("segment", 0)))
        if p.get("event") == "open":
            opens.setdefault(key, (str(p.get("session_id") or ""), p.get("deny_log_position")))
        elif p.get("event") == "seal":
            seals.setdefault(key, p.get("deny_log_position"))
    windows: dict[str, list[tuple[int, int]]] = {}
    findings: list[dict[str, Any]] = []
    reasons: dict[str, set[str]] = {}

    def _lost(sid: str, segment: int, code: str, reason: str, message: str) -> None:
        reasons.setdefault(sid, set()).add(reason)
        findings.append(_fail_finding(code, message, session_id=sid, segment=segment))

    for key, (sid, start) in opens.items():
        if key not in seals:
            continue
        end = seals[key]
        if not isinstance(start, Mapping) or not isinstance(end, Mapping):
            _lost(
                sid,
                key[1],
                "LOG_POSITION_NOT_RECORDED",
                "no_log_position",
                f"Segment {key[1]} of session {sid!r} records no deny log position, so the "
                "decisions between its open and seal are not known.",
            )
            continue
        try:
            holds = deny_log_position_holds(store, start) and deny_log_position_holds(store, end)
        except CleanroomDenyLogError:
            holds = False
        if not holds:
            _lost(
                sid,
                key[1],
                "DENY_LOG_CHANGED",
                "deny_log_changed",
                f"The deny log no longer starts with what it held at the open or seal of "
                f"segment {key[1]} of session {sid!r}.",
            )
            continue
        windows.setdefault(sid, []).append((int(start["bytes"]), int(end["bytes"])))
    return windows, findings, reasons


def _argument_digest(tool: str, tool_input: Any) -> str:
    """The digest the hook logs for a call."""
    return evaluate_policy(
        {"tool_name": tool, "tool_input": tool_input}, PathUrlPolicy(mode="off")
    ).argument_digest


def _transcript_gap_findings(
    *,
    sessions: Sequence[Mapping[str, Any]],
    declared_sids: Collection[str],
    declared_pairs: Collection[tuple[str, str]],
    tool_calls: Sequence[Mapping[str, Any]],
    orphan_results: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """What the collected transcripts show is missing from them: every tool call, the call of
    every tool result, and the transcript of every subagent."""
    findings: list[dict[str, Any]] = []
    for sid, tool_id in orphan_results:
        findings.append(
            _fail_finding(
                "RESULT_WITHOUT_CALL",
                f"A transcript of session {sid!r} shows that call {tool_id} started or returned "
                "and does not hold the call, so it is not whole.",
                session_id=sid,
                tool_use_id=tool_id,
            )
        )
    with_transcript = {
        str(s["session_id"])
        for s in sessions
        if "transcript" in s["collectors"] and s["session_id"] in declared_sids
    }
    for sid in sorted(with_transcript):
        calls = [c for c in tool_calls if c["session_id"] == sid]
        if not calls:
            findings.append(
                _fail_finding(
                    "NO_TOOL_CALLS",
                    f"The collected transcript of implementer session {sid!r} holds no tool "
                    "call, so it cannot show what the implementer read.",
                    session_id=sid,
                )
            )
        # a call that was denied, rejected or failed started no subagent
        spawns = [
            c
            for c in calls
            if c["tool_name"] in SPAWN_TOOLS
            and not spawn_failed(c)
            and not (c["decision"] is None and never_ran(c))
            and not (
                c["decision"] is not None
                and any(e.get("decision") == "deny" for e in c["decision"]["entries"])
            )
        ]
        # a result names its subagent: that transcript, not any other, must be there
        ids = [str((c["result"] or {}).get("agent_id") or "") for c in spawns]
        named = {i for i in ids if i}
        collected = {
            str(s["agent_id"])
            for s in sessions
            if s["session_id"] == sid and s["agent_id"] and "transcript" in s["collectors"]
        }
        own = {a for s, a in declared_pairs if s == sid}
        spare = collected - own - named
        unnamed = sum(1 for i in ids if not i)
        missing = sorted(named - collected)
        if missing or unnamed > len(spare):
            which = f" Missing by id: {', '.join(missing)}." if missing else ""
            findings.append(
                _fail_finding(
                    "SUBAGENT_TRANSCRIPT_NOT_COLLECTED",
                    f"Session {sid!r} started {len(spawns)} subagent(s) and not every one of their "
                    f"transcripts was collected; pass each one with --transcript.{which}",
                    session_id=sid,
                )
            )
    return findings


def _session_evidence_findings(
    store: ParityStore,
    *,
    record_id: str,
    sessions: Sequence[Mapping[str, Any]],
    declared_sids: Collection[str],
    listed: Sequence[str],
) -> list[dict[str, Any]]:
    """Every session the declaration lists needs an open, and every implementer session a sealed
    segment and a collected transcript."""
    from bathos.parity.cleanroom_session import implementer_chain_findings

    entries = _readable_session_entries(store, record_id)
    findings: list[dict[str, Any]] = []
    opened: set[str] = set()
    sealed: set[tuple[str, int]] = set()
    opens: list[dict[str, Any]] = []
    for e in entries:
        p = json.loads(e.payload)
        if p.get("role") != "implementer":
            continue
        if p.get("event") == "open":
            opens.append(p)
            opened.add(str(p.get("session_id") or ""))
        elif p.get("event") == "seal":
            sealed.add((str(p.get("session_key")), int(p.get("segment", 0))))

    def _fail(code: str, sid: str, message: str) -> None:
        findings.append(
            {
                "code": code,
                "severity": "fail",
                "supplementary": False,
                "session_id": sid,
                "message": message,
            }
        )

    # by the declaration itself, not by what a collector happened to see
    accounted = {str(p.get(k) or "") for p in opens for k in ("session_id", "session_key")}
    seen_ids = {str(s.get("session_id") or "") for s in sessions}
    for name in listed:
        # a listed session that a collector saw is named below
        if name not in accounted and name not in seen_ids:
            _fail(
                "SESSION_NOT_OPENED",
                name,
                f"The declaration lists implementer session {name!r} and no implementer "
                "`session open` of this record has that id or key.",
            )

    chain = implementer_chain_findings(entries)
    if "overlapping_segments" in chain:
        _fail(
            "OVERLAPPING_SEGMENTS",
            "",
            "A clean transcript search needs each implementer segment sealed before the next one is opened.",
        )
    if "segment_unsealed" in chain:
        for p in opens:
            segment = int(p.get("segment", 0))
            if (str(p.get("session_key")), segment) not in sealed:
                sid = str(p.get("session_id") or "")
                _fail(
                    "SEGMENT_UNSEALED",
                    sid,
                    f"A clean transcript search needs a `session seal` for segment {segment} of implementer "
                    f"session {sid!r}.",
                )
    for s in sessions:
        sid = str(s.get("session_id") or "")
        collectors = s.get("collectors") or []
        implementer = (
            sid in declared_sids or "ledger_open" in collectors or "git_trailer" in collectors
        )
        if not implementer:
            continue
        if sid not in opened:
            _fail(
                "SESSION_NOT_OPENED",
                sid,
                f"A clean transcript search needs a `session open` and `session seal` for implementer session {sid!r}.",
            )
        if "transcript" not in collectors:
            _fail(
                "TRANSCRIPT_NOT_COLLECTED",
                sid,
                f"A clean transcript search needs the transcript of implementer session {sid!r} "
                f"(agent {str(s.get('agent_id') or '')!r}), and none was collected.",
            )
    return findings


def _sealed_tree_findings(
    store: ParityStore,
    *,
    record_id: str,
    worktree: Path | None,
    judged: Callable[[str], str | None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compare the sealed implementation trees with later opens and with HEAD.

    Commit trailers are written by the committer, so a commit made after a seal can carry a
    valid one. The sealed tree is what the seal recorded. A change is accepted when a person's
    judgement covers every commit that made it (261123 §5.4 item 2).
    """
    findings: list[dict[str, Any]] = []
    notices: list[str] = []
    if worktree is None or not worktree.is_dir():
        return findings, notices
    events = [
        p
        for p in (json.loads(e.payload) for e in _readable_session_entries(store, record_id))
        if p.get("role") == "implementer" and not p.get("evidence_only")
    ]
    last_seal: Mapping[str, Any] | None = None

    def _compare(code: str, commit: str, when: str) -> None:
        if last_seal is None:
            return
        try:
            paths = [str(x) for x in last_seal.get("paths") or ()]
            tree = cg.impl_tree_sha256(worktree, commit, paths)
        except cg.CleanroomGitError as exc:
            findings.append(
                {
                    "code": "SEALED_TREE_UNVERIFIABLE",
                    "severity": "fail",
                    "supplementary": False,
                    "message": f"Cannot compare the sealed implementation tree {when}: {exc}",
                }
            )
            return
        if tree != last_seal.get("impl_tree_sha256"):
            try:
                changed = cg.commits_touching(worktree, str(last_seal.get("tip")), commit, paths)
            except cg.CleanroomGitError:
                changed = ()
            if changed and all(judged(c) for c in changed):
                notices.append(
                    f"The declared paths changed {when}; a person's judgement covers the "
                    f"commit(s): {', '.join(c[:12] for c in changed)}."
                )
                return
            findings.append(
                {
                    "code": code,
                    "severity": "fail",
                    "supplementary": False,
                    "sealed_tip": last_seal.get("tip"),
                    "message": (
                        f"The declared paths changed {when}: they no longer match the tree "
                        f"sealed at {last_seal.get('tip')}."
                    ),
                }
            )

    for p in events:
        if p.get("event") == "open":
            _compare("UNSESSIONED_CHANGE", str(p.get("worktree_head")), "between two segments")
        elif p.get("event") == "seal":
            last_seal = p
    _compare("POST_SEAL_ACTIVITY", "HEAD", "after the last seal")

    # Equal trees do not show equal history: an amended or rebased commit can gain a trailer.
    for p in events:
        if p.get("event") != "seal":
            continue
        tip = str(p.get("tip") or "")
        try:
            kept = cg.is_ancestor(worktree, tip, "HEAD")
        except cg.CleanroomGitError:
            kept = False
        if not kept:
            findings.append(
                _fail_finding(
                    "SEALED_TIP_NOT_IN_HISTORY",
                    f"The commit sealed for segment {p.get('segment', 0)} ({tip[:12]}) is not in "
                    "the history of HEAD, so the audited commits may have been rewritten. "
                    "After a squash merge or rebase, check out the sealed commit (`git worktree "
                    f"add <dir> {tip[:12]}`) and audit it with --worktree <dir>.",
                    sealed_tip=tip,
                )
            )

    return findings, notices


def _level_notices(
    *,
    worktree: Path | None,
    opens: Sequence[Mapping[str, Any]],
    tool_calls: Sequence[Mapping[str, Any]],
) -> list[str]:
    """What a reader of the level needs beside it: what it cannot say about the code."""
    notices: list[str] = []
    # a call that was rejected or denied wrote nothing
    ran = [
        c
        for c in tool_calls
        if not (c["decision"] is None and never_ran(c))
        and not (
            c["decision"] is not None
            and any(e.get("decision") == "deny" for e in c["decision"]["entries"])
        )
    ]
    if not any(c["tool_name"] in {*_WRITE_TOOL_NAMES, "Bash"} for c in ran):
        notices.append(
            "The collected transcripts hold no call that could have written the code (no edit "
            "or shell call), so the level says nothing about how the declared paths were written."
        )
    if worktree is None or not worktree.is_dir() or not opens:
        return notices
    paths = [str(x) for x in opens[0].get("paths") or ()]
    head = str(opens[0].get("worktree_head") or "")
    try:
        present = sorted(set(paths) - set(cg.missing_paths(worktree, head, paths)))
        commits = cg.commits_in_history(worktree, head, present) if present else ()
    except cg.CleanroomGitError as exc:
        return [*notices, f"Code present before the first implementer open was not checked: {exc}"]
    if present:
        listed = ", ".join(c[:12] for c in commits[:10])
        more = f" and {len(commits) - 10} more" if len(commits) > 10 else ""
        notices.append(
            "Declared paths already held code before the first implementer open, and the audit "
            f"does not check who wrote it: {', '.join(present)} (commit(s) {listed}{more})."
        )
    return notices


def _reconcile_deny_log(
    store: ParityStore,
    *,
    record_id: str,
    session_ids: Collection[str],
    windows: Mapping[str, Sequence[tuple[int, int]]],
    tool_calls: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Match the calls to the hook's decisions and require each decision in a transcript.

    A denial counts wherever it is in the log. An allowed call of an implementer session counts
    up to that session's last seal, or without end while a segment of it is unsealed. A session
    that the record never opened counts up to the record's last seal; one opened in another role
    only for denials. Returns the denial rows and the findings.
    """
    findings: list[dict[str, Any]] = []
    try:
        logged = read_deny_log(store, offsets=True)
    except CleanroomDenyLogError as exc:
        logged = []
        findings.append(_fail_finding("DENY_LOG_UNREADABLE", f"The deny log cannot be read: {exc}"))
    mine = [
        e for e in logged if e.get("record_id") == record_id or e.get("session_id") in session_ids
    ]
    decisions = merge_decisions(mine)
    opens = [
        p
        for p in (json.loads(e.payload) for e in _readable_session_entries(store, record_id))
        if p.get("event") == "open"
    ]
    implementers = {str(p.get("session_id")) for p in opens if p.get("role") == "implementer"}
    others = {str(p.get("session_id")) for p in opens} - implementers
    record_end = max((hi for w in windows.values() for _lo, hi in w), default=None)

    def _end(sid: str) -> float:
        """The log position before which a decision of *sid* must be in a transcript."""
        if sid in others:
            return 0
        if sid not in implementers:
            return float("inf") if record_end is None else record_end
        own = windows.get(sid, ())
        segments = sum(
            1 for p in opens if p.get("role") == "implementer" and str(p.get("session_id")) == sid
        )
        return max(hi for _lo, hi in own) if len(own) == segments else float("inf")

    unmatched = {id(d) for d in match_calls(tool_calls, decisions)}

    # a session that the log holds and nobody opened, also when its transcript was passed
    unopened = {
        d["session_id"]
        for d in decisions
        if d["session_id"] not in implementers | others
        and any(
            e.get("record_id") == record_id and e["_offset"] < _end(d["session_id"])
            for e in d["entries"]
        )
    }
    for sid in sorted(unopened):
        findings.append(
            _fail_finding(
                "SESSION_NOT_OPENED",
                f"The hook logged calls of session {sid!r} under this record and no `session "
                "open` of this record names it.",
                session_id=sid,
            )
        )

    rows: list[dict[str, Any]] = []
    for d in decisions:
        sid, found = d["session_id"], id(d) not in unmatched
        denied = next((e for e in d["entries"] if e.get("decision") == "deny"), None)
        if denied is not None:
            rows.append(
                {
                    "session_id": sid,
                    "agent_id": d["agent_id"],
                    "tool": d["tool"],
                    "tool_use_id": d["tool_use_id"],
                    "matched_rule": denied.get("matched_rule"),
                    "argument_digest": denied.get("argument_digest"),
                    "timestamp": denied.get("timestamp"),
                    "in_transcript": found,
                }
            )
        if found:
            continue
        due = any(
            (e.get("record_id") == record_id and e["_offset"] < _end(sid))
            or any(lo <= e["_offset"] < hi for lo, hi in windows.get(sid, ()))
            for e in d["entries"]
        )
        if denied is None and not due:
            continue
        findings.append(
            _fail_finding(
                "DENY_NOT_IN_TRANSCRIPT" if denied is not None else "DECISION_NOT_IN_TRANSCRIPT",
                f"The hook {'denied' if denied is not None else 'decided'} a {d['tool']} call "
                f"({d['tool_use_id'] or 'no id'}) of session {sid!r} that no collected "
                "transcript contains. Pass the whole transcript of that session with --transcript.",
                session_id=sid,
                tool=d["tool"],
            )
        )
    return rows, findings


def _allowed_by(policy: PathUrlPolicy | None, call: Mapping[str, Any]) -> bool:
    """Whether *policy*, enforced, allows the input that the transcript gives for *call*."""
    if policy is None:
        return False
    enforce = dataclasses.replace(policy, mode="enforce")
    cwd = str(call.get("cwd") or "") or None
    return evaluate_policy(
        {
            "session_id": call["session_id"],
            "tool_name": call["tool_name"],
            "tool_input": call["tool_input"],
            "cwd": cwd or os.getcwd(),
        },
        enforce,
        cwd=cwd,
    ).allowed


# --------------------------------------------------------------------------- Main audit entrypoint


def _load_cas_policy(store: ParityStore, sha: str) -> PathUrlPolicy:
    import tomllib

    raw = store.get_bytes(sha)
    doc = tomllib.loads(raw.decode("utf-8"))
    return PathUrlPolicy.from_dict(doc, policy_sha256=sha)


def _load_marker_policy_verified(worktree: Path) -> tuple[PathUrlPolicy | None, str | None]:
    """Load policy referenced by worktree marker verifying no symlinks and exact SHA-256."""
    mfile = find_cleanroom_marker(worktree)
    if mfile is None:
        return None, None
    if mfile.is_symlink():
        return None, f"Refusing symlinked clean-room marker {mfile}"
    try:
        marker = load_cleanroom_marker(mfile)
    except Exception as exc:
        return None, f"Invalid clean-room marker {mfile}: {exc}"
    if marker.policy_path is None:
        return None, None
    p = Path(marker.policy_path)
    if p.is_symlink() or not p.is_file():
        return None, f"Clean-room policy referenced by marker missing or symlinked: {p}"
    try:
        actual_sha = hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError as exc:
        return None, f"Unable to read clean-room policy {p}: {exc}"
    if actual_sha != marker.deny_policy_sha256:
        return (
            None,
            f"Clean-room policy {p} sha256 {actual_sha} != marker deny_policy_sha256 {marker.deny_policy_sha256}",
        )
    return load_policy(p), None


def _resolve_policies_by_session(
    *,
    store: ParityStore,
    record_id: str,
    policy_path: Path | str | None,
    worktree: Path | None,
    session_ids: Sequence[str],
    opens: Sequence[Mapping[str, Any]],
    declared_shas: Collection[str],
) -> tuple[
    PathUrlPolicy | None,
    dict[str, PathUrlPolicy | None],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Resolve deny policy per session cleanly with fail-closed SHA & record verification."""
    findings: list[dict[str, Any]] = []
    explicit_policy: PathUrlPolicy | None = None
    explicit_sha = ""
    if policy_path is not None and str(policy_path).strip():
        pp = Path(policy_path)
        if pp.is_symlink() or not pp.is_file():
            findings.append(
                {
                    "code": "POLICY_UNAVAILABLE",
                    "severity": "fail",
                    "supplementary": False,
                    "path": str(pp),
                    "message": f"Explicit policy_path missing or symlinked: {pp}",
                }
            )
        else:
            try:
                explicit_sha = hashlib.sha256(pp.read_bytes()).hexdigest()
                explicit_policy = load_policy(pp)
            except Exception as exc:
                findings.append(
                    {
                        "code": "POLICY_UNAVAILABLE",
                        "severity": "fail",
                        "supplementary": False,
                        "path": str(pp),
                        "message": f"Failed to load explicit policy {pp}: {exc}",
                    }
                )

    open_shas: dict[str, str] = {}
    fallback_open_policy: PathUrlPolicy | None = None
    for op in opens:
        sid = str(op.get("session_id") or "").strip()
        sha = str(op.get("deny_policy_sha256") or "").strip().lower()
        if sid and re.fullmatch(r"[0-9a-f]{64}", sha):
            open_shas[sid] = sha
        if fallback_open_policy is None and re.fullmatch(r"[0-9a-f]{64}", sha):
            try:
                fallback_open_policy = _load_cas_policy(store, sha)
            except (OSError, ValueError) as exc:
                findings.append(
                    {
                        "code": "POLICY_UNAVAILABLE",
                        "severity": "fail",
                        "supplementary": False,
                        "sha256": sha,
                        "message": f"CAS deny policy blob {sha} missing or corrupt: {exc}",
                    }
                )

    marker_policy: PathUrlPolicy | None = None
    if worktree is not None and worktree.is_dir():
        marker_policy, marker_err = _load_marker_policy_verified(worktree)
        if marker_err:
            findings.append(
                {
                    "code": "POLICY_UNAVAILABLE",
                    "severity": "fail",
                    "supplementary": False,
                    "message": marker_err,
                }
            )

    # The shas the store recorded: at open, at latch, and in the declaration.
    recorded = set(declared_shas) | set(open_shas.values())
    for sid in session_ids:
        latch = load_session_latch(store, sid) if sid and _SESSION_ID_RE.match(sid) else None
        if latch is not None and latch.record_id == record_id:
            recorded.add(latch.deny_policy_sha256)
    overrides: list[dict[str, Any]] = []
    if explicit_policy is not None and explicit_sha not in recorded:
        overrides.append(
            {"argument": "policy", "given": explicit_sha, "recorded": sorted(recorded)}
        )
    if recorded:
        explicit_policy = None

    per_session: dict[str, PathUrlPolicy | None] = {}
    for sid in session_ids:
        if not sid:
            continue
        if explicit_policy is not None:
            per_session[sid] = explicit_policy
            continue
        if _SESSION_ID_RE.match(sid):
            latch = load_session_latch(store, sid)
            if latch is not None:
                if latch.record_id != record_id:
                    per_session[sid] = None
                    continue
                exp_sha = open_shas.get(sid)
                if exp_sha and latch.deny_policy_sha256 != exp_sha:
                    findings.append(
                        {
                            "code": "POLICY_UNAVAILABLE",
                            "severity": "fail",
                            "supplementary": False,
                            "session_id": sid,
                            "message": (
                                f"Latched policy sha {latch.deny_policy_sha256} for session {sid!r} "
                                f"does not match open deny_policy_sha256 {exp_sha}"
                            ),
                        }
                    )
                    per_session[sid] = None
                    continue
                try:
                    per_session[sid] = _load_cas_policy(store, latch.deny_policy_sha256)
                    continue
                except (OSError, ValueError) as exc:
                    findings.append(
                        {
                            "code": "POLICY_UNAVAILABLE",
                            "severity": "fail",
                            "supplementary": False,
                            "session_id": sid,
                            "sha256": latch.deny_policy_sha256,
                            "message": f"Latched CAS deny policy {latch.deny_policy_sha256} corrupt: {exc}",
                        }
                    )
                    per_session[sid] = None
                    continue
        if sid in open_shas:
            try:
                per_session[sid] = _load_cas_policy(store, open_shas[sid])
                continue
            except (OSError, ValueError):
                per_session[sid] = None
                continue
        per_session[sid] = fallback_open_policy or marker_policy

    for sid, pol in per_session.items():
        if pol is None:
            continue
        used = str(pol.policy_sha256 or "")
        if declared_shas and used not in declared_shas:
            findings.append(
                _fail_finding(
                    "DECLARED_POLICY_MISMATCH",
                    f"The deny policy of session {sid!r} ({used}) is not the declared "
                    "deny_policy_sha256.",
                    session_id=sid,
                )
            )
        elif used not in recorded and explicit_policy is None:
            findings.append(
                _fail_finding(
                    "POLICY_NOT_RECORDED",
                    f"The deny policy used for session {sid!r} ({used}) was not recorded at "
                    "session open, latch or declaration.",
                    session_id=sid,
                )
            )

    default_pol = explicit_policy or next(
        (p for p in per_session.values() if p is not None),
        fallback_open_policy or marker_policy,
    )
    return default_pol, per_session, findings, overrides


def audit_cleanroom_record(
    record_id: str,
    *,
    store: ParityStore,
    worktree: Path | str | None = None,
    impl_paths: Sequence[str] = (),
    policy_path: Path | str | None = None,
    upstream_checkout: Path | str | None = None,
    upstream_files: Sequence[str] = (),
    upstream_identifiers: Sequence[str] = (),
    spec_text: str = "",
    spec_path: Path | str | None = None,
    discrepancy_doc: Mapping[str, Any] | None = None,
    discrepancies_path: Path | str | None = None,
    dispatch_records: Sequence[Path | str] = (),
    transcript_paths: Sequence[Path | str] = (),
    transcript_archive_dir: Path | str | None = None,
    base_commit: str = "",
    persist: bool = True,
) -> dict[str, Any]:
    """Run WP25 clean-room trace audit, derived read log, spec leak scan, and similarity scan."""
    if not isinstance(record_id, str) or not record_id.strip():
        raise CleanroomAuditError("record_id must be a non-empty string")
    rid = record_id.strip()

    declaration, opens, seals = _load_declaration_and_sessions_from_store(store, rid)
    impl_opens = [op for op in opens if op.get("role") == "implementer"]
    impl_seals = [s for s in seals if s.get("role") == "implementer"]

    resolved_wt: Path | None = Path(worktree).resolve() if worktree else None
    if resolved_wt is None:
        for op in impl_opens:
            w = op.get("worktree")
            if isinstance(w, str) and w.strip() and Path(w).is_dir():
                resolved_wt = Path(w).resolve()
                break

    # Base commit, paths and policy come from the ledger and the declaration. An argument that
    # differs is named, keeps the search from being clean and is not used; it is used only where nothing is recorded.
    overrides: list[dict[str, Any]] = []
    live_opens = [op for op in impl_opens if not op.get("evidence_only")]
    recorded_paths: set[str] = set()
    if isinstance(declaration, Mapping):
        impl_tbl = declaration.get("implementation")
        if isinstance(impl_tbl, Mapping) and isinstance(impl_tbl.get("paths"), list):
            recorded_paths.update(_norm_rel(p) for p in impl_tbl["paths"])
    for op in impl_opens:
        recorded_paths.update(_norm_rel(p) for p in op.get("paths") or ())
    recorded_paths.discard("")
    given_paths = sorted({_norm_rel(p) for p in impl_paths} - {""})
    if given_paths and given_paths != sorted(recorded_paths):
        overrides.append(
            {"argument": "impl_paths", "given": given_paths, "recorded": sorted(recorded_paths)}
        )
    eff_paths = sorted(recorded_paths) or given_paths

    # Corroborate seal join_agent_id strictly by session_key or dispatch_id (P1-2).
    join_by_key: dict[str, str] = {}
    join_by_did: dict[str, str] = {}
    sid_only_joins: dict[str, list[str]] = {}
    for seal in impl_seals:
        ce = seal.get("collector_evidence")
        join_aid = str(
            (ce.get("join_agent_id") if isinstance(ce, Mapping) else "")
            or seal.get("join_agent_id")
            or ""
        ).strip()
        if not join_aid:
            continue
        skey = str(seal.get("session_key") or "").strip()
        ssid = str(seal.get("session_id") or "").strip()
        sdid = str(seal.get("dispatch_id") or "").strip()
        if skey:
            join_by_key[skey] = join_aid
        if sdid:
            join_by_did[sdid] = join_aid
        if not skey and not sdid and ssid:
            sid_only_joins.setdefault(ssid, []).append(join_aid)

    unsealed_empty_opens_by_sid: dict[str, int] = {}
    for op in impl_opens:
        sid = str(op.get("session_id") or "").strip()
        if sid and not op.get("dispatch_id") and not op.get("agent_id"):
            unsealed_empty_opens_by_sid[sid] = unsealed_empty_opens_by_sid.get(sid, 0) + 1

    declared_sids: set[str] = {
        str(op.get("session_id") or "") for op in impl_opens if op.get("session_id")
    }
    declared_keys: set[str] = {
        str(op.get("session_key") or "") for op in impl_opens if op.get("session_key")
    }
    declared_dids: set[str] = {
        str(op.get("dispatch_id") or "") for op in impl_opens if op.get("dispatch_id")
    }
    declared_aids: set[str] = {
        str(op.get("agent_id") or "") for op in impl_opens if op.get("agent_id")
    }
    declared_pairs: set[tuple[str, str]] = set()
    dispatch_expected_pairs: dict[str, tuple[str, str]] = {}
    open_policy_shas: dict[str, str] = {}
    resolved_open_aids: list[tuple[Mapping[str, Any], str]] = []
    for op in impl_opens:
        sid = str(op.get("session_id") or "").strip()
        skey = str(op.get("session_key") or "").strip()
        sdid = str(op.get("dispatch_id") or "").strip()
        aid = str(op.get("agent_id") or "").strip()
        sid_fallback = (
            sid_only_joins[sid][0]
            if (
                not skey
                and not sdid
                and sid
                and len(sid_only_joins.get(sid, [])) == 1
                and unsealed_empty_opens_by_sid.get(sid, 0) == 1
            )
            else ""
        )
        corrob_aid = join_by_key.get(skey) or join_by_did.get(sdid) or sid_fallback
        eff_aid = aid or corrob_aid
        resolved_open_aids.append((op, eff_aid))
        if eff_aid:
            declared_aids.add(eff_aid)
        if sid:
            # Subagent opens authorize (sid, eff_aid) strictly; never implicitly grant (sid, "").
            declared_pairs.add((sid, eff_aid))
            if sdid:
                dispatch_expected_pairs[sdid] = (sid, eff_aid)
            op_sha = str(op.get("deny_policy_sha256") or "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", op_sha):
                open_policy_shas[sid] = op_sha

    if isinstance(declaration, Mapping):
        prov = declaration.get("provenance")
        if isinstance(prov, Mapping) and isinstance(prov.get("implementer_sessions"), list):
            for s in prov["implementer_sessions"]:
                if isinstance(s, str) and s.strip():
                    sname = s.strip()
                    declared_sids.add(sname)
                    declared_keys.add(sname)
                    # Only authorize (sname, "") for legacy provenance lists when no explicit subagent/open pairs exist for sname.
                    if not any(ps == sname for ps, _pa in declared_pairs):
                        declared_pairs.add((sname, ""))

    # Base commit before clean-room implementation, as recorded at the first open
    recorded_base = str(live_opens[0].get("worktree_head") or "").strip() if live_opens else ""
    given_base = base_commit.strip()
    if given_base:
        resolved_given = given_base
        if resolved_wt is not None:
            with contextlib.suppress(cg.CleanroomGitError):
                resolved_given = cg.resolve_commit(resolved_wt, given_base)
        if resolved_given != recorded_base:
            overrides.append(
                {"argument": "base_commit", "given": resolved_given, "recorded": recorded_base}
            )
    eff_base = recorded_base or given_base

    person_judgements = _load_person_judgements(store)

    # 1. Collector 1: git commits & trailers (always fail closed when worktree/paths missing)
    commit_res: dict[str, Any]
    if resolved_wt is None or not resolved_wt.is_dir():
        commit_res = {
            "commits": [],
            "sessions": [],
            "findings": [
                {
                    "code": "UNVERIFIED_COMMIT_HISTORY",
                    "severity": "fail",
                    "supplementary": False,
                    "message": "No valid clean-room worktree resolved to verify commit history",
                }
            ],
            "all_mapped": False,
        }
    else:
        commit_res = collect_committing_sessions(
            resolved_wt,
            record_id=rid,
            impl_paths=eff_paths,
            declared_session_ids=declared_sids,
            declared_session_keys=declared_keys,
            declared_agent_ids=declared_aids,
            declared_pairs=declared_pairs,
            declared_dispatch_ids=declared_dids,
            dispatch_expected_pairs=dispatch_expected_pairs,
            base_commit=eff_base,
            person_judgements=person_judgements,
        )

    # 2. Collector 2: praxia dispatch records
    dispatch_res = collect_dispatch_records(
        record_id=rid,
        repo_root=resolved_wt,
        declared_session_ids=declared_sids,
        declared_dispatch_ids=declared_dids,
        declared_pairs=declared_pairs,
        dispatch_expected_pairs=dispatch_expected_pairs,
        explicit_files=dispatch_records,
    )

    # 3. Collector 3: archived transcripts
    transcript_res = collect_transcript_events(
        store=store,
        transcript_paths=transcript_paths,
        archive_dir=transcript_archive_dir,
        seal_entries=impl_seals,
        declared_session_ids=declared_sids,
        declared_pairs=declared_pairs,
        impl_paths=eff_paths,
        worktree=resolved_wt,
    )

    # Merge sessions (each carrying session_id, agent_id ("" for top-level), working_dir per A15)
    merged_sessions: dict[tuple[str, str], dict[str, Any]] = {}
    for op, aid in resolved_open_aids:
        sid = str(op.get("session_id") or "").strip()
        if sid:
            merged_sessions[(sid, aid)] = {
                "session_id": sid,
                "agent_id": aid,
                "working_dir": str(op.get("worktree") or resolved_wt or ""),
                "surface": str(op.get("surface") or ""),
                "role": "implementer",
                "declared": True,
                "collectors": ["ledger_open"],
            }
    for src_list in (commit_res["sessions"], dispatch_res["sessions"], transcript_res["sessions"]):
        for item in src_list:
            sid = str(item.get("session_id") or "").strip()
            aid = str(item.get("agent_id") or "").strip()
            if not sid:
                continue
            existing = merged_sessions.get((sid, aid))
            if existing is None:
                merged_sessions[(sid, aid)] = {
                    "session_id": sid,
                    "agent_id": aid,
                    "working_dir": str(item.get("working_dir") or resolved_wt or ""),
                    "surface": str(item.get("surface") or ""),
                    "role": str(item.get("role") or "implementer"),
                    "declared": bool(item.get("declared", sid in declared_sids)),
                    "collectors": [str(item.get("collector") or "")],
                }
            else:
                coll = str(item.get("collector") or "")
                if coll and coll not in existing["collectors"]:
                    existing["collectors"].append(coll)
                if not existing["working_dir"] and item.get("working_dir"):
                    existing["working_dir"] = str(item["working_dir"])
                if not existing["surface"] and item.get("surface"):
                    existing["surface"] = str(item["surface"])
                if item.get("declared") is False:
                    existing["declared"] = False

    sessions_list = sorted(
        merged_sessions.values(),
        key=lambda s: (s["session_id"], s["agent_id"]),
    )

    # 4. Derived read log against WP24 deny policy (per-session, fail-closed)
    declared_policy_shas = _declared_policy_shas(store, rid)
    (
        default_policy,
        policies_by_session,
        policy_findings,
        policy_overrides,
    ) = _resolve_policies_by_session(
        store=store,
        record_id=rid,
        policy_path=policy_path,
        worktree=resolved_wt,
        session_ids=[s["session_id"] for s in sessions_list],
        opens=impl_opens,
        declared_shas=declared_policy_shas,
    )
    overrides.extend(policy_overrides)
    tool_calls = transcript_res["tool_calls"]
    # `!` commands are searched like calls; they stay out of the matching with hook decisions
    user_commands = transcript_res["user_commands"]
    server_ran = transcript_res["server_calls"]
    server_searched = [
        {
            **c,
            "tool_name": c["searched_as"][0],
            "tool_input": c["searched_as"][1],
            "tool_use_id": c["id"],
        }
        for c in server_ran
        if c["searched_as"] is not None
    ]
    derived_read_log, read_findings = derive_read_log(
        [*tool_calls, *transcript_res["scan_calls"], *user_commands, *server_searched],
        policy=default_policy,
        policies_by_session=policies_by_session,
        default_cwd=str(resolved_wt or ""),
        allow_missing_policy=False,
    )
    read_findings = [*policy_findings, *read_findings]

    # 5. Spec leak scan (deterministic, A24)
    eff_spec_text = spec_text
    spec_bytes = spec_text.encode("utf-8") if spec_text else None
    if not eff_spec_text and spec_path is not None and str(spec_path).strip():
        sp = Path(spec_path).expanduser().resolve()
        if not sp.is_file():
            raise CleanroomAuditError(f"Spec file not found: {sp}")
        # hashed as bytes: reading as text would rewrite line endings
        spec_bytes = sp.read_bytes()
        eff_spec_text = spec_bytes.decode("utf-8", errors="replace")

    notices: list[str] = []
    spec_sha_findings: list[dict[str, Any]] = []
    declared_chain = _declared_spec_chain(declaration)
    scanned_sha = None if spec_bytes is None else hashlib.sha256(spec_bytes).hexdigest()
    if declaration is None:
        spec_sha_findings.append(
            _fail_finding(
                "NO_DECLARATION",
                f"The parity store holds no readable declaration for record {rid!r}, "
                "so no level is given.",
            )
        )
    elif not declared_chain:
        spec_sha_findings.append(
            _fail_finding(
                "NO_DECLARED_SPEC",
                "The declaration names no specification (provenance.spec_sha256), so no level "
                "is given and the transcript search is incomplete.",
            )
        )
    elif scanned_sha is None:
        spec_sha_findings.append(
            _fail_finding(
                "SPEC_NOT_SUPPLIED",
                "The declared spec was not compared or scanned for leaks: pass it with --spec.",
                declared_spec_sha256=declared_chain[-1],
            )
        )
    elif scanned_sha != declared_chain[-1]:
        spec_sha_findings.append(
            _fail_finding(
                "SPEC_SHA256_MISMATCH",
                f"The scanned spec ({scanned_sha}) is not the last declared "
                f"spec_sha256 ({declared_chain[-1]}).",
                scanned_spec_sha256=scanned_sha,
                declared_spec_sha256=declared_chain[-1],
            )
        )

    eff_disc_doc = discrepancy_doc
    if eff_disc_doc is None and discrepancies_path is not None and str(discrepancies_path).strip():
        dp = Path(discrepancies_path).expanduser().resolve()
        if not dp.is_file():
            raise CleanroomAuditError(f"Discrepancies file not found: {dp}")
        if dp.suffix.lower() == ".toml":
            import tomllib

            eff_disc_doc = tomllib.loads(dp.read_text(encoding="utf-8"))
        else:
            eff_disc_doc = json.loads(dp.read_text(encoding="utf-8"))

    adjs = list(person_judgements)
    spec_leak_scan = scan_spec_leaks(
        spec_text=eff_spec_text,
        discrepancy_doc=eff_disc_doc,
        upstream_root=upstream_checkout,
        upstream_files=upstream_files,
        upstream_identifiers=upstream_identifiers,
        adjudications=adjs,
    )
    spec_findings = [
        {
            "code": "SPEC_LEAK_DETECTED",
            "severity": "fail",
            "supplementary": False,
            "flag_id": f["flag_id"],
            "rule": f["rule"],
            "location": f["location"],
            "matched_term": f["matched_term"],
            "message": (
                f"Spec/discrepancy leak flag {f['flag_id']} ({f['rule']}) at {f['location']}: "
                f"{f['matched_term']!r}"
            ),
        }
        for f in spec_leak_scan["flags"]
        if not f["adjudicated"]
    ]

    # 6. Supplementary similarity scan
    similarity_scan = (
        scan_implementation_similarity(
            impl_root=resolved_wt,
            impl_paths=eff_paths,
            upstream_root=upstream_checkout,
        )
        if resolved_wt is not None and upstream_checkout is not None
        else {"ran": False, "supplementary": True, "flag_count": 0, "flags": []}
    )

    # 7. Level-achieved computation (§5.5, strict cross-record latch isolation P0-2)
    l2_bundles: dict[str, dict[str, Any]] = {}
    session_levels: list[str] = []
    unwired_findings: list[dict[str, Any]] = []
    has_unwired_surface = False
    windows_by_sid, window_findings, window_reasons = _segment_windows(store, rid)
    broken_transcript = any(f.get("lines") for f in transcript_res["findings"])
    deny_log, deny_findings = _reconcile_deny_log(
        store,
        record_id=rid,
        session_ids={s["session_id"] for s in sessions_list},
        windows=windows_by_sid,
        tool_calls=tool_calls,
    )
    never_run = [c for c in tool_calls if c["decision"] is None and never_ran(c)]
    if never_run:
        notices.append(
            f"{len(never_run)} call(s) never ran, by their result, and need no hook decision: "
            f"{name_calls(never_run)}."
        )
    by_digest = [c for c in tool_calls if c["by_digest"]]
    if by_digest:
        notices.append(
            f"{len(by_digest)} call(s) were matched by argument digest only, because the log "
            f"entries carry no tool_use_id: {name_calls(by_digest)}."
        )
    coverage: dict[str, tuple[int, int, int]] = {}
    for s in sessions_list:
        sid = s["session_id"]
        surf = s.get("surface") or ""
        if not _SESSION_ID_RE.match(sid):
            has_unwired_surface = True
            unwired_findings.append(
                {
                    "code": "INVALID_SESSION_ID",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "message": f"Invalid session identifier {sid!r}; cannot verify L2 evidence",
                }
            )
            session_levels.append("L1")
            continue

        if surf and not is_surface_hook_wired(surf):
            has_unwired_surface = True
            unwired_findings.append(
                {
                    "code": "UNWIRED_SURFACE",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "surface": surf,
                    "message": f"Session {sid!r} ran on unwired surface {surf!r}; capped at L1",
                }
            )

        latch = load_session_latch(store, sid)
        if latch is not None and latch.record_id != rid:
            has_unwired_surface = True
            unwired_findings.append(
                {
                    "code": "CROSS_RECORD_LATCH_MISMATCH",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "latched_record_id": latch.record_id,
                    "expected_record_id": rid,
                    "message": (
                        f"Session {sid!r} latch belongs to record {latch.record_id!r}, "
                        f"not {rid!r}; withholding enforced level"
                    ),
                }
            )
            session_levels.append("L1")
            continue

        expected_pol_sha = open_policy_shas.get(sid, "")
        if latch is not None and expected_pol_sha and latch.deny_policy_sha256 != expected_pol_sha:
            has_unwired_surface = True
            unwired_findings.append(
                {
                    "code": "POLICY_MISMATCH",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "latched_policy_sha256": latch.deny_policy_sha256,
                    "expected_policy_sha256": expected_pol_sha,
                    "message": (
                        f"Session {sid!r} latched policy sha {latch.deny_policy_sha256} != "
                        f"declared open policy sha {expected_pol_sha}"
                    ),
                }
            )
            session_levels.append("L1")
            continue

        if sid not in l2_bundles:
            windows = windows_by_sid.get(sid, [])
            bundle: dict[str, Any] = build_l2_evidence_bundle(
                store, session_id=sid, windows=windows
            )
            try:
                logged = read_deny_log(store, session_id=sid, offsets=True)
            except CleanroomDenyLogError:
                logged = []
            latched_sha = bundle["deny_policy_sha256"]
            decided = {
                e["_offset"]
                for e in hook_decision_entries(logged, policy_sha256=latched_sha, windows=windows)
            }
            calls = [
                c
                for c in tool_calls
                if c["session_id"] == sid and not (c["decision"] is None and never_ran(c))
            ]
            covered = [
                c
                for c in calls
                if c["decision"] is not None
                and any(e["_offset"] in decided for e in c["decision"]["entries"])
            ]
            covered_ids = {id(c) for c in covered}
            uncovered = [c for c in calls if id(c) not in covered_ids]
            differing = [c for c in covered if c["differs"]]
            policy_of = policies_by_session.get(sid, default_policy)
            refused = [c for c in differing if not _allowed_by(policy_of, c)]
            if differing:
                notices.append(
                    f"The input of {len(differing)} call(s) differs between the transcript and "
                    f"the hook: {name_calls(differing)}. The policy "
                    + (
                        f"denies the input of {name_calls(refused)}."
                        if refused
                        else "allows what the transcript gives, so L2 is not withheld for it."
                    )
                )
            n_decisions = len(merge_decisions([e for e in logged if e["_offset"] in decided]))
            n_calls, n_matched = len(calls), len(covered)
            coverage[sid] = (n_decisions, n_calls, n_matched)
            if declared_policy_shas and latched_sha and latched_sha not in declared_policy_shas:
                bundle = withhold_l2(bundle, "policy_not_declared")
            if bundle["level_achieved"] != "L1" and (n_calls == 0 or uncovered):
                bundle = withhold_l2(bundle, "tool_calls_without_hook_decision")
            if refused:
                bundle = withhold_l2(bundle, "tool_input_differs_from_hook")
            if broken_transcript:
                bundle = withhold_l2(bundle, "transcript_broken")
            for reason in sorted(window_reasons.get(sid, ())):
                bundle = withhold_l2(bundle, reason)
            if "os_layer_not_tied_to_session" in (bundle.get("reasons") or ()):
                notices.append(
                    f"L2-os is not awarded for session {sid!r}: `canary verify` tests a sandbox "
                    "that it starts itself, not the session's."
                )
            if uncovered and calls:
                notices.append(
                    f"Calls of session {sid!r} with no hook decision between open and seal: "
                    f"{name_calls(uncovered)}."
                )
            bundle = {**bundle, "tool_call_count": n_calls, "matched_tool_call_count": n_matched}
            l2_bundles[sid] = bundle
            reasons = bundle.get("reasons") or ()
            for code, text in L2_REASON_TEXT.items():
                if code in reasons:
                    notices.append(
                        f"L2 is not awarded for session {sid!r}: {text}. Only decisions between "
                        "session open and seal count, by position in the log, and an unsealed "
                        f"segment has no end; they "
                        f"match {n_matched} of {n_calls} tool calls ({n_decisions} decisions)."
                    )
        ev = l2_bundles[sid]
        ev_surf = str(ev.get("surface") or "")
        if ev_surf and not ev.get("surface_wired", True):
            has_unwired_surface = True
            if not surf:
                unwired_findings.append(
                    {
                        "code": "UNWIRED_SURFACE",
                        "severity": "fail",
                        "supplementary": False,
                        "session_id": sid,
                        "surface": ev_surf,
                        "message": f"Session {sid!r} ran on unwired surface {ev_surf!r}; capped at L1",
                    }
                )
        elif not surf and latch is None and not ev_surf:
            has_unwired_surface = True
            unwired_findings.append(
                {
                    "code": "UNWIRED_SURFACE",
                    "severity": "fail",
                    "supplementary": False,
                    "session_id": sid,
                    "surface": "",
                    "message": f"Session {sid!r} has empty surface and no latch; capped at L1",
                }
            )
        session_levels.append(str(ev.get("level_achieved") or "L1"))

    level_achieved: str | None
    if declaration is None or not declared_chain:
        level_achieved = None
        l2_bundles = {
            sid: {
                **bundle,
                "level_achieved": None,
                "enforced": False,
                "proves": [],
                "reasons": [*(bundle.get("reasons") or ()), "no_declared_spec"],
            }
            for sid, bundle in l2_bundles.items()
        }
    elif has_unwired_surface or not session_levels:
        level_achieved = "L1"
    else:
        level_achieved = min(session_levels, key=lambda lv: _LEVEL_ORDER.get(lv, 1))

    # 8. Evidence completeness: seals, transcripts, sealed trees and the deny log
    session_findings = _session_evidence_findings(
        store,
        record_id=rid,
        sessions=sessions_list,
        declared_sids=declared_sids,
        listed=_listed_sessions(declaration),
    )
    tree_findings, tree_notices = _sealed_tree_findings(
        store,
        record_id=rid,
        worktree=resolved_wt,
        judged=lambda c: _commit_has_person_judgement(c, rid, person_judgements),
    )
    notices.extend(tree_notices)
    registered = {
        str(json.loads(e.payload).get("role")) for e in _readable_session_entries(store, rid)
    }
    missing_roles = [r for r in _ROLES if r not in registered]
    if missing_roles:
        notices.append(f"Roles never registered: {', '.join(missing_roles)}.")
    gap_findings = _transcript_gap_findings(
        sessions=sessions_list,
        declared_sids=declared_sids,
        declared_pairs=declared_pairs,
        tool_calls=tool_calls,
        orphan_results=transcript_res["orphan_results"],
    )
    upstream_root = Path(upstream_checkout).resolve() if upstream_checkout else None
    _names, _rel, up_ngrams, up_defs = _collect_upstream_corpus(upstream_root, (), ())
    if not up_ngrams and not up_defs:
        gap_findings.append(
            _fail_finding(
                "UPSTREAM_NOT_SCANNED",
                "No upstream source was read, so the spec was not scanned for upstream names "
                "and no similarity scan ran: pass the reference with --upstream-checkout.",
            )
        )
    denied_roots = [
        os.path.realpath(d)
        for pol in [default_policy, *policies_by_session.values()]
        if pol is not None
        for d in pol.denied_paths
    ]
    if upstream_root is not None and (up_ngrams or up_defs):
        real_up = os.path.realpath(upstream_root)
        if not any(real_up == d or real_up.startswith(d + os.sep) for d in denied_roots):
            gap_findings.append(
                _fail_finding(
                    "UPSTREAM_NOT_DENIED",
                    f"--upstream-checkout {real_up} is not under a path that the deny policy "
                    "denies, so it cannot be taken for the reference. Pass the reference at the "
                    "same path that the policy denies; a copy elsewhere does not count. "
                    + (
                        f"Denied: {', '.join(list(dict.fromkeys(denied_roots))[:20])}."
                        if denied_roots
                        else "No deny policy that denies a path was found for this record."
                    ),
                )
            )
    override_findings = [
        _fail_finding(
            "OVERRIDE_DIFFERS" if o["recorded"] else "OVERRIDE_UNVERIFIABLE",
            f"The {o['argument']} argument ({o['given']}) "
            + (
                f"differs from the recorded value ({o['recorded']}); the recorded value was used."
                if o["recorded"]
                else "cannot be checked: the ledger and declaration record no value."
            ),
            argument=o["argument"],
        )
        for o in overrides
    ]
    opened_wt = next((str(op.get("worktree")) for op in live_opens if op.get("worktree")), "")
    if worktree and opened_wt and resolved_wt != Path(opened_wt).resolve():
        notices.append(f"Audited {resolved_wt}, not the worktree opened ({opened_wt}).")
    try:
        worktree_head = cg.head_commit(resolved_wt) if resolved_wt is not None else ""
    except cg.CleanroomGitError:
        worktree_head = ""
    inputs = {
        "base_commit": eff_base,
        "impl_paths": eff_paths,
        "policy_sha256_by_session": {
            sid: (pol.policy_sha256 if pol is not None else None)
            for sid, pol in policies_by_session.items()
        },
        "declared_policy_sha256": sorted(declared_policy_shas),
        "spec_sha256": scanned_sha,
        "declared_spec_sha256": declared_chain[-1] if declared_chain else None,
        "worktree": str(resolved_wt or ""),
        "worktree_head": worktree_head,
        "upstream_checkout": str(upstream_root or ""),
        "upstream_files": [str(x) for x in upstream_files],
        "upstream_identifiers": [str(x) for x in upstream_identifiers],
        "overrides": overrides,
        "evidence_sha256": _evidence_fingerprint(
            store,
            record_id=rid,
            session_ids=[s["session_id"] for s in sessions_list],
            worktree=resolved_wt,
            paths=eff_paths,
            flag_ids=[str(f["flag_id"]) for f in spec_leak_scan["flags"]],
        ),
    }

    server_findings = [
        _fail_finding(
            "SERVER_CALL_NOT_SEARCHABLE",
            f"The API ran {c['name']!r} ({c['id'] or 'no id'}) itself and its input does not say "
            "what it reached, so it was not searched.",
            session_id=c["session_id"],
        )
        for c in server_ran
        if c["searched_as"] is None and not is_advisor(c)
    ]

    # both the declaration check and the log check can name one session: keep the first
    missing = {f["session_id"] for f in session_findings if f["code"] == "SESSION_NOT_OPENED"}
    deny_findings = [
        f
        for f in deny_findings
        if f["code"] != "SESSION_NOT_OPENED" or f["session_id"] not in missing
    ]

    primary_findings = [
        *override_findings,
        *gap_findings,
        *session_findings,
        *tree_findings,
        *server_findings,
        *deny_findings,
        *window_findings,
        *spec_sha_findings,
        *commit_res["findings"],
        *dispatch_res["findings"],
        *transcript_res["findings"],
        *read_findings,
        *spec_findings,
        *unwired_findings,
    ]
    all_findings = [*primary_findings, *similarity_scan["flags"]]

    # whatever is declared, opened or logged and not accounted for takes L2
    unaccounted = any(f["code"] in _UNACCOUNTED for f in primary_findings)
    others_ran = [c for c in server_ran if not is_advisor(c)]
    caps = [
        ("evidence_unaccounted", unaccounted),
        ("user_shell_command", bool(user_commands)),
        ("server_tool_call", bool(others_ran)),
    ]
    for reason, applies in caps:
        if not applies:
            continue
        # a bundle with no level (no specification) stays without one
        l2_bundles = {
            sid: withhold_l2(b, reason) if b["level_achieved"] is not None else b
            for sid, b in l2_bundles.items()
        }
        if level_achieved is not None:
            level_achieved = "L1"
            notices.append(f"L2 is not awarded: {L2_REASON_TEXT[reason]}.")

    has_audited_commits = len(commit_res["commits"]) > 0
    commits_ok = has_audited_commits and commit_res["all_mapped"]
    l3 = (
        len(sessions_list) > 0
        and commits_ok
        and len(primary_findings) == 0
        and not has_unwired_surface
    )
    coverage_total = {
        "decisions": sum(c[0] for c in coverage.values()),
        "tool_calls": sum(c[1] for c in coverage.values()),
        "matched": sum(c[2] for c in coverage.values()),
    }
    ran = [c for c in tool_calls if not (c["decision"] is None and never_ran(c))]
    examined = [
        c for c in ran if policies_by_session.get(c["session_id"], default_policy) is not None
    ]
    display_level = level_text(
        level_achieved,
        declared=declaration is not None,
        clean=l3,
        codes=[str(f["code"]) for f in primary_findings],
        searched=(len(examined), len(ran)),
    )

    level_notices = _level_notices(
        worktree=resolved_wt,
        opens=live_opens,
        tool_calls=[c for c in tool_calls if c["session_id"] in declared_sids],
    )
    if user_commands:
        level_notices.append(
            f"{len(user_commands)} shell command(s) that the user ran with `!` are in the "
            "transcripts. No hook saw them, so L2 is not awarded; their text was searched "
            "against the deny policy and their output was not."
        )
    advisors = len(server_ran) - len(others_ran)
    if advisors:
        level_notices.append(
            f"{advisors} advisor call(s): the API ran them, so no hook decision was checked, and "
            "the reply is not searched."
        )
    if others_ran:
        level_notices.append(
            f"The API ran {len(others_ran)} other call(s) itself "
            f"({', '.join(sorted({c['name'] for c in others_ran}))}). No hook saw them, so L2 is "
            "not awarded; their inputs were searched where they say what was reached, and their "
            "replies were not."
        )
    level_notices.extend(
        f"incomplete: {f['count']} {f['type_kind']}(s) of type {f['type_name']!r} are not "
        "understood."
        for f in transcript_res["findings"]
        if f["code"] == "UNKNOWN_TRANSCRIPT_TYPE"
    )
    level_notices.append(
        "A call that is in neither the transcripts nor the hook log cannot be seen."
    )
    notices.extend(level_notices)

    body: dict[str, Any] = {
        "schema_version": CLEANROOM_AUDIT_SCHEMA_VERSION,
        "record_id": rid,
        "level_achieved": level_achieved,
        "l3": l3,
        "display_level": display_level,
        "findings": all_findings,
        "primary_finding_count": len(primary_findings),
        "supplementary_finding_count": len(similarity_scan["flags"]),
        "sessions": sessions_list,
        "commits": commit_res["commits"],
        "dispatches": dispatch_res["files"],
        "transcripts": transcript_res["transcripts"],
        "derived_read_log": derived_read_log,
        "deny_log": deny_log,
        "deny_count": len(deny_log),
        "notices": notices,
        "level_notices": level_notices,
        "calls_never_run": [
            {"session_id": c["session_id"], "tool": c["tool_name"], "tool_use_id": c["tool_use_id"]}
            for c in never_run
        ],
        "inputs": inputs,
        "hook_coverage": coverage_total,
        "spec_leak_scan": spec_leak_scan,
        "similarity_scan": similarity_scan,
        "l2_evidence_by_session": l2_bundles,
    }
    audit_sha = _sha256_canonical(body)
    result = {**body, "sha256": audit_sha}

    if persist:
        raw_bytes = (_canonical_json(body) + "\n").encode("utf-8")
        stored_sha = store.put_bytes(raw_bytes)
        if stored_sha != audit_sha:
            raise CleanroomAuditError(f"Audit blob sha mismatch: {stored_sha} != {audit_sha}")
        idx_path = cleanroom_audit_path(store, rid)
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(idx_path, result)
        result["audit_path"] = str(idx_path)

    return result
