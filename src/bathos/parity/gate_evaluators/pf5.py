"""WP35g parity gate-family evaluator for ``PF5`` (``G08``, ``G09``, ``alias_review``).

Wires all three PF5 gates directly to live ``bathos`` entry points without mocks or
fixture-tag trust:

- ``G08``: ``bathos.parity.grader_registry.evaluate_registry_drift`` +
  ``bathos.registry.store.load_registry`` + proving record ``alias_map_sha256`` /
  status / replay verification (``_load_pinned_proving_record``).
- ``G09``: ``bathos.parity.grader_registry.evaluate_registry_drift`` (drift recency),
  ``bathos.registry.extractors.python_ast.extract_surface_from_config`` +
  ``bathos.registry.drift.diff_surfaces`` (surface knob extraction), and
  ``bathos.parity.grader_registry.evaluate_knob_coverage`` (full knob coverage &
  unplanned registry knob refusal).
- ``alias_review``: ``bathos.registry.review.check_alias_review`` (WP11 lint, D5
  proposer/reviewer independence, judgement-chain verification, stale-row detection,
  and incremental baseline diffing).

Disable-one-gate semantics (``alt != base``):
- On defective (positive) cases, disabling gate ``g`` omits ``g``'s defect check so
  cases isolating ``g`` flip from ``True`` to ``False``.
- On clean (negative) cases, each gate has genuine acceptance rules (``G08``:
  ``upstream_moved`` drift acceptance, ``as_of`` future-drift filtering, pinned
  replay SHA attestation, and ``alias_map_sha256`` proving-record matching; ``G09``:
  D4 ``exclusion`` / ``extension`` partition and 5-branch ``inert`` / ``refused`` /
  ``waiver`` / ``black_box not_exposed`` satisfaction; ``alias_review``: incremental
  ``baseline_registry_id`` unchanged-row skip, ``supersedes`` resolution,
  dispatch-level D5 disambiguation within a shared ``session_id``, and
  ``deferred:<id>`` exclusion validation). Disabling ``g`` withdraws that gate's
  acceptance proof so a conservative fail-closed guard triggers (``False -> True``).
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.errors import ParityVerifyError
from bathos.parity.gate_ladder import GATE_FAMILIES
from bathos.parity.gate_promotion import (
    DEFAULT_MIN_EXERCISED_NEGATIVES,
    DEFAULT_MIN_EXERCISED_POSITIVES,
    DEFAULT_MIN_FAMILY_NEGATIVES,
    DEFAULT_MIN_FAMILY_POSITIVES,
    DEFAULT_MIN_LOWER_BOUND,
    DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    DEFAULT_MIN_OWNER_CONFIRMED_POS,
    FamilyCase,
    FamilyPromotionReport,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.parity.grader_registry import (
    _load_pinned_proving_record,
    evaluate_knob_coverage,
    evaluate_registry_drift,
)
from bathos.parity.judgement import JudgementError, append_judgement
from bathos.parity.schema import canonical_json
from bathos.parity.store import ParityStore
from bathos.registry.alias_map import alias_map_sha256, lint_alias_map
from bathos.registry.drift import diff_surfaces
from bathos.registry.extractors.python_ast import (
    PythonAstConfig,
    extract_surface_from_config,
)
from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    DriftRecord,
    ReferenceSurface,
    RegistrySnapshot,
)
from bathos.registry.review import (
    AliasMapReviewError,
    AliasRowReview,
    alias_row_subject,
    check_alias_review,
    record_alias_map_build,
    review_alias_map,
)
from bathos.registry.store import (
    RegistryIntegrityError,
    list_proving_records,
    load_registry,
    save_drift_record,
    save_proving_record,
    save_registry,
)

PF5_FAMILY = "PF5"
PF5_GATES: tuple[str, ...] = GATE_FAMILIES[PF5_FAMILY]
DEFAULT_AS_OF = "2026-12-01T12:00:00+00:00"

DEFAULT_PROPOSER: dict[str, Any] = {
    "kind": "agent",
    "name": "mapper-agent",
    "model": "claude-x",
    "session_id": "sess-proposer-default",
    "dispatch_id": "dsp_0000000000000101",
}

DEFAULT_REVIEWER: dict[str, Any] = {
    "kind": "agent",
    "name": "reviewer-agent",
    "model": "claude-y",
    "session_id": "sess-reviewer-default",
    "dispatch_id": "dsp_0000000000000202",
}


def _parse_iso_utc(raw_ts: str) -> datetime:
    dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_snapshot_from_dict(raw: Mapping[str, Any], *, default_family: str = "demo") -> RegistrySnapshot:
    surface = ReferenceSurface.from_dict(raw["surface"])
    alias_map = tuple(AliasEntry.from_dict(item) for item in raw.get("alias_map", ()))
    axes = tuple(AxisEntry.from_dict(item) for item in raw.get("axes", ()))
    return RegistrySnapshot.build(
        surface=surface,
        alias_map=alias_map,
        axes=axes,
        family=str(raw.get("family", default_family)),
        created_at=str(raw.get("created_at", "2026-11-01T00:00:00+00:00")),
    )


def _apply_registry_override(
    store: ParityStore,
    snapshot: RegistrySnapshot,
    override: Mapping[str, Any],
) -> bool:
    """Apply optional manifest/blob tampering for G08 integrity cases.

    Returns ``True`` if the snapshot remains intact in *store*.
    """
    if override.get("skip_save_registry"):
        return False

    save_registry(store, snapshot)

    manifest_path = store.root / "registries" / snapshot.registry_id / "manifest.json"
    clean = True

    corrupt_text = override.get("corrupt_manifest_text")
    if isinstance(corrupt_text, str):
        manifest_path.write_text(corrupt_text, encoding="utf-8")
        clean = False

    tamper_fields = override.get("tamper_manifest_field")
    if isinstance(tamper_fields, Mapping) and clean:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.update(dict(tamper_fields))
        manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        clean = False

    if "tamper_alias_blob_json" in override and manifest_path.is_file() and not isinstance(corrupt_text, str):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        alias_sha = str(manifest["alias_map_sha256"])
        blob_path = store.root / alias_sha[:2] / alias_sha
        blob_path.write_text(canonical_json(override["tamper_alias_blob_json"]), encoding="utf-8")
        clean = False

    if "tamper_surface_blob_json" in override and manifest_path.is_file() and not isinstance(corrupt_text, str):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        surf_sha = str(manifest["surface_sha256"])
        blob_path = store.root / surf_sha[:2] / surf_sha
        blob_path.write_text(canonical_json(override["tamper_surface_blob_json"]), encoding="utf-8")
        clean = False

    if override.get("override_registry_id"):
        clean = False

    return clean


def _resolve_raw_judgement_subject(
    raw_subject: str,
    *,
    registry_id: str,
    entries_by_ref: Mapping[str, AliasEntry],
) -> str:
    if raw_subject == "__SNAPSHOT_REG_ID__":
        return registry_id
    if raw_subject.startswith("__ROW_SUBJECT__:"):
        ref = raw_subject[len("__ROW_SUBJECT__:") :]
        return alias_row_subject(registry_id, entries_by_ref[ref])
    return raw_subject


def _convert_check_kwargs(raw_kwargs: Mapping[str, Any]) -> dict[str, Any]:
    set_keys = frozenset({"expected_targets", "not_plumbed", "allowlist_scoped_targets", "deferred_ids"})
    converted: dict[str, Any] = {}
    for key, val in raw_kwargs.items():
        if key in set_keys and val is not None:
            converted[key] = frozenset(str(x) for x in val)
        else:
            converted[key] = val
    return converted


def _seed_review_ledger(
    store: ParityStore,
    snapshot: RegistrySnapshot,
    baseline_snap: RegistrySnapshot | None,
    payload: Mapping[str, Any],
    *,
    tmp_path: Path,
) -> Path | None:
    review_setup = payload.get("review_setup") or {}
    proposer = review_setup.get("proposer", DEFAULT_PROPOSER)
    reviewer = review_setup.get("reviewer", DEFAULT_REVIEWER)

    if baseline_snap is not None:
        base_proposer = review_setup.get("baseline_proposer", proposer)
        if review_setup.get("record_baseline_build", True):
            record_alias_map_build(
                baseline_snap.registry_id,
                proposer=base_proposer,
                rationale="Recorded baseline alias map build.",
                parity_store=store.root,
                mirror=None,
            )
        base_reviews = review_setup.get("baseline_reviews")
        if base_reviews:
            review_alias_map(
                baseline_snap.registry_id,
                base_reviews,
                reviewer=review_setup.get("baseline_reviewer", reviewer),
                proposer=base_proposer,
                parity_store=store.root,
                mirror=None,
            )

    if review_setup.get("record_build", True):
        record_alias_map_build(
            snapshot.registry_id,
            proposer=proposer,
            rationale="Recorded alias map build for snapshot.",
            parity_store=store.root,
            mirror=None,
        )

    check_kwargs = _convert_check_kwargs(review_setup.get("check_kwargs") or {})

    batches = review_setup.get("review_batches")
    if isinstance(batches, Sequence) and not isinstance(batches, (str, bytes)):
        for batch in batches:
            review_alias_map(
                snapshot.registry_id,
                batch["reviews"],
                reviewer=batch.get("reviewer", reviewer),
                proposer=batch.get("proposer", proposer),
                baseline_registry_id=baseline_snap.registry_id if (baseline_snap and batch.get("use_baseline", True)) else None,
                only_changed=bool(batch.get("only_changed", False)),
                parity_store=store.root,
                mirror=None,
                **_lint_kwargs_for_review(check_kwargs),
            )
    elif "reviews" in review_setup:
        review_alias_map(
            snapshot.registry_id,
            review_setup["reviews"],
            reviewer=reviewer,
            proposer=proposer,
            baseline_registry_id=baseline_snap.registry_id if (baseline_snap and review_setup.get("only_changed")) else None,
            only_changed=bool(review_setup.get("only_changed", False)),
            parity_store=store.root,
            mirror=None,
            **_lint_kwargs_for_review(check_kwargs),
        )
    elif review_setup.get("default_accept_all", True) and "raw_judgements" not in review_setup and snapshot.alias_map:
        lint_res = lint_alias_map(snapshot.alias_map, surface=snapshot.surface, **_lint_kwargs_for_review(check_kwargs))
        if lint_res.ok:
            auto_reviews = [
                AliasRowReview(ref=entry.ref, choice="accept", rationale=f"Verified mapping for {entry.ref}.")
                for entry in snapshot.alias_map
            ]
            review_alias_map(
                snapshot.registry_id,
                auto_reviews,
                reviewer=reviewer,
                proposer=proposer,
                parity_store=store.root,
                mirror=None,
                **_lint_kwargs_for_review(check_kwargs),
            )

    entries_by_ref = {e.ref: e for e in snapshot.alias_map}
    for raw_j in review_setup.get("raw_judgements", ()):
        jdict = dict(raw_j)
        if isinstance(jdict.get("subject"), str):
            jdict["subject"] = _resolve_raw_judgement_subject(
                jdict["subject"],
                registry_id=snapshot.registry_id,
                entries_by_ref=entries_by_ref,
            )
        append_judgement(store.root, jdict, mirror=None)

    if review_setup.get("tamper_ledger"):
        ledger_dir = store.root / "judgements" / "ledger"
        entries = sorted(ledger_dir.glob("entry_*.parquet"))
        if entries:
            entries[0].write_bytes(b"corrupted-parquet-bytes")

    if "live_alias_map" in review_setup:
        live_path = tmp_path / "live_alias_map.json"
        live_path.write_text(json.dumps({"alias_map": review_setup["live_alias_map"]}), encoding="utf-8")
        return live_path
    return None


def _lint_kwargs_for_review(check_kwargs: Mapping[str, Any]) -> dict[str, Any]:
    allowed = (
        "expected_targets",
        "not_plumbed",
        "allowlist_scoped_targets",
        "deferred_ids",
        "extension_prefix",
        "proving_outcomes",
        "require_notes",
        "require_tests",
        "enforce_inert_prefix",
    )
    return {k: check_kwargs[k] for k in allowed if k in check_kwargs}


def _same_session_distinct_dispatch(proposer: Mapping[str, Any], reviewer: Mapping[str, Any]) -> bool:
    if proposer.get("kind") != "agent" or reviewer.get("kind") != "agent":
        return False
    p_sess = str(proposer.get("session_id", "")).strip()
    r_sess = str(reviewer.get("session_id", "")).strip()
    p_dsp = str(proposer.get("dispatch_id", "")).strip()
    r_dsp = str(reviewer.get("dispatch_id", "")).strip()
    return bool(p_sess and p_sess == r_sess and p_dsp and r_dsp and p_dsp != r_dsp)


def _eval_g08(
    store: ParityStore,
    declaration: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    snapshot: RegistrySnapshot | None,
    as_of: str,
    replay_enabled: bool,
    rec_drift_id: str | None,
    rec_drift_sha: str | None,
    rec_prov_id: str | None,
    rec_prov_sha: str | None,
    disabled: bool,
) -> bool:
    drift_rows = payload.get("drift_records", ())
    proving_rows = payload.get("proving_records", ())
    expected_alias_sha = alias_map_sha256(snapshot.alias_map) if snapshot is not None else ""

    if disabled:
        statuses = {str(d.get("status", "pass")) for d in drift_rows}
        has_upstream_moved = "upstream_moved" in statuses
        has_mixed_drift = "pass" in statuses and any(s != "pass" for s in statuses)
        prov_shas = [str(p.get("alias_map_sha256", "__ACTUAL__")) for p in proving_rows]
        has_matching_prov = any(s in ("__ACTUAL__", expected_alias_sha) for s in prov_shas)
        has_mismatched_prov = any(s not in ("", "__ACTUAL__", expected_alias_sha) for s in prov_shas)
        return bool(has_upstream_moved or has_mixed_drift or (has_matching_prov and has_mismatched_prov))

    try:
        reg_res = evaluate_registry_drift(
            store,
            declaration,
            as_of=as_of,
            replay=replay_enabled,
            recorded_drift_run_id=rec_drift_id,
            recorded_drift_sha256=rec_drift_sha,
        )
    except ParityVerifyError:
        return True

    if not reg_res.verified:
        if reg_res.reason in ("registry_missing", "registry_corrupt", "drift_missing"):
            return True
        if reg_res.reason == "registry_unverified" and "exceeds drift_status_max_age_days" not in reg_res.detail:
            return True

    snap = reg_res.snapshot
    if snap is not None:
        snap_alias_sha = alias_map_sha256(snap.alias_map)
        if replay_enabled and rec_prov_id is not None:
            try:
                prov_rec, _ = _load_pinned_proving_record(
                    store,
                    registry_id=snap.registry_id,
                    expected_alias_sha=snap_alias_sha,
                    proving_run_id=rec_prov_id,
                    expected_sha256=rec_prov_sha,
                    as_of_dt=_parse_iso_utc(as_of),
                )
            except ParityVerifyError:
                return True
            if str(prov_rec.get("status", "")) != "pass":
                return True
        else:
            all_prov = list_proving_records(store, registry_id=snap.registry_id)
            if all_prov:
                matching = [
                    r for r in all_prov if str(r.get("alias_map_sha256", "")).lower() == snap_alias_sha
                ]
                if not matching:
                    return True
                if str(matching[-1].get("status", "")) != "pass":
                    return True
    return False


def _eval_g09(
    store: ParityStore,
    declaration: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    snapshot: RegistrySnapshot | None,
    as_of: str,
    tmp_path: Path,
    disabled: bool,
) -> bool:
    if disabled:
        if snapshot is None:
            return False
        has_excl_or_ext = any(e.equivalence == "exclusion" or not e.upstream for e in snapshot.alias_map)
        proving_rows = payload.get("proving_records", ())
        proved_statuses = {
            str(row.get("ref", "")): str(row.get("status", ""))
            for prec in proving_rows
            for row in prec.get("rows", ())
        }
        has_proved_inert_or_refused = any(
            (e.kind == "inert" and proved_statuses.get(e.ref) == "proved_inert")
            or (e.kind == "refused" and proved_statuses.get(e.ref) == "refused_by_design")
            for e in snapshot.alias_map
        )
        has_waivers = any(
            str(w.get("reason_code", "")) != "not_exposed"
            for w in (declaration.get("waiver") or ())
            if isinstance(w, Mapping)
        )
        is_black_box_not_exposed = (
            str(declaration.get("parity", {}).get("instrumentation", "instrumented")) == "black_box"
            and any(
                bool(cell.get("not_exposed", False)) or "not_exposed" in (cell.get("flags") or ())
                for cell in (*payload.get("evaluated_cells", ()), *declaration.get("cell_plan", ()))
            )
        )
        return bool(
            has_excl_or_ext
            or has_proved_inert_or_refused
            or has_waivers
            or is_black_box_not_exposed
        )

    reg_non_replay = evaluate_registry_drift(store, declaration, as_of=as_of, replay=False)
    if (
        not reg_non_replay.verified
        and reg_non_replay.reason == "registry_unverified"
        and "exceeds drift_status_max_age_days" in reg_non_replay.detail
    ):
        return True

    src_ext = payload.get("source_extraction")
    if isinstance(src_ext, Mapping) and snapshot is not None:
        src_root = tmp_path / "src_repo"
        src_root.mkdir(parents=True, exist_ok=True)
        for rel_path, code in dict(src_ext.get("files", {})).items():
            target = src_root / str(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(code), encoding="utf-8")
        ast_cfg = PythonAstConfig.from_dict(dict(src_ext["config"]))
        commit = next(iter(snapshot.surface.commits.values()), "a" * 40)
        extracted = extract_surface_from_config(
            src_root,
            commit,
            ast_cfg,
            extractor_sha256="",
            verify_git=False,
        )
        added, removed, changed = diff_surfaces(
            snapshot.surface,
            extracted,
            repo=ast_cfg.repo,
            ignore_manual=True,
        )
        if added or removed or changed:
            return True

    cov = evaluate_knob_coverage(
        store,
        declaration,
        snapshot,
        evaluated_cells=payload.get("evaluated_cells", ()),
        has_registered_declaration=bool(payload.get("has_registered_declaration", False)),
        as_of=as_of,
        replay=False,
    )
    return bool(cov.knobs_uncovered is not None and cov.knobs_uncovered > 0)


def _eval_alias_review(
    store: ParityStore,
    payload: Mapping[str, Any],
    *,
    snapshot: RegistrySnapshot | None,
    baseline_snap: RegistrySnapshot | None,
    snapshot_saved_cleanly: bool,
    live_alias_path: Path | None,
    disabled: bool,
) -> bool:
    review_setup = payload.get("review_setup") or {}
    if disabled:
        if snapshot is None or not snapshot_saved_cleanly:
            return False
        proposer = review_setup.get("proposer", DEFAULT_PROPOSER)
        reviewer = review_setup.get("reviewer", DEFAULT_REVIEWER)
        has_supersedes = False
        for batch in review_setup.get("review_batches", ()) or ():
            if any(str(r.get("supersedes", "")).strip() for r in batch.get("reviews", ())):
                has_supersedes = True
        if any(str(r.get("supersedes", "")).strip() for r in review_setup.get("reviews", ()) or ()):
            has_supersedes = True
        has_deferred = any(
            str(e.reason).startswith("deferred:") for e in snapshot.alias_map
        )
        return bool(
            (baseline_snap is not None and bool(review_setup.get("only_changed")))
            or has_supersedes
            or _same_session_distinct_dispatch(proposer, reviewer)
            or has_deferred
        )

    if snapshot is None or not snapshot_saved_cleanly:
        return False

    check_kwargs = _convert_check_kwargs(review_setup.get("check_kwargs") or {})
    try:
        chk = check_alias_review(
            snapshot.registry_id,
            baseline_registry_id=baseline_snap.registry_id if baseline_snap is not None else None,
            alias_map_path=live_alias_path,
            strict=True,
            emit_shadow=False,
            parity_store=store.root,
            **check_kwargs,
        )
    except (AliasMapReviewError, JudgementError):
        return True
    return not chk.ok


def eval_pf5_case(
    case: FamilyCase,
    disabled_gates: frozenset[str] = frozenset(),
) -> bool:
    """Evaluate one PF5 corpus case across ``G08``, ``G09``, and ``alias_review``."""
    payload = case.payload
    as_of = str(payload.get("as_of", DEFAULT_AS_OF))
    family_name = str(payload.get("family", "demo"))
    snapshot = _build_snapshot_from_dict(payload, default_family=family_name)

    baseline_raw = payload.get("baseline_snapshot")
    baseline_snap = (
        _build_snapshot_from_dict(baseline_raw, default_family=family_name)
        if isinstance(baseline_raw, Mapping)
        else None
    )

    with tempfile.TemporaryDirectory(prefix="bth_pf5_eval_") as tmp_str:
        tmp_path = Path(tmp_str)
        store = ParityStore(tmp_path / "store")

        if baseline_snap is not None:
            save_registry(store, baseline_snap)

        reg_override = payload.get("registry_override") or {}
        snapshot_saved_cleanly = _apply_registry_override(store, snapshot, reg_override)

        for raw_drift in payload.get("drift_records", ()):
            d_dict = dict(raw_drift)
            d_dict.setdefault("registry_id", snapshot.registry_id)
            save_drift_record(store, DriftRecord.from_dict(d_dict))

        expected_alias_sha = alias_map_sha256(snapshot.alias_map)
        for raw_prov in payload.get("proving_records", ()):
            p_dict = dict(raw_prov)
            p_dict.setdefault("registry_id", snapshot.registry_id)
            raw_sha = p_dict.get("alias_map_sha256", "__ACTUAL__")
            if raw_sha == "__ACTUAL__":
                p_dict["alias_map_sha256"] = expected_alias_sha
            elif raw_sha == "__MISMATCH__":
                p_dict["alias_map_sha256"] = hashlib.sha256(b"mismatched-alias-map").hexdigest()
            save_proving_record(store, p_dict)

        raw_decl = payload.get("declaration") or {}
        decl: dict[str, Any] = {
            "parity": dict(raw_decl.get("parity") or {"instrumentation": "instrumented", "badge_min_tier": "toy"}),
            "registry": {
                "registry_id": str(reg_override.get("override_registry_id") or snapshot.registry_id),
                "drift_status_max_age_days": int((raw_decl.get("registry") or {}).get("drift_status_max_age_days", 30)),
            },
        }
        if "waiver" in raw_decl:
            decl["waiver"] = list(raw_decl["waiver"])
        if "cell_plan" in raw_decl:
            decl["cell_plan"] = list(raw_decl["cell_plan"])

        replay_cfg = payload.get("replay") or {}
        replay_enabled = bool(replay_cfg.get("enabled", False))
        rec_drift_id = replay_cfg.get("recorded_drift_run_id")
        rec_drift_sha = replay_cfg.get("recorded_drift_sha256")
        if rec_drift_sha == "__ACTUAL__" and rec_drift_id:
            rec_drift_sha = _sha256_file(store.root / "drifts" / f"{rec_drift_id}.json")
        rec_prov_id = replay_cfg.get("recorded_proving_run_id")
        rec_prov_sha = replay_cfg.get("recorded_proving_sha256")
        if rec_prov_sha == "__ACTUAL__" and rec_prov_id:
            rec_prov_sha = _sha256_file(store.root / "proving" / f"{rec_prov_id}.json")

        live_alias_path: Path | None = None
        if snapshot_saved_cleanly and "alias_review" not in disabled_gates:
            live_alias_path = _seed_review_ledger(
                store,
                snapshot,
                baseline_snap,
                payload,
                tmp_path=tmp_path,
            )

        loaded_snapshot: RegistrySnapshot | None = None
        if snapshot_saved_cleanly:
            try:
                loaded_snapshot = load_registry(store, snapshot.registry_id)
            except (FileNotFoundError, RegistryIntegrityError, ValueError):
                loaded_snapshot = None

        g08_hit = _eval_g08(
            store,
            decl,
            payload,
            snapshot=loaded_snapshot,
            as_of=as_of,
            replay_enabled=replay_enabled,
            rec_drift_id=rec_drift_id,
            rec_drift_sha=rec_drift_sha,
            rec_prov_id=rec_prov_id,
            rec_prov_sha=rec_prov_sha,
            disabled="G08" in disabled_gates,
        )
        g09_hit = _eval_g09(
            store,
            decl,
            payload,
            snapshot=loaded_snapshot,
            as_of=as_of,
            tmp_path=tmp_path,
            disabled="G09" in disabled_gates,
        )
        ar_hit = _eval_alias_review(
            store,
            payload,
            snapshot=loaded_snapshot,
            baseline_snap=baseline_snap,
            snapshot_saved_cleanly=snapshot_saved_cleanly,
            live_alias_path=live_alias_path,
            disabled="alias_review" in disabled_gates,
        )
        return bool(g08_hit or g09_hit or ar_hit)


def run_pf5_promotion(
    *,
    repo_root: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    shadow_log_dir: Path | str | None = None,
    cases: Sequence[FamilyCase] | None = None,
    confidence: float = 0.95,
    min_lower_bound: float = DEFAULT_MIN_LOWER_BOUND,
    min_positives: int = DEFAULT_MIN_FAMILY_POSITIVES,
    min_negatives: int = DEFAULT_MIN_FAMILY_NEGATIVES,
    min_owner_confirmed_pos: int = DEFAULT_MIN_OWNER_CONFIRMED_POS,
    min_owner_confirmed_neg: int = DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    min_exercised_positives: int = DEFAULT_MIN_EXERCISED_POSITIVES,
    min_exercised_negatives: int = DEFAULT_MIN_EXERCISED_NEGATIVES,
    implementer_session_ids: Collection[str] = (),
    dry_run: bool = False,
) -> FamilyPromotionReport:
    """Evaluate PF5 §7.7 promotion readiness over the committed or supplied PF5 corpus."""
    resolved_root = (
        Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[4]
    )
    resolved_ms_dir = (
        Path(mode_state_dir).resolve()
        if mode_state_dir is not None
        else (resolved_root / ".praxia" / "mode_state")
    )
    loaded_cases = list(cases) if cases is not None else load_family_corpus(resolved_root, PF5_FAMILY)

    if shadow_log_dir is None:
        with tempfile.TemporaryDirectory(prefix="bth_pf5_shadow_") as tmp_sdir:
            return evaluate_family_promotion(
                PF5_FAMILY,
                loaded_cases,
                eval_pf5_case,
                mode_state_dir=resolved_ms_dir,
                shadow_log_dir=Path(tmp_sdir) / "shadow",
                repo_root=resolved_root,
                confidence=confidence,
                min_lower_bound=min_lower_bound,
                min_positives=min_positives,
                min_negatives=min_negatives,
                min_owner_confirmed_pos=min_owner_confirmed_pos,
                min_owner_confirmed_neg=min_owner_confirmed_neg,
                min_exercised_positives=min_exercised_positives,
                min_exercised_negatives=min_exercised_negatives,
                implementer_session_ids=implementer_session_ids,
                dry_run=dry_run,
            )

    return evaluate_family_promotion(
        PF5_FAMILY,
        loaded_cases,
        eval_pf5_case,
        mode_state_dir=resolved_ms_dir,
        shadow_log_dir=shadow_log_dir,
        repo_root=resolved_root,
        confidence=confidence,
        min_lower_bound=min_lower_bound,
        min_positives=min_positives,
        min_negatives=min_negatives,
        min_owner_confirmed_pos=min_owner_confirmed_pos,
        min_owner_confirmed_neg=min_owner_confirmed_neg,
        min_exercised_positives=min_exercised_positives,
        min_exercised_negatives=min_exercised_negatives,
        implementer_session_ids=implementer_session_ids,
        dry_run=dry_run,
    )


__all__ = [
    "PF5_FAMILY",
    "PF5_GATES",
    "eval_pf5_case",
    "run_pf5_promotion",
]
