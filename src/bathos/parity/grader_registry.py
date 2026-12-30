"""Grader registry checks: G08 (registry & drift), G09 (knob coverage), G19 (tier & axis bounds).

Implements Spec 261123 §3.10, §3.11.2, §3.15.6, §4.1–§4.4 (WP05e / #6958):
- G08: Load and verify ``RegistrySnapshot`` + latest non-future ``DriftRecord`` within
  ``drift_status_max_age_days`` at ``as_of``, pinning ``drift_run_id`` + ``drift_result_sha256``
  in ``grade_inputs`` for deterministic ``grade --verify`` replay.
- G09 (D4): Denominator = non-excluded ``upstream=True`` alias-map rows plus any unmapped
  ``surface.knobs`` ref (failing closed as uncovered). ``exclusion`` and ``extension``
  (``upstream=False``) rows are reported separately and excluded from the denominator.
  Supports 5-branch satisfaction: planned cell, verified ``inert``, verified ``refused``,
  declared ``[[waiver]]``, and black-box ``not_exposed``. Pins ``proving_run_id`` +
  ``proving_result_sha256`` in ``grade_inputs``.
- G19: On ``data_tier == "production_shape"`` cells with usable runs, validates pooled
  ``input_shapes`` and ``dataset_sha256`` on every pooled manifest against ``AxisBounds``
  in the registry snapshot, failing closed (``verdict="fail"``, ``flag="tier_shortfall"``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bathos.errors import ParityVerifyError
from bathos.parity.own_path import PARITY_RUN_ADAPTER
from bathos.parity.schema import DATA_TIER_RANK, is_sha256_hex
from bathos.parity.store import ParityStore, validate_safe_store_segment
from bathos.registry.alias_map import alias_map_sha256
from bathos.registry.models import AliasEntry, AxisEntry, DriftRecord, RegistrySnapshot
from bathos.registry.store import (
    RegistryIntegrityError,
    list_drift_records,
    list_proving_records,
    load_registry,
)

FLAG_REGISTRY_UNVERIFIED = "registry_unverified"
FLAG_TIER_SHORTFALL = "tier_shortfall"
FLAG_NOT_EXPOSED = "not_exposed"

VERIFIED_DRIFT_STATUSES = frozenset({"pass", "upstream_moved"})


def _parse_iso_utc(raw_ts: datetime | str) -> datetime:
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    else:
        text = str(raw_ts).strip()
        if not text:
            raise ValueError("empty timestamp")
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cell_setting_matches_dict(cell: Mapping[str, Any], selector: Mapping[str, Any]) -> bool:
    if "cell_id" in selector and str(selector["cell_id"]) != str(cell.get("cell_id", "")):
        return False
    matched_any_field = "cell_id" in selector
    for field in ("component_id", "use_id", "data_tier", "pairing"):
        if field in selector:
            matched_any_field = True
            if str(selector[field]) != str(cell.get(field, "")):
                return False
    if "axis_value" in selector:
        matched_any_field = True
        sel_ax = selector["axis_value"]
        cell_ax = cell.get("axis_value")
        if not isinstance(sel_ax, Mapping) or not isinstance(cell_ax, Mapping):
            return False
        for k, v in sel_ax.items():
            if k not in cell_ax or cell_ax[k] != v:
                return False
    if "knob_setting" in selector:
        matched_any_field = True
        sel_ks = selector["knob_setting"]
        cell_ks = cell.get("knob_setting")
        if not isinstance(sel_ks, Mapping) or not isinstance(cell_ks, Mapping):
            return False
        for k, v in sel_ks.items():
            if k not in cell_ks or cell_ks[k] != v:
                return False
    return matched_any_field


def waiver_matches_cell(
    waiver: Mapping[str, Any],
    cell: Mapping[str, Any],
    *,
    instrumentation: str,
) -> bool:
    """Return True iff *waiver* validly waives *cell* (respecting ``not_exposed`` rules)."""
    if str(waiver.get("reason_code", "")) == "not_exposed" and instrumentation != "black_box":
        return False
    sel = waiver.get("cell_selector")
    cid = str(cell.get("cell_id", ""))
    if isinstance(sel, str):
        s = sel.strip()
        if not s:
            return False
        return bool(s == cid or s == f"cell:{cid}")
    if isinstance(sel, Mapping):
        return _cell_setting_matches_dict(cell, sel)
    return False


def _extract_waiver_knob_keys(
    waiver: Mapping[str, Any],
    *,
    matched_waived_cells: Sequence[Mapping[str, Any]] = (),
) -> set[str]:
    keys: set[str] = set()
    for cell in matched_waived_cells:
        ks = cell.get("knob_setting")
        if isinstance(ks, Mapping):
            keys.update(str(k) for k in ks if str(k).strip())

    sel = waiver.get("cell_selector")
    if isinstance(sel, str):
        s = sel.strip()
        if s.startswith("knob:"):
            name = s[len("knob:") :].strip()
            if name:
                keys.add(name)
        elif s.startswith("knob_setting:"):
            rest = s[len("knob_setting:") :].strip()
            if rest.startswith("{"):
                try:
                    parsed = json.loads(rest)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, Mapping):
                    keys.update(str(k) for k in parsed if str(k).strip())
            elif "=" in rest:
                k_name = rest.split("=", 1)[0].strip()
                if k_name:
                    keys.add(k_name)
            elif rest:
                keys.add(rest)
        elif s and not s.startswith("cell:") and not (len(s) == 16 and all(c in "0123456789abcdef" for c in s)):
            keys.add(s)
    elif isinstance(sel, Mapping):
        ks = sel.get("knob_setting")
        if isinstance(ks, Mapping):
            keys.update(str(k) for k in ks if str(k).strip())
    return keys


def waiver_target_keys_for_declaration(
    waiver: Mapping[str, Any],
    *,
    counted_cells: Sequence[Mapping[str, Any]] = (),
    instrumentation: str = "instrumented",
) -> set[str]:
    """Return knob names/selectors targeted by *waiver* for dedup with ``refused_by_design``."""
    matched = [
        c
        for c in counted_cells
        if c.get("verdict") == "waived" and waiver_matches_cell(waiver, c, instrumentation=instrumentation)
    ]
    return _extract_waiver_knob_keys(waiver, matched_waived_cells=matched)


@dataclass(frozen=True)
class RegistryDriftCheckResult:
    """Outcome of G08 registry snapshot & drift freshness verification."""

    registry_id: str
    snapshot: RegistrySnapshot | None
    verified: bool
    reason: str  # verified | registry_missing | registry_corrupt | drift_missing | registry_unverified
    drift_run_id: str | None
    drift_result_sha256: str | None
    drift_record: DriftRecord | None
    registry_id_changed: bool
    detail: str = ""


def _load_pinned_drift_record(
    store: ParityStore,
    *,
    registry_id: str,
    drift_run_id: str,
    expected_sha256: str | None,
    as_of_dt: datetime,
) -> tuple[DriftRecord, str]:
    try:
        seg = validate_safe_store_segment(drift_run_id, "drift_run_id")
    except ValueError as exc:
        raise ParityVerifyError(f"Invalid recorded grade_inputs.drift_run_id {drift_run_id!r}: {exc}") from exc
    if not isinstance(expected_sha256, str) or not is_sha256_hex(expected_sha256):
        raise ParityVerifyError(
            f"Recorded drift_run_id {drift_run_id!r} missing valid grade_inputs.drift_result_sha256"
        )
    target = store.root / "drifts" / f"{seg}.json"
    if not target.is_file():
        raise ParityVerifyError(
            f"Pinned drift record {drift_run_id!r} is missing from {store.root}"
        )
    actual_sha = _sha256_file(target)
    if actual_sha != expected_sha256.lower():
        raise ParityVerifyError(
            f"Drift record {drift_run_id!r} sha256 {actual_sha!r} differs from recorded "
            f"drift_result_sha256 {expected_sha256!r}"
        )
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        rec = DriftRecord.from_dict(payload)
    except Exception as exc:
        raise ParityVerifyError(f"Pinned drift record {drift_run_id!r} is corrupt: {exc}") from exc
    if rec.registry_id != registry_id:
        raise ParityVerifyError(
            f"Pinned drift record {drift_run_id!r} belongs to registry {rec.registry_id!r}, "
            f"not {registry_id!r}"
        )
    try:
        rec_ts = _parse_iso_utc(rec.timestamp)
    except ValueError as exc:
        raise ParityVerifyError(
            f"Pinned drift record {drift_run_id!r} has invalid timestamp {rec.timestamp!r}: {exc}"
        ) from exc
    if rec_ts > as_of_dt:
        raise ParityVerifyError(
            f"Pinned drift record {drift_run_id!r} timestamp {rec.timestamp!r} is after as_of"
        )
    return rec, actual_sha


def evaluate_registry_drift(
    store: ParityStore,
    declaration: Mapping[str, Any],
    *,
    as_of: str,
    replay: bool = False,
    recorded_drift_run_id: str | None = None,
    recorded_drift_sha256: str | None = None,
    baseline_declaration: Mapping[str, Any] | None = None,
) -> RegistryDriftCheckResult:
    """Evaluate G08: load ``RegistrySnapshot`` and verify ``DriftRecord`` freshness at ``as_of``."""
    reg_sec = declaration.get("registry", {})
    registry_id = str(reg_sec.get("registry_id", "")).strip().lower()
    max_age_days = int(reg_sec.get("drift_status_max_age_days", 30))
    as_of_dt = _parse_iso_utc(as_of)

    base_reg_id = ""
    if isinstance(baseline_declaration, Mapping):
        base_reg_id = str(baseline_declaration.get("registry", {}).get("registry_id", "")).strip().lower()
    registry_id_changed = bool(base_reg_id and registry_id and base_reg_id != registry_id)

    pinned_drift: DriftRecord | None = None
    pinned_drift_sha: str | None = None
    if replay and recorded_drift_run_id is not None:
        pinned_drift, pinned_drift_sha = _load_pinned_drift_record(
            store,
            registry_id=registry_id,
            drift_run_id=recorded_drift_run_id,
            expected_sha256=recorded_drift_sha256,
            as_of_dt=as_of_dt,
        )

    snapshot: RegistrySnapshot | None = None
    if not is_sha256_hex(registry_id):
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=None,
            verified=False,
            reason="registry_missing",
            drift_run_id=pinned_drift.drift_run_id if pinned_drift else None,
            drift_result_sha256=pinned_drift_sha,
            drift_record=pinned_drift,
            registry_id_changed=registry_id_changed,
            detail=f"invalid registry_id {registry_id!r}",
        )

    try:
        snapshot = load_registry(store, registry_id)
    except FileNotFoundError as exc:
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=None,
            verified=False,
            reason="registry_missing",
            drift_run_id=pinned_drift.drift_run_id if pinned_drift else None,
            drift_result_sha256=pinned_drift_sha,
            drift_record=pinned_drift,
            registry_id_changed=registry_id_changed,
            detail=str(exc),
        )
    except (RegistryIntegrityError, ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=None,
            verified=False,
            reason="registry_corrupt",
            drift_run_id=pinned_drift.drift_run_id if pinned_drift else None,
            drift_result_sha256=pinned_drift_sha,
            drift_record=pinned_drift,
            registry_id_changed=registry_id_changed,
            detail=str(exc),
        )

    drift_rec: DriftRecord | None = None
    drift_sha: str | None = None
    if replay:
        drift_rec = pinned_drift
        drift_sha = pinned_drift_sha
    else:
        try:
            all_drifts = list_drift_records(store, registry_id=registry_id)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return RegistryDriftCheckResult(
                registry_id=registry_id,
                snapshot=snapshot,
                verified=False,
                reason="registry_corrupt",
                drift_run_id=None,
                drift_result_sha256=None,
                drift_record=None,
                registry_id_changed=registry_id_changed,
                detail=f"corrupt drift records: {exc}",
            )
        candidates: list[tuple[datetime, str, DriftRecord]] = []
        for rec in all_drifts:
            try:
                rec_ts = _parse_iso_utc(rec.timestamp)
            except ValueError:
                continue
            if rec_ts <= as_of_dt:
                candidates.append((rec_ts, rec.drift_run_id, rec))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]))
            drift_rec = candidates[-1][2]
            seg = validate_safe_store_segment(drift_rec.drift_run_id, "drift_run_id")
            drift_path = store.root / "drifts" / f"{seg}.json"
            drift_sha = _sha256_file(drift_path)

    if drift_rec is None:
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=snapshot,
            verified=False,
            reason="drift_missing",
            drift_run_id=None,
            drift_result_sha256=None,
            drift_record=None,
            registry_id_changed=registry_id_changed,
            detail=f"no drift record for registry {registry_id} at <= {as_of}",
        )

    drift_ts = _parse_iso_utc(drift_rec.timestamp)
    age = as_of_dt - drift_ts
    max_age = timedelta(days=max_age_days)
    if drift_rec.status not in VERIFIED_DRIFT_STATUSES:
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=snapshot,
            verified=False,
            reason="registry_unverified",
            drift_run_id=drift_rec.drift_run_id,
            drift_result_sha256=drift_sha,
            drift_record=drift_rec,
            registry_id_changed=registry_id_changed,
            detail=f"drift status is {drift_rec.status!r}",
        )
    if age > max_age:
        return RegistryDriftCheckResult(
            registry_id=registry_id,
            snapshot=snapshot,
            verified=False,
            reason="registry_unverified",
            drift_run_id=drift_rec.drift_run_id,
            drift_result_sha256=drift_sha,
            drift_record=drift_rec,
            registry_id_changed=registry_id_changed,
            detail=f"drift age {age} exceeds drift_status_max_age_days={max_age_days}",
        )

    return RegistryDriftCheckResult(
        registry_id=registry_id,
        snapshot=snapshot,
        verified=True,
        reason="verified",
        drift_run_id=drift_rec.drift_run_id,
        drift_result_sha256=drift_sha,
        drift_record=drift_rec,
        registry_id_changed=registry_id_changed,
        detail=drift_rec.status_detail,
    )


@dataclass(frozen=True)
class KnobCoverageResult:
    """Outcome of G09 full-knob-coverage evaluation (D4)."""

    knobs_non_excluded: int | None
    knobs_covered: int | None
    knobs_uncovered: int | None
    knobs_excluded: int | None
    knobs_extension: int | None
    extension_knobs: tuple[str, ...]
    excluded_knobs: tuple[str, ...]
    uncovered_knobs: tuple[str, ...]
    refused_waivers: tuple[dict[str, Any], ...]
    proving_run_id: str | None
    proving_result_sha256: str | None


def _load_pinned_proving_record(
    store: ParityStore,
    *,
    registry_id: str,
    expected_alias_sha: str,
    proving_run_id: str,
    expected_sha256: str | None,
    as_of_dt: datetime,
) -> tuple[dict[str, Any], str]:
    try:
        seg = validate_safe_store_segment(proving_run_id, "proving_run_id")
    except ValueError as exc:
        raise ParityVerifyError(
            f"Invalid recorded grade_inputs.proving_run_id {proving_run_id!r}: {exc}"
        ) from exc
    if not isinstance(expected_sha256, str) or not is_sha256_hex(expected_sha256):
        raise ParityVerifyError(
            f"Recorded proving_run_id {proving_run_id!r} missing valid grade_inputs.proving_result_sha256"
        )
    target = store.root / "proving" / f"{seg}.json"
    if not target.is_file():
        raise ParityVerifyError(
            f"Pinned proving record {proving_run_id!r} is missing from {store.root}"
        )
    actual_sha = _sha256_file(target)
    if actual_sha != expected_sha256.lower():
        raise ParityVerifyError(
            f"Proving record {proving_run_id!r} sha256 {actual_sha!r} differs from recorded "
            f"proving_result_sha256 {expected_sha256!r}"
        )
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ParityVerifyError(f"Pinned proving record {proving_run_id!r} is corrupt: {exc}") from exc
    if not isinstance(payload, dict):
        raise ParityVerifyError(f"Pinned proving record {proving_run_id!r} must be a JSON object")
    rec_reg_id = str(payload.get("registry_id", "")).strip().lower()
    if rec_reg_id and rec_reg_id != registry_id:
        raise ParityVerifyError(
            f"Pinned proving record {proving_run_id!r} belongs to registry {rec_reg_id!r}, "
            f"not {registry_id!r}"
        )
    rec_alias_sha = str(payload.get("alias_map_sha256", "")).strip().lower()
    if rec_alias_sha and rec_alias_sha != expected_alias_sha:
        raise ParityVerifyError(
            f"Pinned proving record {proving_run_id!r} alias_map_sha256 {rec_alias_sha!r} "
            f"differs from snapshot {expected_alias_sha!r}"
        )
    raw_ts = str(payload.get("timestamp", "")).strip()
    if raw_ts:
        try:
            rec_ts = _parse_iso_utc(raw_ts)
        except ValueError as exc:
            raise ParityVerifyError(
                f"Pinned proving record {proving_run_id!r} has invalid timestamp {raw_ts!r}: {exc}"
            ) from exc
        if rec_ts > as_of_dt:
            raise ParityVerifyError(
                f"Pinned proving record {proving_run_id!r} timestamp {raw_ts!r} is after as_of"
            )
    return payload, actual_sha


def _select_proving_record(
    store: ParityStore,
    *,
    registry_id: str,
    expected_alias_sha: str,
    as_of_dt: datetime,
    replay: bool,
    recorded_proving_run_id: str | None,
    recorded_proving_sha256: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if replay:
        if recorded_proving_run_id is None:
            return None, None, None
        rec, rec_sha = _load_pinned_proving_record(
            store,
            registry_id=registry_id,
            expected_alias_sha=expected_alias_sha,
            proving_run_id=recorded_proving_run_id,
            expected_sha256=recorded_proving_sha256,
            as_of_dt=as_of_dt,
        )
        return rec, recorded_proving_run_id, rec_sha

    candidates: list[tuple[datetime, str, dict[str, Any]]] = []
    for rec in list_proving_records(store):
        rec_reg_id = str(rec.get("registry_id", "")).strip().lower()
        rec_alias_sha = str(rec.get("alias_map_sha256", "")).strip().lower()
        if rec_reg_id:
            if rec_reg_id != registry_id:
                continue
        elif rec_alias_sha != expected_alias_sha:
            continue
        if rec_alias_sha and rec_alias_sha != expected_alias_sha:
            continue
        raw_ts = str(rec.get("timestamp", "")).strip()
        if raw_ts:
            try:
                rec_ts = _parse_iso_utc(raw_ts)
            except ValueError:
                continue
            if rec_ts > as_of_dt:
                continue
        else:
            rec_ts = datetime.min.replace(tzinfo=UTC)
        pid = str(rec.get("proving_run_id", "")).strip()
        if not pid:
            continue
        candidates.append((rec_ts, pid, rec))

    if not candidates:
        return None, None, None
    candidates.sort(key=lambda item: (item[0], item[1]))
    chosen_id = candidates[-1][1]
    chosen = candidates[-1][2]
    seg = validate_safe_store_segment(chosen_id, "proving_run_id")
    proving_path = store.root / "proving" / f"{seg}.json"
    return chosen, chosen_id, _sha256_file(proving_path)


def evaluate_knob_coverage(
    store: ParityStore,
    declaration: Mapping[str, Any],
    snapshot: RegistrySnapshot | None,
    *,
    evaluated_cells: Sequence[Mapping[str, Any]],
    has_registered_declaration: bool,
    as_of: str,
    replay: bool = False,
    recorded_proving_run_id: str | None = None,
    recorded_proving_sha256: str | None = None,
) -> KnobCoverageResult:
    """Evaluate G09 full knob coverage against *snapshot* and *declaration* (D4)."""
    if snapshot is None:
        if replay and recorded_proving_run_id is not None:
            reg_id = str(declaration.get("registry", {}).get("registry_id", "")).strip().lower()
            _load_pinned_proving_record(
                store,
                registry_id=reg_id,
                expected_alias_sha="",
                proving_run_id=recorded_proving_run_id,
                expected_sha256=recorded_proving_sha256,
                as_of_dt=_parse_iso_utc(as_of),
            )
        return KnobCoverageResult(
            knobs_non_excluded=None,
            knobs_covered=None,
            knobs_uncovered=None,
            knobs_excluded=None,
            knobs_extension=None,
            extension_knobs=(),
            excluded_knobs=(),
            uncovered_knobs=(),
            refused_waivers=(),
            proving_run_id=recorded_proving_run_id if replay else None,
            proving_result_sha256=recorded_proving_sha256 if (replay and recorded_proving_run_id) else None,
        )

    as_of_dt = _parse_iso_utc(as_of)
    expected_alias_sha = alias_map_sha256(snapshot.alias_map)
    proving_rec, proving_run_id, proving_sha = _select_proving_record(
        store,
        registry_id=snapshot.registry_id,
        expected_alias_sha=expected_alias_sha,
        as_of_dt=as_of_dt,
        replay=replay,
        recorded_proving_run_id=recorded_proving_run_id,
        recorded_proving_sha256=recorded_proving_sha256,
    )

    parity_cfg = declaration.get("parity", {})
    instrumentation = str(parity_cfg.get("instrumentation", "instrumented"))
    badge_min_tier = str(parity_cfg.get("badge_min_tier", "production_shape"))
    min_rank = DATA_TIER_RANK.get(badge_min_tier, 2)

    # Index proving results by ref
    proving_rows_by_ref: dict[str, Mapping[str, Any]] = {}
    proving_waivers_by_ref: dict[str, Mapping[str, Any]] = {}
    if isinstance(proving_rec, Mapping):
        for prow in proving_rec.get("rows", ()) or ():
            if isinstance(prow, Mapping) and prow.get("ref"):
                proving_rows_by_ref[str(prow["ref"])] = prow
        for pw in proving_rec.get("waivers", ()) or ():
            if isinstance(pw, Mapping) and pw.get("ref"):
                proving_waivers_by_ref[str(pw["ref"])] = pw

    counted_covering_knob_keys: set[str] = set()
    waived_cells: list[Mapping[str, Any]] = []
    not_exposed_knob_keys: set[str] = set()
    for cell in evaluated_cells:
        cell_tier = str(cell.get("data_tier", "toy"))
        tier_rank = DATA_TIER_RANK.get(cell_tier, 0)
        is_exp_flag = bool(cell.get("exploratory", False)) and has_registered_declaration
        if tier_rank < min_rank or is_exp_flag:
            continue
        ks = cell.get("knob_setting")
        ks_keys = {str(k) for k in ks if str(k).strip()} if isinstance(ks, Mapping) else set()
        verdict = str(cell.get("verdict", ""))
        flags = set(cell.get("flags", ()) or ())
        if verdict == "waived":
            waived_cells.append(cell)
            continue
        if FLAG_NOT_EXPOSED in flags or bool(cell.get("not_exposed", False)):
            if instrumentation == "black_box":
                not_exposed_knob_keys.update(ks_keys)
            continue
        if verdict == "not_covered":
            continue
        counted_covering_knob_keys.update(ks_keys)

    # Also collect black-box not_exposed from cell_plan in case cell verdict wasn't annotated directly
    if instrumentation == "black_box":
        for pc in declaration.get("cell_plan", ()) or ():
            if not isinstance(pc, Mapping) or not pc.get("not_exposed"):
                continue
            cell_tier = str(pc.get("data_tier", "toy"))
            tier_rank = DATA_TIER_RANK.get(cell_tier, 0)
            is_exp_flag = bool(pc.get("exploratory", False)) and has_registered_declaration
            if tier_rank < min_rank or is_exp_flag:
                continue
            ks = pc.get("knob_setting")
            if isinstance(ks, Mapping):
                not_exposed_knob_keys.update(str(k) for k in ks if str(k).strip())

    # Collect waived knob keys from declared [[waiver]] blocks
    waived_knob_keys: set[str] = set()
    for w in declaration.get("waiver", ()) or ():
        if not isinstance(w, Mapping):
            continue
        if str(w.get("reason_code", "")) == "not_exposed" and instrumentation != "black_box":
            continue
        matched_cells = [
            c for c in waived_cells if waiver_matches_cell(w, c, instrumentation=instrumentation)
        ]
        waived_knob_keys.update(_extract_waiver_knob_keys(w, matched_waived_cells=matched_cells))

    # Partition alias_map and unmapped surface knobs per D4
    upstream_rows = [r for r in snapshot.alias_map if r.upstream]
    mapped_upstream_refs = {r.ref for r in upstream_rows}
    excluded_rows = [r for r in upstream_rows if r.equivalence == "exclusion"]
    extension_rows = [r for r in snapshot.alias_map if not r.upstream]
    denom_rows: list[AliasEntry] = [r for r in upstream_rows if r.equivalence != "exclusion"]
    unmapped_surface_refs = sorted(
        k.ref for k in snapshot.surface.knobs if k.ref not in mapped_upstream_refs
    )

    covered = 0
    uncovered_refs: list[str] = list(unmapped_surface_refs)
    refused_waivers: list[dict[str, Any]] = []

    for row in denom_rows:
        names = {row.ref, *(t for t in row.targets if t)}
        # Branch (a): counted non-waived non-not_exposed planned cell >= badge_min_tier
        if names & counted_covering_knob_keys:
            covered += 1
            continue
        # Branch (b): verified inert in ProvingRecord
        prow = proving_rows_by_ref.get(row.ref)
        if (
            row.kind == "inert"
            and prow is not None
            and prow.get("kind") == "inert"
            and prow.get("status") == "proved_inert"
        ):
            covered += 1
            continue
        # Branch (c): verified refused in ProvingRecord
        if (
            row.kind == "refused"
            and prow is not None
            and prow.get("kind") == "refused"
            and prow.get("status") == "refused_by_design"
        ):
            covered += 1
            pw = proving_waivers_by_ref.get(row.ref)
            if pw is not None:
                refused_waivers.append(dict(pw))
            else:
                refused_waivers.append(
                    {
                        "ref": row.ref,
                        "targets": list(row.targets),
                        "cell_selector": row.targets[0] if row.targets else row.ref,
                        "reason_code": "refused_by_design",
                        "label": "refused by design",
                        "reason_text": row.note,
                    }
                )
            continue
        # Branch (d): declared [[waiver]] matching ref or targets
        if names & waived_knob_keys:
            continue
        # Branch (e): black-box not_exposed
        if instrumentation == "black_box" and (names & not_exposed_knob_keys):
            continue
        uncovered_refs.append(row.ref)

    uncovered_refs.sort()
    denom_total = len(denom_rows) + len(unmapped_surface_refs)
    return KnobCoverageResult(
        knobs_non_excluded=denom_total,
        knobs_covered=covered,
        knobs_uncovered=len(uncovered_refs),
        knobs_excluded=len(excluded_rows),
        knobs_extension=len(extension_rows),
        extension_knobs=tuple(sorted(r.ref for r in extension_rows)),
        excluded_knobs=tuple(sorted(r.ref for r in excluded_rows)),
        uncovered_knobs=tuple(uncovered_refs),
        refused_waivers=tuple(refused_waivers),
        proving_run_id=proving_run_id,
        proving_result_sha256=proving_sha,
    )


def _extract_manifest_shapes(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """Return all recorded ``input_shapes`` maps on *manifest*, or ``None`` if any required shape is missing."""
    top_shapes = manifest.get("input_shapes")
    per_input = manifest.get("per_input")
    if isinstance(top_shapes, Mapping) and top_shapes:
        shapes_list: list[Mapping[str, Any]] = [top_shapes]
        if isinstance(per_input, Mapping):
            for entry in per_input.values():
                if isinstance(entry, Mapping) and isinstance(entry.get("input_shapes"), Mapping):
                    shapes_list.append(entry["input_shapes"])
        return shapes_list
    if isinstance(per_input, Mapping) and per_input:
        per_shapes: list[Mapping[str, Any]] = []
        for entry in per_input.values():
            if not isinstance(entry, Mapping):
                return None
            es = entry.get("input_shapes")
            if not isinstance(es, Mapping) or not es:
                return None
            per_shapes.append(es)
        return per_shapes
    return None


def _resolve_manifest_dataset_sha(
    manifest: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
) -> str:
    ds_sha = str(manifest.get("dataset_sha256", "")).strip()
    if ds_sha:
        return ds_sha
    corpus_sha = str(plan_cell.get("corpus_sha256", "")).strip()
    if corpus_sha:
        return corpus_sha
    inp = manifest.get("input_sha256")
    if isinstance(inp, Mapping):
        ours = inp.get("ours")
        if isinstance(ours, Sequence) and not isinstance(ours, (str, bytes)) and len(ours) == 1:
            return str(ours[0]).strip()
    return ""


_MEASURED_AXIS_RE = re.compile(r"^.+\.\d+$")


def _name_axes_by_length(
    shapes: Mapping[str, Any], bounds: Mapping[str, tuple[int, int]]
) -> tuple[Mapping[str, Any], dict[str, list[str]]]:
    """*shapes* with the registry's dimension names given to measured axes (``x.0``), and which.

    Only when no name is there yet and the lengths leave one choice: every axis is inside the bounds
    of exactly one name, every name has an axis, and the axes of a name have one length.
    """
    axes = {k: v for k, v in shapes.items() if _MEASURED_AXIS_RE.match(k)}
    if not axes or any(dim in shapes for dim in bounds):
        return shapes, {}
    given: dict[str, list[str]] = {dim: [] for dim in bounds}
    for axis, length in axes.items():
        fits = [dim for dim, (lo, hi) in bounds.items() if lo <= length <= hi]
        if len(fits) != 1:
            return shapes, {}
        given[fits[0]].append(axis)
    if any(len({axes[a] for a in found}) != 1 for found in given.values()):
        return shapes, {}
    return {**shapes, **{dim: axes[found[0]] for dim, found in given.items()}}, given


def _how_to_give_shapes(manifest: Mapping[str, Any], shapes: Mapping[str, Any] | None) -> str:
    adapter = manifest.get("adapter")
    if not (isinstance(adapter, Mapping) and adapter.get("name") == PARITY_RUN_ADAPTER):
        return (
            "Give write_cell_evidence the real lengths, input_shapes={<registry dimension>: "
            "<length>, ...}, and run the cell again."
        )
    if not shapes:
        return "Run the cell again with parity-run and ingest the new bundle: that measures them."
    measured = ", ".join(f"{k}={v}" for k, v in shapes.items() if _MEASURED_AXIS_RE.match(k))
    return (
        f"Measured input axes: {measured or 'none'}. If the lengths are right, name the axes in "
        '[io.input_dims] of the adapter manifest (<registry dimension> = "<input>.<axis>", for '
        'example items = "x.0") and run parity-run and ingest again.'
    )


def check_cell_tier_bounds(
    plan_cell: Mapping[str, Any],
    usable_manifests: Sequence[Mapping[str, Any]],
    snapshot: RegistrySnapshot | None,
    *,
    notes_out: list[str] | None = None,
    cell_id: str = "",
) -> tuple[str | None, list[str]]:
    """Evaluate G19 ``production_shape`` axis bounds across ALL pooled *usable_manifests*.

    Returns ``("fail", ["tier_shortfall"])`` on any missing/violated bound or missing ``input_shapes``,
    or ``(None, [])`` when compliant or not applicable. *notes_out* gets the reason of a failure, and
    a note when parity-run's measured axes were given their registry names by length.
    """
    if str(plan_cell.get("data_tier", "")) != "production_shape" or not usable_manifests:
        return None, []
    notes = notes_out if notes_out is not None else []

    def fail(why: str) -> tuple[str, list[str]]:
        notes.append(f"That cell {cell_id[:12]} ran at production shape: {why}")
        return "fail", [FLAG_TIER_SHORTFALL]

    if snapshot is None:
        return fail("no verified registry gives the production_shape bounds.")

    prod_axes: list[AxisEntry] = [ax for ax in snapshot.axes if ax.tier == "production_shape"]
    if not prod_axes:
        return fail("the registry has no axis of tier production_shape.")

    axis_value = plan_cell.get("axis_value")
    if isinstance(axis_value, Mapping):
        matched = [ax for ax in prod_axes if ax.name in axis_value]
        applicable = matched if matched else prod_axes
        for ax in matched:
            if ax.values and axis_value[ax.name] not in ax.values:
                return fail(
                    f"{ax.name}={axis_value[ax.name]!r} is not one of the registry's values."
                )
    else:
        applicable = prod_axes

    for ax in applicable:
        if ax.bounds is None or not ax.bounds.is_populated():
            return fail(f"registry axis {ax.name!r} has no bounds.")

    named = {d: b for ax in applicable if ax.bounds for d, b in ax.bounds.shapes.items()}
    given: dict[str, None] = {}
    for manifest in usable_manifests:
        shapes_list = _extract_manifest_shapes(manifest)
        if not shapes_list:
            return fail(
                f"the evidence has no input_shapes. {_how_to_give_shapes(manifest, None)}"
            )
        ds_sha = _resolve_manifest_dataset_sha(manifest, plan_cell)
        for raw_shapes in shapes_list:
            shapes, by_length = _name_axes_by_length(raw_shapes, named)
            for ax in applicable:
                assert ax.bounds is not None
                violations = ax.bounds.validate_input_shapes(shapes, dataset_sha256=ds_sha)
                if violations:
                    return fail(
                        f"{'; '.join(violations)}. {_how_to_give_shapes(manifest, raw_shapes)}"
                    )
            given.update(dict.fromkeys(f"{d} = {', '.join(a)}" for d, a in by_length.items()))

    if given:
        notes.append(
            f"That the input axes of cell {cell_id[:12]} are the ones the registry names: they were "
            f"matched by length alone ({'; '.join(given)}). Name them in [io.input_dims] of the "
            "adapter manifest to settle it."
        )
    return None, []
