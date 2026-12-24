"""``bth cleanroom`` CLI subcommands: session records (CR-1), policy/marker/deny-log & canary/OS layer (WP24).

Thin layer over :mod:`bathos.parity.cleanroom_session`, :mod:`bathos.parity.cleanroom_policy`,
and :mod:`bathos.parity.cleanroom_os`; the shared logic lives in :mod:`bathos.parity.cleanroom_mcp`,
so the MCP tools return the same payload.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import cyclopts

from bathos.parity.cleanroom_mcp import (
    POLICY_ERRORS,
    SESSION_ENV,
    audit_errors,
    audit_payload,
    canary_plant_payload,
    canary_verify_payload,
    error_envelope,
    open_payload,
    policy_evidence_payload,
    policy_generate_payload,
    policy_latch_payload,
    seal_payload,
    session_errors,
    spec_scan_payload,
)
from bathos.parity.cleanroom_os import (
    CANARY_EXPECTED_ERROR_NAME,
    load_canary_manifest,
    run_in_os_deny_layer,
)
from bathos.parity.cleanroom_policy import evaluate_cleanroom_hook
from bathos.parity.store import ParityStore, require_parity_store, resolve_parity_store

cleanroom_app = cyclopts.App(
    name="cleanroom",
    help="Clean-room evidence: session records (CR-1), deny policy, canary & OS layer (WP24).",
)
session_app = cyclopts.App(name="session", help="Open and seal clean-room sessions (CR-1).")
policy_app = cyclopts.App(
    name="policy",
    help="Generate clean-room deny policies, latch sessions & inspect L2 evidence (WP24).",
)
canary_app = cyclopts.App(
    name="canary",
    help="Plant and verify clean-room OS-layer canaries (WP24, probe S19).",
)

cleanroom_app.command(session_app)
cleanroom_app.command(policy_app)
cleanroom_app.command(canary_app)


def _fail(exc: Exception, *, json_out: bool) -> None:
    if json_out:
        print(json.dumps({"ok": False, **error_envelope(exc)}, sort_keys=True))
    else:
        print(f"Error: {exc}", file=sys.stderr)
    raise SystemExit(1) from None


def _warn_unguarded(role: str) -> None:
    """The self-registration guard reads the caller from the environment; say so when it cannot fire."""
    if role == "implementer" and not os.environ.get(SESSION_ENV):
        print(
            f"warning: {SESSION_ENV} is not set, so the check that an implementer session does not "
            "register or seal itself cannot run",
            file=sys.stderr,
        )


def _emit(payload: dict[str, Any], *, json_out: bool, text: str) -> None:
    print(json.dumps(payload, sort_keys=True) if json_out else text)


# --------------------------------------------------------------------------- session (CR-1)


@session_app.command(name="open")
def session_open_cmd(
    *,
    record: str,
    role: str,
    surface: str = "claude_code",
    session_id: str = "",
    dispatch_id: str = "",
    agent_id: str = "",
    model: str = "",
    segment: int = 0,
    worktree: str = "",
    prompt_file: str = "",
    prompt_author: str = "",
    prompt_author_session: str = "",
    prompt_author_dispatch: str = "",
    deny_policy_sha256: str = "",
    spec_sha256: str = "",
    upstream: Annotated[list[str] | None, cyclopts.Parameter(name="--upstream")] = None,
    opened_by_person: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Open a clean-room session on a record and print its session_key."""
    _warn_unguarded(role)
    try:
        payload = open_payload(
            record=record,
            role=role,
            surface=surface,
            session_id=session_id,
            dispatch_id=dispatch_id,
            agent_id=agent_id,
            model=model,
            segment=segment,
            worktree=worktree,
            prompt_file=prompt_file,
            prompt_author=prompt_author,
            prompt_author_session=prompt_author_session,
            prompt_author_dispatch=prompt_author_dispatch,
            deny_policy_sha256=deny_policy_sha256,
            spec_sha256=spec_sha256,
            upstream=tuple(upstream or ()),
            opened_by_person=opened_by_person,
            parity_store=parity_store,
        )
    except session_errors() as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(payload, json_out=json_out, text=payload["session_key"])


@session_app.command(name="seal")
def session_seal_cmd(
    key: str,
    *,
    record: str,
    role: str,
    segment: int,
    transcript: str,
    dispatch_records: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Seal the segment of the open named by (record, role, key, segment)."""
    _warn_unguarded(role)
    try:
        payload = seal_payload(
            key=key,
            record=record,
            role=role,
            segment=segment,
            transcript=transcript,
            dispatch_records=dispatch_records,
            parity_store=parity_store,
        )
    except session_errors() as exc:
        _fail(exc, json_out=json_out)
        return
    text = (
        f"sealed {key}"
        if payload["written"]
        else f"nothing written: {key} already sealed with this transcript"
    )
    _emit(payload, json_out=json_out, text=text)


# --------------------------------------------------------------------------- policy (WP24)


@policy_app.command(name="generate")
def policy_generate_cmd(
    *,
    record: str,
    mode: str = "enforce",
    worktree: str = "",
    output: str = "",
    write_marker: bool = False,
    upstream_checkout: Annotated[
        list[str] | None, cyclopts.Parameter(name="--upstream-checkout")
    ] = None,
    upstream_package: Annotated[
        list[str] | None, cyclopts.Parameter(name="--upstream-package")
    ] = None,
    upstream_url: Annotated[list[str] | None, cyclopts.Parameter(name="--upstream-url")] = None,
    identifying_string: Annotated[
        list[str] | None, cyclopts.Parameter(name="--identifying-string")
    ] = None,
    parity_store: str = "",
    verifier_toml_dir: str = "",
    fingerprint_store: str = "",
    package_cache: Annotated[list[str] | None, cyclopts.Parameter(name="--package-cache")] = None,
    include_default_caches: bool = True,
    surface: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Generate a deterministic clean-room deny policy TOML (and optional worktree marker)."""
    try:
        payload = policy_generate_payload(
            record=record,
            mode=mode,
            worktree=worktree,
            output=output,
            write_marker=write_marker,
            upstream_checkout=tuple(upstream_checkout or ()),
            upstream_package=tuple(upstream_package or ()),
            upstream_url=tuple(upstream_url or ()),
            identifying_string=tuple(identifying_string or ()),
            parity_store=parity_store,
            verifier_toml_dir=verifier_toml_dir,
            fingerprint_store=fingerprint_store,
            package_cache=tuple(package_cache or ()),
            include_default_caches=include_default_caches,
            surface=surface,
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(payload, json_out=json_out, text=payload["deny_policy_sha256"])


@policy_app.command(name="latch")
def policy_latch_cmd(
    *,
    session_id: str,
    worktree: str = "",
    parity_store: str = "",
    surface: str = "",
    run_probe: bool = True,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Latch `.bathos-cleanroom.toml` for *session_id* into the parity-store deny log."""
    try:
        payload = policy_latch_payload(
            session_id=session_id,
            worktree=worktree,
            parity_store=parity_store,
            surface=surface,
            run_probe=run_probe,
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    text = (
        f"latched {session_id} policy={payload['latch']['deny_policy_sha256']}"
        if payload["active"]
        else f"unmarked worktree: {session_id} unaffected"
    )
    _emit(payload, json_out=json_out, text=text)


@policy_app.command(name="hook-eval")
def policy_hook_eval_cmd(
    *,
    payload_file: str = "",
    payload_json: str = "",
    parity_store: str = "",
    surface: str = "",
    cwd: str = "",
    exit_on_deny: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Evaluate a PreToolUse hook payload against the latched/marked clean-room policy.

    Fails closed by emitting Claude Code ``PreToolUse`` deny JSON when policy/store/payload
    evaluation errors occur.
    """
    try:
        if payload_file:
            raw: str | dict[str, Any] = Path(payload_file).read_text(encoding="utf-8")
        elif payload_json:
            raw = payload_json
        else:
            raw = sys.stdin.read()

        store: ParityStore | None = None
        if parity_store:
            store, _ = require_parity_store(explicit=parity_store)
        else:
            res_store = resolve_parity_store(start_dir=Path(cwd) if cwd else None)
            if res_store.path is not None:
                store = ParityStore(res_store.path)

        res = evaluate_cleanroom_hook(
            raw,
            store=store,
            surface=surface,
            cwd=cwd or None,
        )
    except POLICY_ERRORS as exc:
        deny_specific = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"Clean-room policy hook failed closed: {exc}",
        }
        if json_out:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "active": True,
                        "allowed": False,
                        "decision": "deny",
                        "hookSpecificOutput": deny_specific,
                        **error_envelope(exc),
                    },
                    sort_keys=True,
                )
            )
        else:
            print(json.dumps({"hookSpecificOutput": deny_specific}, sort_keys=True))
        if exit_on_deny:
            raise SystemExit(1) from None
        return

    out = {
        "ok": True,
        "active": res.active,
        "allowed": res.allowed,
        "decision": res.decision.decision if res.decision else "allow",
        "matched_rule": res.decision.matched_rule if res.decision else None,
        "hookSpecificOutput": (res.hook_output or {}).get("hookSpecificOutput"),
    }
    if json_out:
        print(json.dumps(out, sort_keys=True))
    elif res.hook_output is not None:
        print(json.dumps(res.hook_output, sort_keys=True))
    if exit_on_deny and not res.allowed:
        raise SystemExit(1)


@policy_app.command(name="evidence")
def policy_evidence_cmd(
    *,
    session_id: str,
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Show the WP24 L2 evidence bundle for *session_id*."""
    try:
        payload = policy_evidence_payload(session_id=session_id, parity_store=parity_store)
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    from bathos.parity.cleanroom_policy import L2_REASON_TEXT

    text = (
        f"{session_id}: level_achieved={payload['level_achieved'] or 'none'} "
        f"enforced={payload['enforced']}"
    )
    if not payload["level_achieved"]:
        text += f": {L2_REASON_TEXT['no_declared_spec']}"
    _emit(payload, json_out=json_out, text=text)


@policy_app.command(name="exec")
def policy_exec_cmd(
    command: Annotated[list[str], cyclopts.Parameter()],
    *,
    policy: str = "",
    denied_root: Annotated[list[str] | None, cyclopts.Parameter(name="--denied-root")] = None,
    writable_root: Annotated[list[str] | None, cyclopts.Parameter(name="--writable-root")] = None,
    restrict_egress: bool = False,
    canary_manifest: str = "",
    verify_egress: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Execute a command inside the ``bwrap`` OS-level read-deny layer.

    No audit gives ``L2-os`` for it: nothing ties the sandbox to the implementer session.
    """
    try:
        roots: list[str] = list(denied_root or ())
        if policy:
            from cisternal.usage.policy_hook import load_policy

            roots.extend(load_policy(policy).denied_paths)
        manifest = load_canary_manifest(canary_manifest) if canary_manifest else None
        res = run_in_os_deny_layer(
            command,
            denied_roots=roots,
            writable_roots=tuple(writable_root or ()),
            restrict_egress=restrict_egress,
            canary_manifest=manifest,
            verify_egress=verify_egress,
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    out = {
        "ok": res.returncode == 0,
        "returncode": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "canary": res.canary.to_dict() if res.canary else None,
        "egress": res.egress.to_dict() if res.egress else None,
    }
    if json_out:
        print(json.dumps(out, sort_keys=True))
    else:
        if res.stdout:
            sys.stdout.write(res.stdout)
        if res.stderr:
            sys.stderr.write(res.stderr)
    if res.returncode != 0:
        raise SystemExit(res.returncode)


# --------------------------------------------------------------------------- canary (WP24, S19)


@canary_app.command(name="plant")
def canary_plant_cmd(
    *,
    session_id: str = "",
    policy: str = "",
    root: Annotated[list[str] | None, cyclopts.Parameter(name="--root")] = None,
    output: str = "",
    create_missing_dirs: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Plant a known canary file under each denied directory root before session start."""
    try:
        payload = canary_plant_payload(
            session_id=session_id,
            policy_path=policy,
            roots=tuple(root or ()),
            output=output,
            create_missing_dirs=create_missing_dirs,
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(
        payload,
        json_out=json_out,
        text=f"planted {len(payload['entries'])} canary file(s) (id={payload['canary_id']})",
    )


@canary_app.command(name="verify")
def canary_verify_cmd(
    *,
    manifest: str,
    expect: str = CANARY_EXPECTED_ERROR_NAME,
    use_bwrap: bool = False,
    policy: str = "",
    root: Annotated[list[str] | None, cyclopts.Parameter(name="--root")] = None,
    restrict_egress: bool = False,
    session_id: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Verify canary invisibility from top-level shell and child process (rejects EACCES).

    It tests the sandbox it runs in or starts, not an implementer session's, so it gives no L2-os.
    """
    try:
        payload = canary_verify_payload(
            manifest_path=manifest,
            expect=expect,
            use_bwrap=use_bwrap,
            policy_path=policy,
            roots=tuple(root or ()),
            restrict_egress=restrict_egress,
            session_id=session_id,
            parity_store=parity_store,
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(
        payload,
        json_out=json_out,
        text=f"canary passed={payload['passed']} top={payload['top_level_passed']} child={payload['child_process_passed']} "
        "(tests its own sandbox, not the session's: no L2-os)",
    )
    if not payload["passed"]:
        raise SystemExit(1)


# --------------------------------------------------------------------------- audit & spec-scan (WP25)


def _audit_text(payload: dict[str, Any]) -> str:
    """The level, the values audited, then each sentence that says what a lower label is missing."""
    from bathos.parity.cleanroom_audit import SEARCH_IS_SEPARATE

    cov = payload["hook_coverage"]
    used = payload["inputs"]
    policies = sorted({str(v) for v in used["policy_sha256_by_session"].values() if v})
    lines = [
        f"record={payload['record_id']} level: {payload['display_level']}",
        SEARCH_IS_SEPARATE,
        f"findings={payload['primary_finding_count']} denies={payload['deny_count']} "
        f"({cov['decisions']} hook decisions for {cov['tool_calls']} tool calls, "
        f"{cov['matched']} matched)",
        *(f"beside the level: {n}" for n in payload["level_notices"]),
        f"audited: base_commit={used['base_commit']} impl_paths={','.join(used['impl_paths'])} "
        f"policy_sha256={','.join(policies)} spec_sha256={used['spec_sha256']} "
        f"worktree={used['worktree']} upstream_checkout={used['upstream_checkout']}",
    ]
    lines.extend(
        f"{f['code']}: {f['message']}" for f in payload["findings"] if not f["supplementary"]
    )
    lines.extend(f"note: {n}" for n in payload["notices"] if n not in payload["level_notices"])
    return "\n".join(lines)


@cleanroom_app.command(name="audit")
def audit_cmd(
    record: str,
    *,
    parity_store: str = "",
    project_root: str = "",
    worktree: str = "",
    impl_path: Annotated[list[str] | None, cyclopts.Parameter(name="--impl-path")] = None,
    policy: str = "",
    upstream_checkout: str = "",
    upstream_file: Annotated[list[str] | None, cyclopts.Parameter(name="--upstream-file")] = None,
    upstream_identifier: Annotated[
        list[str] | None, cyclopts.Parameter(name="--upstream-identifier")
    ] = None,
    spec: str = "",
    discrepancies: str = "",
    dispatch_record: Annotated[
        list[str] | None, cyclopts.Parameter(name="--dispatch-record")
    ] = None,
    transcript: Annotated[list[str] | None, cyclopts.Parameter(name="--transcript")] = None,
    transcript_archive_dir: str = "",
    base_commit: str = "",
    no_persist: bool = False,
    require_l3: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Audit a clean-room parity record across git, dispatch, and transcript collectors (WP25).

    ``--require-l3`` exits 1 unless the transcript search is clean. The search is separate from
    the L levels.
    """
    try:
        payload = audit_payload(
            record_id=record,
            parity_store=parity_store,
            project_root=project_root,
            worktree=worktree,
            impl_paths=tuple(impl_path or ()),
            policy_path=policy,
            upstream_checkout=upstream_checkout,
            upstream_files=tuple(upstream_file or ()),
            upstream_identifiers=tuple(upstream_identifier or ()),
            spec_path=spec,
            discrepancies_path=discrepancies,
            dispatch_records=tuple(dispatch_record or ()),
            transcript_paths=tuple(transcript or ()),
            transcript_archive_dir=transcript_archive_dir,
            base_commit=base_commit,
            persist=not no_persist,
        )
    except audit_errors() as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(
        payload,
        json_out=json_out,
        text=_audit_text(payload),
    )
    if require_l3 and not payload["l3"]:
        raise SystemExit(1)


@cleanroom_app.command(name="spec-scan")
def spec_scan_cmd(
    *,
    spec: str = "",
    discrepancies: str = "",
    upstream_root: str = "",
    upstream_file: Annotated[list[str] | None, cyclopts.Parameter(name="--upstream-file")] = None,
    upstream_identifier: Annotated[
        list[str] | None, cyclopts.Parameter(name="--upstream-identifier")
    ] = None,
    fail_on_flags: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Scan a functional spec & redacted discrepancy view for upstream leaks before spec_sha256 is fixed (WP25)."""
    try:
        payload = spec_scan_payload(
            spec_path=spec,
            discrepancies_path=discrepancies,
            upstream_root=upstream_root,
            upstream_files=tuple(upstream_file or ()),
            upstream_identifiers=tuple(upstream_identifier or ()),
        )
    except POLICY_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(
        payload,
        json_out=json_out,
        text=f"clean={payload['clean']} unadjudicated={payload['unadjudicated_count']} total={len(payload['flags'])}",
    )
    if fail_on_flags and not payload["clean"]:
        raise SystemExit(1)
