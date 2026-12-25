"""Clean-room MCP tool bodies and shared CLI/MCP payload helpers (spec 261209 CR-1, WP24).

``bathos.mcp`` registers the tools and delegates here. The ``*_payload`` functions hold the logic
shared with ``bth cleanroom`` CLI subcommands: they return the success payload or raise. The tool
bodies turn a raise into the MCP envelope ``{"error", "error_code"}``, with codes from
:data:`bathos.errors.EXCEPTION_TO_CODE`.

Runtime policy/canary/hook paths avoid importing ``pyarrow`` (session ledger imports are
deferred to session commands/tools).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.errors import (
    EXCEPTION_TO_CODE,
    BathosErrorCode,
    CleanroomAuditError,
    CleanroomCanaryError,
    CleanroomDenyLogError,
    CleanroomMarkerError,
    CleanroomPolicyError,
    CleanroomSandboxError,
    ParityStoreError,
)
from bathos.parity.cleanroom_os import (
    CANARY_EXPECTED_ERROR_NAME,
    load_canary_manifest,
    plant_canaries,
    run_in_os_deny_layer,
    save_canary_manifest,
    verify_canary_in_session,
)
from bathos.parity.cleanroom_policy import (
    _atomic_write_text,
    build_l2_evidence_bundle,
    find_cleanroom_marker,
    generate_cleanroom_policy,
    latch_cleanroom_session,
    load_cleanroom_marker,
    load_session_latch,
    record_canary_result_in_log,
    record_egress_probe_in_log,
    run_session_start_probe,
    write_cleanroom_marker,
)
from bathos.parity.store import (
    ParityStore,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
    resolve_parity_store,
)

if TYPE_CHECKING:
    from bathos.parity.judgement import JudgementActor

SESSION_ENV = "CLAUDE_CODE_SESSION_ID"

#: Every failure a WP24 policy, marker, canary, or OS-layer command or tool can meet.
POLICY_ERRORS = (
    CleanroomAuditError,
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


def session_errors() -> tuple[type[Exception], ...]:
    """Return exception classes raised by CR-1 session commands (lazy-loads ledger/pyarrow)."""
    from bathos.parity.cleanroom_git import CleanroomGitError
    from bathos.parity.cleanroom_session import CleanroomSessionError
    from bathos.parity.ledger import ParityLedgerError

    return (
        CleanroomSessionError,
        CleanroomGitError,
        ParityLedgerError,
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
    from bathos.parity.cleanroom_session import CleanroomSessionError

    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise CleanroomSessionError(
            "invalid_input", f"cannot read prompt file {path}: {exc}"
        ) from exc


def _opened_by(person: str, caller: str) -> JudgementActor:
    from bathos.parity.cleanroom_session import CleanroomSessionError
    from bathos.parity.judgement import JudgementActor

    if person:
        return JudgementActor(kind="person", name=person)
    if caller:
        return JudgementActor(kind="agent", name="session", session_id=caller)
    raise CleanroomSessionError(
        "invalid_input",
        f"opened_by is unknown: pass --opened-by-person NAME, or run inside a session with {SESSION_ENV} set",
    )


def _prompt_author(person: str, session: str, dispatch: str) -> JudgementActor | None:
    """The prompt author as an actor: a person, or the session (and dispatch) that wrote the prompt."""
    from bathos.parity.cleanroom_session import CleanroomSessionError
    from bathos.parity.judgement import JudgementActor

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
    """Run ``open`` and return ``{"ok", "event", "session_key", "record_id", "role", "segment"}``."""
    from bathos.parity.cleanroom_evidence import SessionPair
    from bathos.parity.cleanroom_session import open_session, session_key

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
    from bathos.parity.cleanroom_session import seal_session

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


def _lookup_declaration_for_policy(
    store: ParityStore | None,
    record_id: str,
) -> Mapping[str, Any] | None:
    if store is None or not (store.root / "ledger").is_dir():
        return None
    from bathos.parity.cleanroom_session import CleanroomSessionError, current_declaration

    try:
        decl, _sha, _pk = current_declaration(store, record_id)
    except CleanroomSessionError:
        return None
    return decl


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
    else:
        res = resolve_parity_store(start_dir=Path(worktree) if worktree else None)
        if res.path is not None:
            store_obj = ParityStore(res.path)
            resolved_store_root = store_obj.root

    out_path = Path(output).expanduser().resolve() if output else None
    wt_path = Path(worktree).expanduser().resolve() if worktree else None
    marker_target = (wt_path / ".bathos-cleanroom.toml") if wt_path is not None else None
    declaration = _lookup_declaration_for_policy(store_obj, record)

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
        declaration=declaration,
    )

    written_policy = ""
    if out_path is not None:
        _atomic_write_text(out_path, generated.toml_text)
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
    surface: str = "",
    run_probe: bool = True,
) -> dict[str, Any]:
    """Latch the worktree's `.bathos-cleanroom.toml` policy for *session_id* and optionally run the probe."""
    start_dir = Path(worktree) if worktree else None
    marker_file = find_cleanroom_marker(start_dir)
    if marker_file is None:
        return {
            "ok": True,
            "active": False,
            "session_id": session_id,
            "latch": None,
            "probe_read": None,
        }

    marker = load_cleanroom_marker(marker_file)
    if parity_store:
        store, _ = require_parity_store(explicit=parity_store)
    else:
        res = resolve_parity_store(start_dir=start_dir)
        if res.path is not None:
            store = ParityStore(res.path)
        elif marker.parity_store is not None:
            store = ParityStore(marker.parity_store)
        else:
            store, _ = require_parity_store(start_dir=start_dir)

    latch = latch_cleanroom_session(
        session_id,
        worktree=worktree or None,
        cwd=None if worktree else os.getcwd(),
        store=store,
        surface=surface,
    )
    assert latch is not None

    probe_dict: dict[str, Any] | None = None
    if run_probe:
        probe = run_session_start_probe(
            session_id,
            store=store,
            surface=latch.surface,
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
        denied_roots: list[str] = [e.root if e.planted else e.canary_path for e in manifest.entries]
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
) -> dict[str, Any]:
    """Compute the WP24 L2 evidence bundle for *session_id* from the parity store."""
    store, _ = require_parity_store(explicit=parity_store or None)
    bundle = build_l2_evidence_bundle(
        store,
        session_id=session_id,
    )
    from bathos.parity.cleanroom_audit import record_lacks_spec

    if not bundle["record_id"] or record_lacks_spec(store, bundle["record_id"]):
        bundle = {
            **bundle,
            "level_achieved": None,
            "enforced": False,
            "proves": [],
            "reasons": [*bundle["reasons"], "no_declared_spec"],
        }
    return {"ok": True, **bundle}


def error_envelope(exc: Exception) -> dict[str, Any]:
    """``{"error", "error_code"}``, plus ``refusal_code`` for a session refusal."""
    code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
    envelope: dict[str, Any] = {"error": str(exc), "error_code": code.value}
    if type(exc).__name__ == "CleanroomSessionError" and hasattr(exc, "code"):
        envelope["refusal_code"] = str(getattr(exc, "code"))
    return envelope


def cleanroom_session_open(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_open``: the ``open`` payload or the error envelope."""
    try:
        return open_payload(**kwargs)
    except session_errors() as exc:
        return error_envelope(exc)


def cleanroom_session_seal(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_seal``: the ``seal`` payload or the error envelope."""
    try:
        return seal_payload(**kwargs)
    except session_errors() as exc:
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


def _load_discrepancy_doc(path: Path | str | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        raise CleanroomAuditError(f"Discrepancies file not found: {p}")
    raw = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".toml":
        import tomllib

        data = tomllib.loads(raw)
    else:
        import json

        data = json.loads(raw)
    if not isinstance(data, Mapping):
        raise CleanroomAuditError(f"Discrepancies file {p} must contain a mapping")
    return dict(data)


def audit_payload(
    *,
    record_id: str,
    parity_store: str = "",
    project_root: str = "",
    worktree: str = "",
    impl_paths: Sequence[str] = (),
    policy_path: str = "",
    upstream_checkout: str = "",
    upstream_files: Sequence[str] = (),
    upstream_identifiers: Sequence[str] = (),
    spec_path: str = "",
    spec_text: str = "",
    discrepancies_path: str = "",
    dispatch_records: Sequence[str] = (),
    transcript_paths: Sequence[str] = (),
    transcript_archive_dir: str = "",
    base_commit: str = "",
    persist: bool = True,
    start_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the WP25 clean-room trace audit (transcript search), derived read log, and scans."""
    from bathos.parity.cleanroom_audit import audit_cleanroom_record

    eff_start = (
        start_dir
        or (Path(worktree).expanduser().resolve() if worktree else None)
        or (Path(project_root).expanduser().resolve() if project_root else None)
    )
    store, _ = require_parity_store(explicit=parity_store or None, start_dir=eff_start)
    disc_doc = _load_discrepancy_doc(discrepancies_path) if discrepancies_path else None
    result = audit_cleanroom_record(
        record_id,
        store=store,
        worktree=worktree or None,
        impl_paths=impl_paths,
        policy_path=policy_path or None,
        upstream_checkout=upstream_checkout or None,
        upstream_files=upstream_files,
        upstream_identifiers=upstream_identifiers,
        spec_text=spec_text,
        spec_path=spec_path or None,
        discrepancy_doc=disc_doc,
        discrepancies_path=discrepancies_path or None,
        dispatch_records=dispatch_records,
        transcript_paths=transcript_paths,
        transcript_archive_dir=transcript_archive_dir or None,
        base_commit=base_commit,
        persist=persist,
    )
    return {"ok": True, **result}


def spec_scan_payload(
    *,
    spec_path: str = "",
    spec_text: str = "",
    discrepancies_path: str = "",
    upstream_root: str = "",
    upstream_files: Sequence[str] = (),
    upstream_identifiers: Sequence[str] = (),
    adjudications: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Run the deterministic WP25 spec & redacted-discrepancy leak scan (A24)."""
    from bathos.parity.cleanroom_audit import scan_spec_leaks

    resolved_spec = spec_text
    if not resolved_spec and spec_path:
        sp = Path(spec_path)
        if not sp.is_file():
            raise CleanroomAuditError(f"Spec file not found: {sp}")
        resolved_spec = sp.read_text(encoding="utf-8")
    disc_doc = _load_discrepancy_doc(discrepancies_path) if discrepancies_path else None
    scan = scan_spec_leaks(
        spec_text=resolved_spec,
        discrepancy_doc=disc_doc,
        upstream_root=upstream_root or None,
        upstream_files=upstream_files,
        upstream_identifiers=upstream_identifiers,
        adjudications=adjudications,
    )
    return {"ok": True, **scan}


def audit_errors() -> tuple[type[Exception], ...]:
    """Errors that ``cleanroom audit`` commands and tools turn into clean failures."""
    from bathos.parity.ledger import ParityLedgerError

    return (*POLICY_ERRORS, ParityLedgerError)


def cleanroom_audit(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_audit`` (WP25)."""
    try:
        return audit_payload(**kwargs)
    except audit_errors() as exc:
        return error_envelope(exc)


def cleanroom_spec_scan(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_spec_scan`` (WP25)."""
    try:
        return spec_scan_payload(**kwargs)
    except POLICY_ERRORS as exc:
        return error_envelope(exc)
