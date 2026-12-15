"""Clean-room MCP tool bodies and shared CLI/MCP payload helpers (spec 261209 CR-1, WP24).

``bathos.mcp`` registers the tools and delegates here. The ``*_payload`` functions hold the logic
shared with ``bth cleanroom`` CLI subcommands: they return the success payload or raise. The tool
bodies turn a raise into the MCP envelope ``{"error", "error_code"}``, with codes from
:data:`bathos.errors.EXCEPTION_TO_CODE`.

Limit on file arguments (``prompt_file``, ``transcript``, ``dispatch_records``, ``worktree``): they are
paths on the server, chosen by the caller, so the tools are for trusted callers only.

``opened_by``: a person (``opened_by_person``), else the session in ``caller_session_id``, else the
server process's ``CLAUDE_CODE_SESSION_ID``. With none of them the call is refused.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bathos.errors import (
    EXCEPTION_TO_CODE,
    BathosErrorCode,
    CleanroomCanaryError,
    CleanroomDenyLogError,
    CleanroomMarkerError,
    CleanroomPolicyError,
    CleanroomSandboxError,
    ParityStoreError,
)
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_git import CleanroomGitError
from bathos.parity.cleanroom_os import (
    CANARY_EXPECTED_ERROR_NAME,
    load_canary_manifest,
    plant_canaries,
    run_in_os_deny_layer,
    save_canary_manifest,
    verify_canary_in_session,
)
from bathos.parity.cleanroom_policy import (
    build_l2_evidence_bundle,
    generate_cleanroom_policy,
    latch_cleanroom_session,
    load_session_latch,
    record_canary_result_in_log,
    record_egress_probe_in_log,
    run_session_start_probe,
    write_cleanroom_marker,
)
from bathos.parity.cleanroom_session import (
    CleanroomSessionError,
    open_session,
    seal_session,
    session_key,
)
from bathos.parity.judgement import JudgementActor
from bathos.parity.ledger import ParityLedgerError
from bathos.parity.store import (
    ParityStore,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
)

SESSION_ENV = "CLAUDE_CODE_SESSION_ID"

#: Every failure a session command or tool can meet.
SESSION_ERRORS = (
    CleanroomSessionError,
    CleanroomGitError,
    ParityLedgerError,
    ParityStoreError,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    OSError,
    ValueError,
)

#: Every failure a WP24 policy, marker, canary, or OS-layer command or tool can meet.
POLICY_ERRORS = (
    CleanroomPolicyError,
    CleanroomMarkerError,
    CleanroomCanaryError,
    CleanroomSandboxError,
    CleanroomDenyLogError,
    ParityStoreError,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    OSError,
    ValueError,
)


def caller_session(explicit: str = "") -> str:
    """The calling session's id: *explicit*, else the environment."""
    return explicit or os.environ.get(SESSION_ENV, "")


def _file_sha256(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise CleanroomSessionError(
            "invalid_input", f"cannot read prompt file {path}: {exc}"
        ) from exc


def _opened_by(person: str, caller: str) -> JudgementActor:
    if person:
        return JudgementActor(kind="person", name=person)
    if caller:
        return JudgementActor(kind="agent", name="session", session_id=caller)
    raise CleanroomSessionError(
        "invalid_input",
        f"opened_by is unknown: pass --opened-by-person NAME, or run inside a session with {SESSION_ENV} set",
    )


def _prompt_author(person: str, session: str, dispatch: str) -> JudgementActor | None:
    """The prompt author as an actor: a person, or the session (and dispatch) that wrote the prompt.

    Exactly one form may be given. Neither gives ``None`` (``open_session`` refuses that for an
    implementer).
    """
    if person and (session or dispatch):
        raise CleanroomSessionError(
            "invalid_input",
            "prompt author: give a person (--prompt-author) or a session "
            "(--prompt-author-session), not both",
        )
    if dispatch and not session:
        raise CleanroomSessionError(
            "invalid_input", "--prompt-author-dispatch needs --prompt-author-session"
        )
    if person:
        return JudgementActor(kind="person", name=person)
    if session:
        return JudgementActor(
            kind="agent", name="session", session_id=session, dispatch_id=dispatch
        )
    return None


def open_payload(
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
    upstream: Sequence[str] = (),
    opened_by_person: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Run ``open`` and return ``{"ok", "event", "session_key", "record_id", "role", "segment"}``.

    ``prompt_author`` is a person's name; ``prompt_author_session`` (with an optional
    ``prompt_author_dispatch``) names the session that wrote the prompt. Give one form, not both.
    """
    caller = caller_session(caller_session_id)
    opened_by = _opened_by(opened_by_person, caller)
    author = _prompt_author(prompt_author, prompt_author_session, prompt_author_dispatch)
    prompt_sha = _file_sha256(prompt_file) if prompt_file else ""
    store, _res = require_parity_store(explicit=parity_store or None)
    pair = SessionPair(session_id, dispatch_id)
    open_session(
        store,
        record_id=record,
        role=role,
        surface=surface,
        pair=pair,
        agent_id=agent_id,
        model=model,
        opened_by=opened_by,
        segment=segment,
        worktree=Path(worktree) if worktree else None,
        prompt_sha256=prompt_sha,
        prompt_author=author,
        deny_policy_sha256=deny_policy_sha256,
        spec_sha256=spec_sha256,
        upstreams=tuple(upstream),
        caller_session_id=caller,
    )
    return {
        "ok": True,
        "event": "open",
        "session_key": session_key(surface, pair),
        "record_id": record,
        "role": role,
        "segment": segment,
    }


def seal_payload(
    *,
    key: str,
    record: str,
    role: str,
    segment: int,
    transcript: str,
    dispatch_records: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Run ``seal``. ``written`` is false for a repeat seal that adds nothing."""
    store, _res = require_parity_store(explicit=parity_store or None)
    entry = seal_session(
        store,
        record_id=record,
        role=role,
        key=key,
        segment=segment,
        transcript=Path(transcript),
        dispatch_records=Path(dispatch_records) if dispatch_records else None,
        caller_session_id=caller_session(caller_session_id),
    )
    return {
        "ok": True,
        "event": "seal",
        "written": entry is not None,
        "session_key": key,
        "record_id": record,
        "role": role,
        "segment": segment,
    }


# --------------------------------------------------------------------------- WP24 policy/canary helpers


def policy_generate_payload(
    *,
    record: str,
    mode: str = "enforce",
    worktree: str = "",
    output: str = "",
    write_marker: bool = False,
    upstream_checkout: Sequence[str] = (),
    upstream_package: Sequence[str] = (),
    upstream_url: Sequence[str] = (),
    identifying_string: Sequence[str] = (),
    parity_store: str = "",
    verifier_toml_dir: str = "",
    fingerprint_store: str = "",
    package_cache: Sequence[str] = (),
    include_default_caches: bool = True,
    surface: str = "",
) -> dict[str, Any]:
    """Generate a deterministic clean-room deny policy (and optional marker & store blob)."""
    resolved_store_root: Path | None = None
    store_obj: ParityStore | None = None
    if parity_store:
        store_obj, _ = require_parity_store(explicit=parity_store)
        resolved_store_root = store_obj.root

    out_path = Path(output).expanduser().resolve() if output else None
    wt_path = Path(worktree).expanduser().resolve() if worktree else None
    marker_target = (wt_path / ".bathos-cleanroom.toml") if wt_path is not None else None

    generated = generate_cleanroom_policy(
        record_id=record,
        mode=mode,
        worktree=wt_path,
        upstream_checkouts=upstream_checkout,
        upstream_packages=upstream_package,
        upstream_urls=upstream_url,
        identifying_strings=identifying_string,
        parity_store_root=resolved_store_root,
        verifier_only_toml_dir=verifier_toml_dir or None,
        fingerprint_store_root=fingerprint_store or None,
        package_caches=package_cache,
        include_default_caches=include_default_caches,
        marker_path=marker_target,
        policy_path=out_path,
    )

    written_policy = ""
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(generated.toml_text, encoding="utf-8")
        written_policy = str(out_path)

    if store_obj is not None:
        store_obj.put_bytes(generated.toml_text.encode("utf-8"))

    written_marker = ""
    if write_marker:
        if wt_path is None:
            raise CleanroomMarkerError("--write-marker requires --worktree")
        mpath = write_cleanroom_marker(
            wt_path,
            record_id=record,
            deny_policy_sha256=generated.sha256,
            mode=mode,
            policy_path=written_policy,
            parity_store=str(resolved_store_root) if resolved_store_root else "",
            surface=surface,
        )
        written_marker = str(mpath)

    return {
        "ok": True,
        "record_id": record,
        "mode": generated.policy.mode,
        "deny_policy_sha256": generated.sha256,
        "policy_path": written_policy,
        "marker_path": written_marker,
        "denied_paths": list(generated.policy.denied_paths),
        "write_denied_paths": list(generated.policy.write_denied_paths),
        "denied_urls": list(generated.policy.denied_urls),
        "identifying_strings": list(generated.policy.identifying_strings),
        "verifier_roots": dict(generated.verifier_roots),
        "toml_text": generated.toml_text,
    }


def policy_latch_payload(
    *,
    session_id: str,
    worktree: str = "",
    parity_store: str = "",
    surface: str = "claude_code",
    run_probe: bool = True,
    surface_wired: bool | None = None,
) -> dict[str, Any]:
    """Latch the worktree's `.bathos-cleanroom.toml` policy for *session_id* and optionally run the probe."""
    store, _ = require_parity_store(explicit=parity_store or None)
    latch = latch_cleanroom_session(
        session_id,
        worktree=worktree or None,
        cwd=None if worktree else os.getcwd(),
        store=store,
        surface=surface,
    )
    if latch is None:
        return {
            "ok": True,
            "active": False,
            "session_id": session_id,
            "latch": None,
            "probe_read": None,
        }

    probe_dict: dict[str, Any] | None = None
    if run_probe:
        probe = run_session_start_probe(
            session_id,
            store=store,
            surface=latch.surface,
            surface_wired=surface_wired,
        )
        probe_dict = {
            "passed": probe.passed,
            "logged": probe.logged,
            "surface_wired": probe.surface_wired,
            "mode": probe.mode,
            "decision": probe.decision,
            "target_path": probe.target_path,
            "matched_rule": probe.matched_rule,
            "deny_policy_sha256": probe.deny_policy_sha256,
        }
    return {
        "ok": True,
        "active": True,
        "session_id": session_id,
        "latch": latch.to_dict(),
        "probe_read": probe_dict,
    }


def canary_plant_payload(
    *,
    session_id: str = "",
    policy_path: str = "",
    roots: Sequence[str] = (),
    output: str = "",
    create_missing_dirs: bool = False,
) -> dict[str, Any]:
    """Plant canary files under each denied root before session start."""
    denied_roots: list[str] = list(roots)
    if policy_path:
        from cisternal.usage.policy_hook import load_policy

        pol = load_policy(policy_path)
        denied_roots.extend(pol.denied_paths)

    manifest = plant_canaries(
        denied_roots,
        canary_id=session_id,
        create_missing_dirs=create_missing_dirs,
    )
    out_path = ""
    if output:
        out_path = str(save_canary_manifest(manifest, output))
    return {
        "ok": True,
        "manifest_path": out_path,
        **manifest.to_dict(),
    }


def canary_verify_payload(
    *,
    manifest_path: str,
    expect: str = CANARY_EXPECTED_ERROR_NAME,
    use_bwrap: bool = False,
    policy_path: str = "",
    roots: Sequence[str] = (),
    restrict_egress: bool = False,
    session_id: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Verify canary invisibility (absent from listing AND ENOENT on open) from shell & child."""
    manifest = load_canary_manifest(manifest_path)

    egress_dict: dict[str, Any] | None = None
    if use_bwrap:
        denied_roots: list[str] = [e.root for e in manifest.entries]
        denied_roots.extend(roots)
        if policy_path:
            from cisternal.usage.policy_hook import load_policy

            denied_roots.extend(load_policy(policy_path).denied_paths)
        os_res = run_in_os_deny_layer(
            ["/bin/true"],
            denied_roots=denied_roots,
            restrict_egress=restrict_egress,
            canary_manifest=manifest,
            expect_canary=expect,
            verify_egress=True,
        )
        assert os_res.canary is not None
        canary_res = os_res.canary
        if os_res.egress is not None:
            egress_dict = os_res.egress.to_dict()
    else:
        canary_res = verify_canary_in_session(
            manifest,
            expect=expect,
            os_layer_active=False,
            mechanism="none",
        )

    if session_id and parity_store:
        store, _ = require_parity_store(explicit=parity_store)
        latch = load_session_latch(store, session_id)
        if latch is not None:
            record_canary_result_in_log(
                store,
                session_id=session_id,
                record_id=latch.record_id,
                deny_policy_sha256=latch.deny_policy_sha256,
                surface=latch.surface,
                mode=latch.mode,
                passed=canary_res.passed,
                top_level_passed=canary_res.top_level_passed,
                child_process_passed=canary_res.child_process_passed,
                os_layer_active=canary_res.os_layer_active,
                mechanism=canary_res.mechanism,
                failures=canary_res.failures,
            )
            if egress_dict is not None:
                record_egress_probe_in_log(
                    store,
                    session_id=session_id,
                    record_id=latch.record_id,
                    deny_policy_sha256=latch.deny_policy_sha256,
                    surface=latch.surface,
                    mode=latch.mode,
                    restricted=bool(egress_dict["restricted"]),
                    denied=bool(egress_dict["denied"]),
                    target_url=str(egress_dict["target_url"]),
                    detail=str(egress_dict.get("detail") or ""),
                )

    return {
        "ok": True,
        **canary_res.to_dict(),
        "egress": egress_dict,
    }


def policy_evidence_payload(
    *,
    session_id: str,
    parity_store: str = "",
    surface_wired: bool | None = None,
    os_layer_active: bool | None = None,
) -> dict[str, Any]:
    """Compute the WP24 L2 evidence bundle for *session_id* from the parity store."""
    store, _ = require_parity_store(explicit=parity_store or None)
    bundle = build_l2_evidence_bundle(
        store,
        session_id=session_id,
        surface_wired=surface_wired,
        os_layer_active=os_layer_active,
    )
    return {"ok": True, **bundle}


def error_envelope(exc: Exception) -> dict[str, Any]:
    """``{"error", "error_code"}``, plus ``refusal_code`` for a session refusal.

    ``error_code`` is the registry's code for the exception class (``invalid_param`` for every
    ``CleanroomSessionError``); ``refusal_code`` is the refusal's own code, such as
    ``CLEANROOM_ACTOR_CONFLICT``, so a caller can branch on it.
    """
    code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
    envelope: dict[str, Any] = {"error": str(exc), "error_code": code.value}
    if isinstance(exc, CleanroomSessionError):
        envelope["refusal_code"] = exc.code
    return envelope


def cleanroom_session_open(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_open``: the ``open`` payload or the error envelope."""
    try:
        return open_payload(**kwargs)
    except SESSION_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_session_seal(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_seal``: the ``seal`` payload or the error envelope."""
    try:
        return seal_payload(**kwargs)
    except SESSION_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_policy_generate(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_policy_generate``."""
    try:
        return policy_generate_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_policy_latch(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_policy_latch``."""
    try:
        return policy_latch_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_canary_plant(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_canary_plant``."""
    try:
        return canary_plant_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_canary_verify(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_canary_verify``."""
    try:
        return canary_verify_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_policy_evidence(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_policy_evidence``."""
    try:
        return policy_evidence_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)
