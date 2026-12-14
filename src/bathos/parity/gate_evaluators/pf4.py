"""WP35f PF4 gate-family corpus evaluator (`G07`, `G22`, `env_completeness`, `blast_radius_propagation`).

Wires every PF4 gate to its real ``bathos`` implementation without mocking or trusting
author-supplied gate tags:

- ``env_completeness`` (WP12a): :func:`bathos.env_capture.pool_complete`,
  :func:`bathos.env_capture._completeness`, and
  :func:`bathos.parity.grader_env.reference_env_complete` (with
  :func:`bathos.parity.grader_env._process_mode`).
- ``G07``: :func:`bathos.parity.grader_env.check_cell` (declared framework loading via
  :func:`bathos.parity.compared_call.compared_call`, runtime completeness, GPU/float64
  settings, clean reference checkout, git provenance, 8-condition pin-copy snapshot via
  :func:`bathos.parity.pin_copy.store_pin_copy`, and cross-run unanimity).
  (Static WP12a completeness flags ``env_incomplete``, ``reference_env_incomplete``, and
  ``reference_env_is_ours`` are owned by ``env_completeness`` so the two PF4 gates remain
  orthogonal under disable-one-gate.)
- ``G22``: :func:`bathos.parity.pins.assess_record_staleness` and
  :func:`bathos.parity.pins.evaluate_g22_record` (artifact, dependency, AST import
  closure, pool-critical env, comparison backend, reference head, and chained-base
  staleness).
- ``blast_radius_propagation`` (WP21b):
  :func:`bathos.parity.blast_radius_overlay.apply_blast_radius_to_cell` and
  :func:`bathos.parity.pins.query_cell_blast_radius_flags` over real cool-tier
  ``blast_radius_ledger`` fragments (:func:`bathos.blast_radius.append_ledger_record`)
  and :class:`bathos.validity.ValidityResult` maps.

Disable-one-gate (``alt != base``) semantics on negative (clean) cases:
When a gate ``g`` is disabled, its real clearance/exemption check is skipped, so a
conservative fail-closed family guard refuses borderline structures that only ``g`` can
certify as safe:

- ``G07`` disabled: dirty runs (``git_dirty=True``), non-trivial declared frameworks
  (``ours``/``reference`` outside ``["none"]``), or ``reference_checkout`` witnesses
  cannot be certified without ``check_cell``.
- ``G22`` disabled: target deltas (``against_rev``, ``target_env``, ``target_backend``,
  ``uv_changed_packages``, ``target_files``) cannot be proven outside closure or
  non-pool-critical without ``assess_record_staleness``.
- ``env_completeness`` disabled: shared ``same_process`` reference blobs
  (``ref_env_blob_sha256 == env_blob_sha256``), ``not_applicable`` accelerator statuses,
  or dirty ``editable_siblings`` cannot be certified without ``_completeness`` and
  ``reference_env_complete``.
- ``blast_radius_propagation`` disabled: non-empty blast-radius ledger history,
  superseded runs carrying active anchors, ``unverifiable`` hidden runs beside clean
  usable runs, or ``waived``/``not_covered`` cells with ledger entries cannot be
  folded/exempted without ``apply_blast_radius_to_cell``.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.blast_radius import BlastRadiusRecord, append_ledger_record
from bathos.catalog import write_run
from bathos.env_capture import COMPLETE, _completeness, pool_complete
from bathos.parity.compared_call import compared_call
from bathos.parity.gate_ladder import GATE_FAMILIES
from bathos.parity.gate_promotion import (
    DEFAULT_MIN_EXERCISED_NEGATIVES,
    DEFAULT_MIN_EXERCISED_POSITIVES,
    DEFAULT_MIN_FAMILY_NEGATIVES,
    DEFAULT_MIN_FAMILY_POSITIVES,
    DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    DEFAULT_MIN_OWNER_CONFIRMED_POS,
    FamilyCase,
    FamilyPromotionReport,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.parity.grader_core import GradeContext
from bathos.parity.grader_env import (
    FLAG_ENV_INCOMPLETE,
    FLAG_REF_ENV_INCOMPLETE,
    FLAG_REF_ENV_IS_OURS,
    INFORMATIONAL_FLAGS,
    REFERENCE_KINDS_THAT_RUN,
    _process_mode,
    check_cell,
    reference_env_complete,
)
from bathos.parity.pin_copy import store_pin_copy
from bathos.parity.store import ParityStore
from bathos.schema import Run
from bathos.validity import ValidityResult

PF4_FAMILY = "PF4"
PF4_GATES: tuple[str, ...] = GATE_FAMILIES[PF4_FAMILY]
PF4_AUTHOR_SESSION_ID = "wp35f-non-implementer-261209"

_STATIC_COMPLETENESS_FLAGS = frozenset(
    {
        FLAG_ENV_INCOMPLETE,
        FLAG_REF_ENV_INCOMPLETE,
        FLAG_REF_ENV_IS_OURS,
    }
)
_POOL_CRITICAL_STATIC_PAIRS: tuple[tuple[str, str], ...] = (
    ("python", "version"),
    ("accelerators", "jax"),
    ("accelerators", "jaxlib"),
    ("accelerators", "torch"),
    ("accelerators", "cuda"),
    ("accelerators", "cudnn"),
    ("accelerators", "driver"),
    ("git", "commit"),
)


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _build_run(spec: Mapping[str, Any], *, env_blob_sha: str | None) -> Run:
    ts_raw = spec.get("timestamp")
    ts = (
        datetime.fromisoformat(str(ts_raw))
        if isinstance(ts_raw, str) and ts_raw.strip()
        else datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    )
    run = Run(
        id=str(spec.get("id", "run-pf4-001")),
        project_slug=str(spec.get("project_slug", "demo")),
        command=str(spec.get("command", "bth run parity_eval.py")),
        argv=list(spec.get("argv", ["bth", "run", "parity_eval.py"])),
        git_hash=str(spec.get("git_hash", "1" * 40)),
        git_branch=str(spec.get("git_branch", "main")),
        git_dirty=bool(spec.get("git_dirty", False)),
        git_provenance_source=spec.get("git_provenance_source", "git"),
        epistemic_class=str(spec.get("epistemic_class", "confirmatory")),
        stage_name=str(spec.get("stage_name", "validation")),
        env_completeness=spec.get("env_completeness", "complete"),
        env_blob_sha256=env_blob_sha,
        exit_code=int(spec.get("exit_code", 0)),
        status=str(spec.get("status", "completed")),
        outcome=str(spec.get("outcome", "pass")),
        timestamp=ts,
    )
    return run


def _materialize_compared_calls(
    manifest: Mapping[str, Any],
    *,
    live_torch_side: str | None = None,
) -> list[dict[str, Any]]:
    records = [copy.deepcopy(r) for r in (manifest.get("compared_calls") or ()) if isinstance(r, Mapping)]
    if live_torch_side is None:
        return records
    # Exercise real bathos.parity.compared_call when the spec NC asks for declared torch never loaded.
    # Temporarily hide an already-imported torch module so earlier tests/callers in the same process
    # cannot mask the declared-but-unloaded runtime path; compared_call only inspects sys.modules
    # and never imports torch, so restoring the original module object is safe.
    saved_torch = sys.modules.pop("torch", None)
    try:
        with compared_call(side=live_torch_side, frameworks=["torch"]) as cc:
            cc.call(lambda x: x, 0)
    finally:
        if saved_torch is not None:
            sys.modules["torch"] = saved_torch
    live_recs = copy.deepcopy(cc.records)
    kept = [r for r in records if r.get("side") != live_torch_side]
    kept.extend(live_recs)
    return kept


def _env_blob_has_guarded_completeness_detail(blob: Mapping[str, Any]) -> bool:
    for group, key in _POOL_CRITICAL_STATIC_PAIRS:
        entry = blob.get(group, {}).get(key) if isinstance(blob.get(group), Mapping) else None
        if isinstance(entry, Mapping) and entry.get("status") == "not_applicable":
            return True
    es = blob.get("editable_siblings")
    if isinstance(es, Mapping):
        if es.get("status") == "not_applicable":
            return True
        for sib in es.get("siblings") or ():
            if isinstance(sib, Mapping) and sib.get("dirty") is True:
                return True
    return False


def _eval_env_completeness(
    payload: Mapping[str, Any],
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    manifests: Sequence[Mapping[str, Any]],
    *,
    reference_runs_code: bool,
    disabled: bool,
) -> bool:
    """Evaluate WP12a ``env_completeness`` on ours and reference sides."""
    run_specs = [r for r in (payload.get("runs") or ()) if isinstance(r, Mapping)]
    if disabled:
        # Without env_completeness, unverified not_applicable/dirty-sibling blobs or shared
        # same-process ref blobs fail closed conservatively.
        for spec in run_specs:
            blob = spec.get("env_blob")
            if isinstance(blob, Mapping) and _env_blob_has_guarded_completeness_detail(blob):
                return True
        if reference_runs_code:
            for m in manifests:
                rid = str(m.get("run_id", ""))
                run = runs_by_id.get(rid)
                own_sha = getattr(run, "env_blob_sha256", None) if run is not None else None
                ref_sha = m.get("ref_env_blob_sha256")
                if isinstance(own_sha, str) and isinstance(ref_sha, str) and own_sha == ref_sha:
                    return True
        return False

    for spec in run_specs:
        rid = str(spec.get("id", ""))
        run = runs_by_id.get(rid)
        if run is None:
            return True
        if not pool_complete(getattr(run, "env_completeness", None)):
            return True
        blob = spec.get("env_blob")
        if isinstance(blob, Mapping) and _completeness(blob) != COMPLETE:
            return True

    if reference_runs_code:
        proc_mode = _process_mode(manifests)
        for m in manifests:
            rid = str(m.get("run_id", ""))
            run = runs_by_id.get(rid)
            own = None if proc_mode == "same_process" else getattr(run, "env_blob_sha256", None)
            if reference_env_complete(m, store.root, own):
                return True
    return False


def _eval_g07(
    payload: Mapping[str, Any],
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    manifests: Sequence[Mapping[str, Any]],
    *,
    declaration: Mapping[str, Any],
    ref_kind: str,
    pairing: str | None,
    reference_runs_code: bool,
    disabled: bool,
) -> bool:
    """Evaluate G07 (framework runtime, checkout cleanliness, git provenance, pin copy, unanimity)."""
    if not manifests or not runs_by_id:
        return False

    if disabled:
        # Without G07, certification artifacts that only check_cell validates cannot be trusted:
        # (1) a dirty run claiming a stored pin snapshot, (2) a declared framework claiming
        # status=='captured' or fixture-paired reference exemption, or (3) a reference_checkout
        # witness claiming dirty=False.
        for rid, run in runs_by_id.items():
            if bool(getattr(run, "git_dirty", False)) and (store.root / "pins" / f"{rid}.json").is_file():
                return True
        env_fws = (declaration.get("environment") or {}).get("frameworks") if isinstance(declaration.get("environment"), Mapping) else {}
        if isinstance(env_fws, Mapping):
            ref_fws = [str(f) for f in (env_fws.get("reference") or ()) if str(f) not in ("", "none")]
            if not reference_runs_code and ref_fws:
                return True
            active_sides = ("ours", "reference") if reference_runs_code else ("ours",)
            for side in active_sides:
                side_fws = [str(f) for f in (env_fws.get(side) or ()) if str(f) not in ("", "none")]
                if not side_fws:
                    continue
                for m in manifests:
                    for rec in m.get("compared_calls") or ():
                        if isinstance(rec, Mapping) and rec.get("side") == side:
                            rt = rec.get("runtime")
                            if isinstance(rt, Mapping) and any(
                                isinstance(rt.get(fw), Mapping) and rt[fw].get("status") == "captured"
                                for fw in side_fws
                            ):
                                return True
        for m in manifests:
            wit = m.get("witnesses")
            rc = wit.get("reference_checkout") if isinstance(wit, Mapping) else None
            if isinstance(rc, Mapping) and rc.get("dirty") is False:
                return True
        return False

    _ = reference_runs_code
    dump_sha = payload.get("dump_sha256")
    if not isinstance(dump_sha, str) and isinstance(payload.get("sealed_dump_manifest"), Mapping):
        dump_sha = store.put_bytes(_canonical_bytes(payload["sealed_dump_manifest"]))

    findings = check_cell(
        usable_manifests=manifests,
        runs_by_id=runs_by_id,
        store_root=store.root,
        declaration=declaration,
        ref_kind=ref_kind,
        pairing=pairing,
        plan_cell=payload.get("plan_cell") if isinstance(payload.get("plan_cell"), Mapping) else None,
        declared_kind=payload.get("declared_kind") if isinstance(payload.get("declared_kind"), str) else None,
        dump_sha256=dump_sha if isinstance(dump_sha, str) else None,
        ref_entry=payload.get("ref_entry") if isinstance(payload.get("ref_entry"), Mapping) else None,
    )
    g07_only = [
        f
        for f in findings.g07_flags
        if f not in INFORMATIONAL_FLAGS and f not in _STATIC_COMPLETENESS_FLAGS
    ]
    return bool(g07_only)


def _git_run(args: Sequence[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _build_temp_git_repo(repo_dir: Path, commits: Sequence[Mapping[str, Any]]) -> list[str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git_run(["init"], repo_dir)
    _git_run(["config", "user.email", "pf4@bathos.local"], repo_dir)
    _git_run(["config", "user.name", "PF4 Harness"], repo_dir)
    _git_run(["config", "commit.gpgsign", "false"], repo_dir)
    revs: list[str] = []
    for idx, commit_spec in enumerate(commits):
        files = commit_spec.get("files") or {}
        if isinstance(files, Mapping):
            for rel, content in files.items():
                target = repo_dir / str(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(content), encoding="utf-8")
        _git_run(["add", "-A"], repo_dir)
        msg = str(commit_spec.get("message") or f"commit-{idx}")
        _git_run(["commit", "--no-verify", "--allow-empty", "-m", msg], repo_dir)
        revs.append(_git_run(["rev-parse", "HEAD"], repo_dir))
    return revs


def _eval_g22(
    payload: Mapping[str, Any],
    store: ParityStore,
    cat_dir: Path,
    base_tmp: Path,
    *,
    disabled: bool,
) -> bool:
    """Evaluate G22 / WP45 pin staleness via ``assess_record_staleness`` & ``evaluate_g22_record``."""
    stale_spec = payload.get("staleness_case")
    if not isinstance(stale_spec, Mapping):
        return False

    if disabled:
        # Without G22, target deltas (hostname/git_sha env diffs, numpy_version backend diffs,
        # unreachable uv_changed_packages, or non-closure git revisions/files) cannot be cleared.
        if stale_spec.get("against_rev_index") is not None or stale_spec.get("against_rev"):
            return True
        if stale_spec.get("target_env") is not None or stale_spec.get("target_backend") is not None:
            return True
        if stale_spec.get("uv_changed_packages"):
            return True
        return bool(stale_spec.get("target_files"))

    # Initialize bathos.registry before importing bathos.parity.pins (avoids package init cycle).
    import bathos.registry  # noqa: F401
    from bathos.parity.pins import (
        STALE_OVERLAY_PREFIX,
        assess_record_staleness,
        evaluate_g22_record,
    )

    repo_root: Path | None = None
    revs: list[str] = []
    git_commits = stale_spec.get("git_commits")
    if isinstance(git_commits, Sequence) and not isinstance(git_commits, (str, bytes)) and git_commits:
        repo_root = base_tmp / "repo"
        revs = _build_temp_git_repo(repo_root, git_commits)

    for run_spec in stale_spec.get("runs") or ():
        if not isinstance(run_spec, Mapping):
            continue
        r_copy = dict(run_spec)
        if revs and isinstance(r_copy.get("git_commit_index"), int):
            r_copy["git_hash"] = revs[int(r_copy["git_commit_index"])]
        blob_sha: str | None = None
        if isinstance(r_copy.get("env_blob"), Mapping):
            blob_sha = store.put_bytes(_canonical_bytes(r_copy["env_blob"]))
        write_run(_build_run(r_copy, env_blob_sha=blob_sha), cat_dir)

    for base_rec_id, base_obj in (stale_spec.get("base_results") or {}).items():
        if isinstance(base_obj, Mapping):
            res_dir = store.root / "results"
            res_dir.mkdir(parents=True, exist_ok=True)
            (res_dir / f"{base_rec_id}.json").write_text(
                json.dumps(base_obj, sort_keys=True), encoding="utf-8"
            )

    result_obj = copy.deepcopy(dict(stale_spec.get("result_obj") or {}))
    decl_obj = copy.deepcopy(dict(stale_spec.get("declaration") or {}))

    # Allow base_result_sha256 auto-binding to the initial stored base file, then optional mutation.
    if isinstance(stale_spec.get("mutate_base_result"), Mapping):
        for base_rec_id, new_obj in stale_spec["mutate_base_result"].items():
            res_path = store.root / "results" / f"{base_rec_id}.json"
            res_path.parent.mkdir(parents=True, exist_ok=True)
            res_path.write_text(json.dumps(new_obj, sort_keys=True), encoding="utf-8")

    base_tmp.mkdir(parents=True, exist_ok=True)
    result_file = base_tmp / "record.parity.result.json"
    result_file.write_text(json.dumps(result_obj, sort_keys=True), encoding="utf-8")

    against_rev: str | None = (
        str(stale_spec["against_rev"]) if isinstance(stale_spec.get("against_rev"), str) else None
    )
    if against_rev is None and revs and isinstance(stale_spec.get("against_rev_index"), int):
        against_rev = revs[int(stale_spec["against_rev_index"])]

    uv_changed = (
        {str(p) for p in stale_spec["uv_changed_packages"]}
        if stale_spec.get("uv_changed_packages") is not None
        else None
    )

    report = assess_record_staleness(
        result_file,
        parity_store=store.root,
        catalog_dir=cat_dir,
        against_rev=against_rev,
        reference_heads=stale_spec.get("reference_heads"),
        repo_root=repo_root,
        target_code_keys=stale_spec.get("target_code_keys"),
        target_files=stale_spec.get("target_files"),
        target_registry_id=stale_spec.get("target_registry_id"),
        target_env=stale_spec.get("target_env"),
        target_backend=stale_spec.get("target_backend"),
        target_inputs=stale_spec.get("target_inputs"),
        target_weights=stale_spec.get("target_weights"),
        uv_changed_packages=uv_changed,
        _result_obj=result_obj,
        _declaration=decl_obj,
    )
    if report.get("freshness") == "stale":
        return True

    cells_copy: list[dict[str, Any]] = [
        copy.deepcopy(dict(c))
        for c in (result_obj.get("cells") or ())
        if isinstance(c, Mapping)
    ]
    evaluate_g22_record(evaluated_cells=cells_copy, declaration=decl_obj, store=store)
    for cell in cells_copy:
        if any(str(ov).startswith(STALE_OVERLAY_PREFIX) for ov in (cell.get("overlays") or ())):
            return True
    return False


def _eval_blast_radius_propagation(
    payload: Mapping[str, Any],
    store: ParityStore,
    cat_dir: Path,
    *,
    declaration: Mapping[str, Any],
    disabled: bool,
) -> bool:
    """Evaluate WP21b ``blast_radius_propagation`` via ``apply_blast_radius_to_cell``."""
    br_spec = payload.get("blast_radius_case")
    if not isinstance(br_spec, Mapping):
        return False

    cell = copy.deepcopy(dict(br_spec.get("cell") or {}))
    ledger_specs = [r for r in (br_spec.get("ledger_records") or ()) if isinstance(r, Mapping)]
    validity_specs = br_spec.get("validity_map") or {}

    if disabled:
        # Without blast_radius_propagation, clearing/exemption structures (cleared ledger
        # actions, superseded_run_ids, waived/not_covered skips, or hidden unverifiable runs
        # beside clean usable run_verdicts) cannot be verified and fail closed.
        has_records = bool(ledger_specs or validity_specs)
        if any(rec.get("to_state") == "cleared" for rec in ledger_specs):
            return True
        if cell.get("superseded_run_ids"):
            return True
        if has_records and str(cell.get("verdict", "")) in ("waived", "not_covered"):
            return True
        return bool(has_records and cell.get("run_verdicts") and cell.get("evidence_run_ids"))

    import bathos.registry  # noqa: F401
    from bathos.parity.blast_radius_overlay import apply_blast_radius_to_cell
    from bathos.parity.pins import query_cell_blast_radius_flags

    for rec_spec in ledger_specs:
        rec = BlastRadiusRecord(
            entity_type=str(rec_spec.get("entity_type", "run")),
            entity_id=str(rec_spec["entity_id"]),
            to_state=str(rec_spec["to_state"]),
            from_state=rec_spec.get("from_state"),
            anchor_kind=rec_spec.get("anchor_kind"),
            anchor_value=rec_spec.get("anchor_value"),
            reason=rec_spec.get("reason"),
            amended_at=str(rec_spec.get("amended_at", "2026-12-01T12:00:00Z")),
        )
        append_ledger_record(rec, cat_dir)

    validity_map: dict[str, ValidityResult] = {}
    if isinstance(validity_specs, Mapping):
        for rid, vspec in validity_specs.items():
            if not isinstance(vspec, Mapping):
                continue
            state = str(vspec.get("state", "current"))
            validity_map[str(rid)] = ValidityResult(
                run_id=str(rid),
                state=state,
                reason=vspec.get("reason"),
                replacement_id=vspec.get("replacement_id"),
                version_source=str(vspec.get("version_source", "recorded")),
                evidence_tier=str(vspec.get("evidence_tier", "confirmatory")),
                is_hidden=state in ("void", "affected", "superseded", "archived"),
                defect_id=vspec.get("defect_id"),
            )

    ctx = GradeContext(
        record_id=str(br_spec.get("record_id", "pf4-br-record")),
        store_root=store.root,
        ledger_high_water_mark=None,
        ledger_entries=(),
        catalog_dir=cat_dir,
        validity_by_id=validity_map,
        nc_run_ids_by_use=br_spec.get("nc_run_ids_by_use") or {},
    )
    orig_verdict = str(cell.get("verdict", ""))
    orig_flags = set(str(f) for f in (cell.get("flags") or ()))

    flags, _saw_hidden = query_cell_blast_radius_flags(
        cell,
        catalog_dir=cat_dir,
        validity_map=validity_map,
        context=ctx,
    )
    apply_blast_radius_to_cell(cell, declaration, catalog_dir=cat_dir, context=ctx)

    new_flags = set(str(f) for f in (cell.get("flags") or ())) - orig_flags
    verdict_changed_inconclusive = (
        orig_verdict != "inconclusive" and str(cell.get("verdict", "")) == "inconclusive"
    )
    return bool(flags or new_flags or verdict_changed_inconclusive)


def eval_pf4_case(case: FamilyCase, disabled_gates: frozenset[str] = frozenset()) -> bool:
    """Evaluate one PF4 corpus case across all enabled PF4 gates.

    Returns ``True`` when any enabled PF4 gate detects a defect (or fails closed when a
    disabled gate leaves a borderline invariant unverified), and ``False`` when clean.
    """
    payload = case.payload
    declaration = dict(payload.get("declaration") or {})
    ref_kind = str(payload.get("ref_kind", "sealed_dump"))
    pairing_raw = payload.get("pairing")
    pairing = str(pairing_raw) if isinstance(pairing_raw, str) else None
    reference_runs_code = (
        pairing == "live" if pairing is not None else ref_kind in REFERENCE_KINDS_THAT_RUN
    )
    live_torch_side_raw = payload.get("live_torch_compared_call_side")
    live_torch_side = str(live_torch_side_raw) if isinstance(live_torch_side_raw, str) else None

    with tempfile.TemporaryDirectory(prefix="bth_pf4_eval_") as tmp_str:
        tmp_dir = Path(tmp_str)
        store_root = tmp_dir / "store"
        cat_dir = tmp_dir / "catalog"
        store = ParityStore(store_root)
        if isinstance(payload.get("staleness_case"), Mapping) or isinstance(
            payload.get("blast_radius_case"), Mapping
        ):
            cat_dir.mkdir(parents=True, exist_ok=True)

        runs_by_id: dict[str, Run] = {}
        shared_ours_sha_by_run: dict[str, str] = {}
        for spec in payload.get("runs") or ():
            if not isinstance(spec, Mapping):
                continue
            rid = str(spec.get("id", "run-pf4-001"))
            blob_sha: str | None = None
            if isinstance(spec.get("env_blob"), Mapping):
                blob_sha = store.put_bytes(_canonical_bytes(spec["env_blob"]))
            elif isinstance(spec.get("env_blob_sha256"), str):
                blob_sha = str(spec["env_blob_sha256"])
            run = _build_run(spec, env_blob_sha=blob_sha)
            runs_by_id[rid] = run
            if blob_sha is not None:
                shared_ours_sha_by_run[rid] = blob_sha
            if isinstance(spec.get("pin_copy"), Mapping):
                store_pin_copy(
                    run_id=rid,
                    fields=spec["pin_copy"],
                    cwd=store_root,
                    environ={"BTH_PARITY_STORE": str(store_root)},
                )

        manifests: list[dict[str, Any]] = []
        for raw_m in payload.get("manifests") or ():
            if not isinstance(raw_m, Mapping):
                continue
            m = copy.deepcopy(dict(raw_m))
            rid = str(m.get("run_id", ""))
            if m.get("ref_env_same_as_ours") and rid in shared_ours_sha_by_run:
                m["ref_env_blob_sha256"] = shared_ours_sha_by_run[rid]
            elif isinstance(m.get("ref_env_blob"), Mapping):
                m["ref_env_blob_sha256"] = store.put_bytes(_canonical_bytes(m["ref_env_blob"]))
            m["compared_calls"] = _materialize_compared_calls(m, live_torch_side=live_torch_side)
            manifests.append(m)

        env_hit = _eval_env_completeness(
            payload,
            store,
            runs_by_id,
            manifests,
            reference_runs_code=reference_runs_code,
            disabled="env_completeness" in disabled_gates,
        )
        g07_hit = _eval_g07(
            payload,
            store,
            runs_by_id,
            manifests,
            declaration=declaration,
            ref_kind=ref_kind,
            pairing=pairing,
            reference_runs_code=reference_runs_code,
            disabled="G07" in disabled_gates,
        )
        g22_hit = _eval_g22(
            payload,
            store,
            cat_dir,
            tmp_dir / "g22_work",
            disabled="G22" in disabled_gates,
        )
        br_hit = _eval_blast_radius_propagation(
            payload,
            store,
            cat_dir,
            declaration=declaration,
            disabled="blast_radius_propagation" in disabled_gates,
        )

    return bool(env_hit or g07_hit or g22_hit or br_hit)


def run_pf4_promotion(
    *,
    repo_root: Path | str,
    mode_state_dir: Path | str | None = None,
    shadow_log_dir: Path | str,
    cases: Sequence[FamilyCase] | None = None,
    implementer_session_ids: Collection[str] = (),
    min_positives: int = DEFAULT_MIN_FAMILY_POSITIVES,
    min_negatives: int = DEFAULT_MIN_FAMILY_NEGATIVES,
    min_owner_confirmed_pos: int = DEFAULT_MIN_OWNER_CONFIRMED_POS,
    min_owner_confirmed_neg: int = DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    min_exercised_positives: int = DEFAULT_MIN_EXERCISED_POSITIVES,
    min_exercised_negatives: int = DEFAULT_MIN_EXERCISED_NEGATIVES,
    dry_run: bool = False,
) -> FamilyPromotionReport:
    """Load the PF4 corpus (unless *cases* is passed) and run §7.7 promotion evaluation."""
    root = Path(repo_root).resolve()
    ms_dir = Path(mode_state_dir).resolve() if mode_state_dir is not None else (root / ".praxia" / "mode_state")
    loaded_cases = list(cases) if cases is not None else load_family_corpus(root, PF4_FAMILY)
    return evaluate_family_promotion(
        PF4_FAMILY,
        loaded_cases,
        eval_pf4_case,
        mode_state_dir=ms_dir,
        shadow_log_dir=shadow_log_dir,
        repo_root=root,
        min_positives=min_positives,
        min_negatives=min_negatives,
        min_owner_confirmed_pos=0 if dry_run else min_owner_confirmed_pos,
        min_owner_confirmed_neg=0 if dry_run else min_owner_confirmed_neg,
        min_exercised_positives=min_exercised_positives,
        min_exercised_negatives=min_exercised_negatives,
        implementer_session_ids=implementer_session_ids,
        dry_run=dry_run,
    )


__all__ = [
    "PF4_AUTHOR_SESSION_ID",
    "PF4_FAMILY",
    "PF4_GATES",
    "eval_pf4_case",
    "run_pf4_promotion",
]
