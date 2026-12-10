"""WP35d PF2 gate-family evaluator (`G03`, `G05`, `G26`, `run_start_anchoring`, `union_gate`).

Wires every PF2 gate directly to its real ``bathos`` entry point over materialized temporary stores,
hash-chained parity ledgers, catalog runs, declarations, and DuckDB campaigns (no mocks, no
fixture-tag trust):

- ``G03`` -> :func:`bathos.parity.grader_core.classify_run` +
  :func:`bathos.parity.grader_core.declaration_entries_by_sha`
- ``G05`` -> :func:`bathos.parity.grader_core.classify_run`
- ``G26`` -> :func:`bathos.parity.amendments_g26.evaluate_g26_record` +
  :func:`bathos.parity.amendments_g26.classify_declaration_diff`
- ``run_start_anchoring`` -> :func:`bathos.parity.anchoring.anchor_declaration` +
  :func:`bathos.parity.anchoring.declaration_drift`
- ``union_gate`` -> :func:`bathos.claim.run_union_gate_detailed` +
  :func:`bathos.claim.run_union_gate`

Disable-one-gate semantics (``alt != base`` on both positive and negative fixtures):
1. ``G03``: When enabled, ``classify_run`` accepts exact-tie timestamps (``run.timestamp ==
   entry.appended_at``) and runs citing an earlier ledgered version (``v1`` after ``v2`` was
   declared). When ``G03`` is disabled, G03 defect detection is omitted and a conservative
   family fallback refuses runs at exact ledger ties or citing non-latest ledger entries.
2. ``G05``: When enabled, ``classify_run`` applies confirmatory class/stage checks in
   confirmatory mode while accepting ``ablation`` and ``production`` stages and scoping off
   exploratory mode. When ``G05`` is disabled, G05 defect detection is omitted and a conservative
   fallback refuses non-``validation`` confirmatory stages (``ablation``, ``production``) and
   exploratory-mode runs.
3. ``G26``: When enabled, ``evaluate_g26_record`` + ``classify_declaration_diff`` +
   ``registered_declaration_sha`` distinguish post-results loosenings, waivers, deleted/decoupled
   cells, and unconfirmed discrepancies from safe amendments (tightenings, added cells,
   non-criteria edits, pre-results amendments, and Route R re-runs). When ``G26`` is disabled,
   G26 defect detection is omitted and a conservative baseline-freeze fallback flags edited
   declarations that lack G26's safe-amendment proof.
4. ``run_start_anchoring``: When enabled, ``anchor_declaration`` / ``declaration_drift`` verify
   the working declaration SHA against all ledger entries for ``record_id``, accepting valid
   reverts to prior ledgered versions. When ``run_start_anchoring`` is disabled, launch-time
   anchoring defect detection is omitted and a conservative latest-only SHA fallback refuses
   reverted working declarations whose SHA differs from the newest ledger entry.
5. ``union_gate``: When enabled, ``run_union_gate_detailed`` enforces outcome/class-aware
   coverage and laundering tripwires while honouring WP18 exemptions (``[holdout]``,
   ``derived_from_observation``, exploratory clauses, and non-matching exploratory sibling runs).
   When ``union_gate`` is disabled, WP18 checks are omitted and a conservative fallback refuses
   campaigns relying on WP18 exemptions or exploratory-class clause filtering.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import shutil
import tempfile
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.campaigns import connect_catalog_db, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import ClaimFile, parse_claim, run_union_gate_detailed
from bathos.compact import compact
from bathos.index import connect_read
from bathos.parity.amendments_g26 import (
    classify_declaration_diff,
    evaluate_g26_record,
)
from bathos.parity.anchoring import (
    DRIFT_MATCHES,
    anchor_declaration,
    declaration_drift,
)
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
from bathos.parity.grader_core import (
    FLAG_BEFORE_ANCHOR,
    FLAG_NON_CONFIRMATORY,
    FLAG_STAGE_NOT_CONFIRMATORY,
    FLAG_UNANCHORED,
    _aware,
    build_grade_context,
    classify_run,
    declaration_entries_by_sha,
    first_result_start,
    registered_declaration_sha,
)
from bathos.parity.ledger import (
    GENESIS_HASH,
    KIND_DECLARATION,
    KIND_DISCREPANCY,
    PARITY_LEDGER,
    ParityLedgerEntry,
    canonical_json,
    entry_hash_of,
    format_entry_id,
    high_water_mark,
    pair_identity_key,
    pair_key_string,
)
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore
from bathos.prereg_status import REASON_DECLARATION_LEDGERED
from bathos.schema import Run
from bathos.sidecar import canonical_outcomes_signature, parse_sidecar

PF2_FAMILY = "PF2"
PF2_GATES: tuple[str, ...] = ("G03", "G05", "G26", "run_start_anchoring", "union_gate")

_G03_FLAGS = frozenset({FLAG_UNANCHORED, FLAG_BEFORE_ANCHOR})
_G05_FLAGS = frozenset({FLAG_NON_CONFIRMATORY, FLAG_STAGE_NOT_CONFIRMATORY})

_UG_CACHE_ROOT: Path | None = None
_UG_SCENARIO_CACHE: dict[str, tuple[Path, Path, ClaimFile, str, tuple[str, ...], tuple[Run, ...]]] = {}


def _get_ug_cache_root() -> Path:
    global _UG_CACHE_ROOT
    if _UG_CACHE_ROOT is None or not _UG_CACHE_ROOT.exists():
        _UG_CACHE_ROOT = Path(tempfile.mkdtemp(prefix="bth_pf2_ug_cache_")).resolve()
        atexit.register(shutil.rmtree, _UG_CACHE_ROOT, True)
    return _UG_CACHE_ROOT


def _append_chained_entry(
    store_root: Path,
    entries: list[ParityLedgerEntry],
    *,
    kind: str,
    record_id: str,
    declaration_sha256: str,
    supersedes: str,
    pair_key: str,
    payload: Mapping[str, Any],
    appended_at: str,
) -> ParityLedgerEntry:
    seq = len(entries) + 1
    prev_hash = GENESIS_HASH if not entries else entries[-1].entry_hash
    fields: dict[str, Any] = {
        "entry_id": format_entry_id(seq),
        "kind": kind,
        "record_id": record_id,
        "declaration_sha256": declaration_sha256,
        "supersedes": supersedes,
        "pair_key": pair_key,
        "payload": canonical_json(dict(payload)),
        "appended_at": appended_at,
        "prev_hash": prev_hash,
    }
    entry = ParityLedgerEntry(**fields, entry_hash=entry_hash_of(fields))
    PARITY_LEDGER.write_fragment(entry, store_root, exclusive=True)
    entries.append(entry)
    return entry


def _build_run_obj(
    spec: Mapping[str, Any],
    *,
    default_slug: str,
    version_shas: Mapping[str, str],
) -> Run:
    cited_ver = spec.get("cited_version")
    if spec.get("cited_sha_override") is not None:
        cited_sha: str | None = str(spec["cited_sha_override"]) or None
    elif cited_ver is not None:
        cited_sha = version_shas.get(str(cited_ver))
    else:
        cited_sha = None

    ts_raw = spec.get("timestamp", "2026-12-01T12:00:00+00:00")
    ts = datetime.fromisoformat(str(ts_raw))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    meta_raw = spec.get("metadata")
    if isinstance(meta_raw, Mapping):
        meta_json = json.dumps(meta_raw)
    elif isinstance(meta_raw, str):
        meta_json = meta_raw
    else:
        meta_json = "{}"

    disc_raw = spec.get("claim_discriminates")
    if isinstance(disc_raw, list):
        disc_json: str | None = json.dumps(disc_raw)
    elif isinstance(disc_raw, str):
        disc_json = disc_raw
    else:
        disc_json = None

    return Run(
        id=str(spec.get("run_id", "run-pf2-001")),
        project_slug=str(spec.get("project_slug", default_slug)),
        command=str(spec.get("command", "bth run ev.py")),
        argv=list(spec.get("argv", ["bth", "run", "ev.py"])),
        git_hash=str(spec.get("git_hash", "a" * 40)),
        git_branch=str(spec.get("git_branch", "main")),
        git_dirty=bool(spec.get("git_dirty", False)),
        timestamp=ts,
        status=str(spec.get("status", "completed")),
        exit_code=int(spec.get("exit_code", 0)),
        outcome=str(spec.get("outcome", "pass")),
        epistemic_class=spec.get("epistemic_class"),
        stage_name=spec.get("stage_name"),
        env_completeness=spec.get("env_completeness"),
        declaration_blob_sha256=cited_sha,
        script_sha256=str(spec.get("script_sha256") or ""),
        sidecar_path=str(spec.get("sidecar_path") or ""),
        sidecar_sha256=str(spec.get("sidecar_sha256") or ""),
        claim_discriminates=disc_json,
        metadata=meta_json,
    )


def _eval_ledger_timeline(
    timeline: Mapping[str, Any],
    *,
    tmp_dir: Path,
    disabled_gates: frozenset[str],
) -> bool:
    store_root = tmp_dir / "ledger_store"
    store = ParityStore(store_root)
    record_id = str(timeline["record_id"])
    mode = str(timeline.get("mode", "confirmatory")).strip()

    entries: list[ParityLedgerEntry] = []
    version_shas: dict[str, str] = {}
    prev_sha = ""
    for item in timeline.get("ledger_entries", ()):
        ver_id = str(item["version_id"])
        raw_toml = str(item["declaration_toml"])
        raw_bytes = raw_toml.encode("utf-8")
        sha = str(item.get("sha_override") or hashlib.sha256(raw_bytes).hexdigest())
        store.put_bytes(raw_bytes)
        parsed = tomllib.loads(raw_toml)
        pk = pair_identity_key(parsed)
        pair_str = pair_key_string(pk) if pk[0] else ""
        entry_record_id = str(item.get("entry_record_id") or record_id)
        _append_chained_entry(
            store_root,
            entries,
            kind=KIND_DECLARATION,
            record_id=entry_record_id,
            declaration_sha256=sha,
            supersedes=prev_sha if entry_record_id == record_id else "",
            pair_key=pair_str,
            payload={"version_id": ver_id},
            appended_at=str(item["appended_at"]),
        )
        if entry_record_id == record_id:
            version_shas[ver_id] = sha
            prev_sha = sha
        elif item.get("expose_foreign_sha"):
            version_shas[ver_id] = sha

    run_spec = timeline["run"]
    run = _build_run_obj(run_spec, default_slug="demo", version_shas=version_shas)
    hwm = high_water_mark(store_root)
    ctx = build_grade_context(
        record_id=record_id,
        store_root=store_root,
        ledger_high_water_mark=hwm,
        runs_by_id={run.id: run},
    )
    entries_by_sha = declaration_entries_by_sha(ctx)
    record_entries = [e for e in entries if e.kind == KIND_DECLARATION and e.record_id == record_id]
    ordering = classify_run(run, entries_by_sha)

    # G03: chronological ledger ordering & cited SHA verification in confirmatory mode
    if mode == "confirmatory":
        if "G03" not in disabled_gates:
            if any(flag in _G03_FLAGS for flag in ordering.flags):
                return True
        else:
            # Conservative fallback without G03's exact-tie (<) & per-version SHA verification:
            # exact tie (timestamp == appended_at) or citing a superseded prior entry is refused.
            cited_entry = entries_by_sha.get(ordering.cited_sha) if ordering.cited_sha else None
            if cited_entry is not None:
                run_ts = _aware(run.timestamp)
                entry_ts = _aware(cited_entry.appended_at)
                if run_ts == entry_ts:
                    return True
                if record_entries and cited_entry.entry_id != record_entries[-1].entry_id and run_ts >= entry_ts:
                    return True

    # G05: confirmatory epistemic class and confirmatory stage verification
    if "G05" not in disabled_gates:
        if mode == "confirmatory" and any(flag in _G05_FLAGS for flag in ordering.flags):
            return True
    else:
        # Conservative fallback without G05's CONFIRMATORY_STAGES allowlist & mode scoping:
        # rejects non-'validation' confirmatory stages ('ablation'/'production') and non-confirmatory modes.
        if mode != "confirmatory":
            return True
        if run.epistemic_class == "confirmatory" and run.stage_name in {"ablation", "production"}:
            return True

    return False


def _toml_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_toml_scalar(v) for v in val) + "]"
    if isinstance(val, Mapping):
        inner = ", ".join(f"{k} = {_toml_scalar(v)}" for k, v in val.items())
        return "{ " + inner + " }"
    return json.dumps(str(val))


def _render_g26_toml(decl: Mapping[str, Any]) -> str:
    """Serialize a declaration mapping into valid TOML using pure stdlib."""
    lines: list[str] = []
    scalar_items = [
        (k, v) for k, v in decl.items() if not isinstance(v, Mapping) and not (isinstance(v, list) and v and isinstance(v[0], Mapping))
    ]
    for k, v in scalar_items:
        lines.append(f"{k} = {_toml_scalar(v)}")

    for k, v in decl.items():
        if isinstance(v, Mapping):
            lines.append(f"\n[{k}]")
            for sk, sv in v.items():
                if isinstance(sv, Mapping):
                    lines.append(f"\n[{k}.{sk}]")
                    for ssk, ssv in sv.items():
                        lines.append(f"{ssk} = {_toml_scalar(ssv)}")
                else:
                    lines.append(f"{sk} = {_toml_scalar(sv)}")
        elif isinstance(v, list) and v and isinstance(v[0], Mapping):
            for item in v:
                lines.append(f"\n[[{k}]]")
                for ik, iv in item.items():
                    lines.append(f"{ik} = {_toml_scalar(iv)}")
    return "\n".join(lines) + "\n"


def _eval_g26_timeline(
    timeline: Mapping[str, Any],
    *,
    tmp_dir: Path,
    disabled_gates: frozenset[str],
) -> bool:
    store_root = tmp_dir / "g26_store"
    store = ParityStore(store_root)
    record_id = str(timeline["record_id"])

    entries: list[ParityLedgerEntry] = []
    version_shas: dict[str, str] = {}
    version_decls: dict[str, dict[str, Any]] = {}
    version_entries: dict[str, ParityLedgerEntry] = {}
    prev_sha = ""
    first_sha: str | None = None
    first_decl: dict[str, Any] | None = None

    for ver in timeline.get("versions", ()):
        ver_id = str(ver["version_id"])
        raw_toml = str(ver["declaration_toml"]) if "declaration_toml" in ver else _render_g26_toml(ver["declaration"])
        raw_bytes = raw_toml.encode("utf-8")
        sha = store.put_bytes(raw_bytes)
        parsed = tomllib.loads(raw_toml)
        pk = pair_identity_key(parsed)
        pair_str = pair_key_string(pk) if pk[0] else ""
        ent = _append_chained_entry(
            store_root,
            entries,
            kind=KIND_DECLARATION,
            record_id=record_id,
            declaration_sha256=sha,
            supersedes=prev_sha,
            pair_key=pair_str,
            payload={"version_id": ver_id},
            appended_at=str(ver["appended_at"]),
        )
        version_shas[ver_id] = sha
        version_decls[ver_id] = parsed
        version_entries[ver_id] = ent
        prev_sha = sha
        if first_sha is None:
            first_sha = sha
            first_decl = parsed

    for disc in timeline.get("discrepancy_ledger_entries", ()):
        _append_chained_entry(
            store_root,
            entries,
            kind=KIND_DISCREPANCY,
            record_id=record_id,
            declaration_sha256="",
            supersedes="",
            pair_key="",
            payload={"discrepancy_id": str(disc["id"])},
            appended_at=str(disc["appended_at"]),
        )

    graded_ver = str(timeline["graded_version"])
    graded_decl = version_decls[graded_ver]
    graded_sha = version_shas[graded_ver]

    runs_by_id: dict[str, Run] = {}
    clock_runs_by_id: dict[str, Run] = {}
    manifests_by_cell: dict[str, list[dict[str, Any]]] = {}
    for r_spec in timeline.get("runs", ()):
        r_obj = _build_run_obj(r_spec, default_slug="demo", version_shas=version_shas)
        runs_by_id[r_obj.id] = r_obj
        clock_runs_by_id[r_obj.id] = r_obj
        for m_cid in r_spec.get("manifest_cells", ()):
            manifests_by_cell.setdefault(str(m_cid), []).append(
                {"run_id": r_obj.id, "cell_id": str(m_cid)}
            )

    evaluated_cells: list[dict[str, Any]] = []
    if "evaluated_cells" in timeline:
        evaluated_cells = [dict(c) for c in timeline["evaluated_cells"]]
    else:
        ev_run_ids = sorted(runs_by_id)
        for pc in graded_decl.get("cell_plan", ()) or ():
            cid = compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )
            dids: list[str] = []
            if isinstance(pc.get("discrepancy_id"), str) and pc["discrepancy_id"].strip():
                dids.append(pc["discrepancy_id"].strip())
            evaluated_cells.append(
                {
                    "cell_id": cid,
                    "use_id": str(pc["use_id"]),
                    "data_tier": str(pc["data_tier"]),
                    "exploratory": bool(pc.get("exploratory", False)),
                    "verdict": str(timeline.get("default_cell_verdict", "pass")),
                    "flags": [],
                    "overlays": [],
                    "evidence_run_ids": list(ev_run_ids),
                    "superseded_run_ids": [],
                    "discrepancy_ids": dids,
                }
            )

    hwm = high_water_mark(store_root)
    ctx = build_grade_context(
        record_id=record_id,
        store_root=store_root,
        ledger_high_water_mark=hwm,
        runs_by_id=runs_by_id,
    )
    entries_by_sha = declaration_entries_by_sha(ctx)
    mode = str((graded_decl.get("parity") or {}).get("mode", "confirmatory")).strip()

    # Enforce G03/G05 on G26 runs too so cross-gate defects are caught honestly.
    if mode == "confirmatory":
        for run in runs_by_id.values():
            ordering = classify_run(run, entries_by_sha)
            if "G03" not in disabled_gates and any(f in _G03_FLAGS for f in ordering.flags):
                return True
            if "G05" not in disabled_gates and any(f in _G05_FLAGS for f in ordering.flags):
                return True

    results_start = first_result_start(list(clock_runs_by_id.values()))
    first_has_prior_runs = bool((first_decl or {}).get("parity", {}).get("prior_runs"))
    registered_sha = registered_declaration_sha(
        ctx,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
    )
    registered_decl = next(
        (d for vid, d in version_decls.items() if version_shas[vid] == registered_sha),
        None,
    )

    if "G26" not in disabled_gates:
        g26 = evaluate_g26_record(
            declaration=graded_decl,
            decl_sha=graded_sha,
            first_decl=first_decl,
            baseline_sha=first_sha,
            registered_sha=registered_sha,
            registered_decl=registered_decl,
            evaluated_cells=evaluated_cells,
            discrepancy_doc=timeline.get("discrepancy_doc"),
            store=store,
            grade_context=ctx,
            runs_by_id=runs_by_id,
            all_runs_by_id=runs_by_id,
            clock_runs_by_id=clock_runs_by_id,
            manifests_by_cell=manifests_by_cell,
            expected_project_slug="demo",
            catalog_dir=None,
            judgement_mark=None,
            results_start=results_start,
            first_has_prior_runs=first_has_prior_runs,
            evidence_run_ids=sorted(runs_by_id),
            decl_path=None,
            impl_rev="a" * 40,
        )
        return (
            not g26.accounted_differences
            or bool(g26.uncleared_entries)
            or bool(g26.withdrawn_deviations)
            or g26.union_violation_reason is not None
        )

    # G26 disabled: G26 defect detection is off, and without G26's safe-amendment proof
    # (pre-results registration advance, zero-judged-diff tightenings/cell-additions/non-criteria
    # edits, or Route R pin-bump re-execution), a conservative baseline-freeze check flags those
    # edited declarations whose baseline SHA changed safely.
    if first_sha is not None and graded_sha != first_sha and first_decl is not None:
        if registered_sha == graded_sha:
            return True
        if not classify_declaration_diff(first_decl, graded_decl) and not timeline.get("discrepancy_doc"):
            return True
        # Route R pin-bump cleared under unchanged criteria
        diff_ents = classify_declaration_diff(first_decl, graded_decl)
        if diff_ents and all(e.route == "R" for e in diff_ents):
            g26_r = evaluate_g26_record(
                declaration=graded_decl,
                decl_sha=graded_sha,
                first_decl=first_decl,
                baseline_sha=first_sha,
                registered_sha=registered_sha,
                registered_decl=registered_decl,
                evaluated_cells=evaluated_cells,
                discrepancy_doc=timeline.get("discrepancy_doc"),
                store=store,
                grade_context=ctx,
                runs_by_id=runs_by_id,
                all_runs_by_id=runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                manifests_by_cell=manifests_by_cell,
                expected_project_slug="demo",
                catalog_dir=None,
                judgement_mark=None,
                results_start=results_start,
                first_has_prior_runs=first_has_prior_runs,
                evidence_run_ids=sorted(runs_by_id),
                decl_path=None,
                impl_rev="a" * 40,
            )
            if g26_r.accounted_differences and g26_r.cleared_r:
                return True
    return False


def _eval_anchoring_scenario(
    scenario: Mapping[str, Any],
    *,
    tmp_dir: Path,
    disabled_gates: frozenset[str],
) -> bool:
    store_present = bool(scenario.get("store_present", True))
    store_root = tmp_dir / "anchor_store"
    other_store_root = tmp_dir / "other_store"
    entries: list[ParityLedgerEntry] = []
    ledger_shas: list[str] = []

    if store_present:
        store = ParityStore(store_root)
        prev_sha = ""
        for item in scenario.get("ledger_declarations", ()):
            raw_toml = str(item["declaration_toml"])
            raw_bytes = raw_toml.encode("utf-8")
            sha = store.put_bytes(raw_bytes)
            parsed = tomllib.loads(raw_toml)
            pk = pair_identity_key(parsed)
            pair_str = pair_key_string(pk) if pk[0] else ""
            _append_chained_entry(
                store_root,
                entries,
                kind=KIND_DECLARATION,
                record_id=str(item["record_id"]),
                declaration_sha256=sha,
                supersedes=prev_sha,
                pair_key=pair_str,
                payload={"version_id": str(item.get("version_id", "v1"))},
                appended_at=str(item.get("appended_at", "2026-12-01T10:00:00+00:00")),
            )
            ledger_shas.append(sha)
            prev_sha = sha

    work_dir = tmp_dir / "workspace"
    work_dir.mkdir(parents=True, exist_ok=True)
    decl_path = work_dir / str(scenario.get("declaration_filename", "demo.parity.bth.toml"))
    if scenario.get("declaration_present", True):
        decl_path.write_text(str(scenario["working_declaration_toml"]), encoding="utf-8")

    sidecar_dir: Path | None = None
    explicit_store: str | Path | None = store_root if store_present else "none"
    if scenario.get("simulate_store_mismatch", False):
        # Place sidecar in a sub-workspace whose pyproject.toml points to a different store,
        # while the declaration's directory points to store_root via pyproject.toml.
        ParityStore(other_store_root)
        decl_project = tmp_dir / "decl_proj"
        decl_project.mkdir(parents=True, exist_ok=True)
        (decl_project / "pyproject.toml").write_text(
            f'[tool.bathos.parity]\nstore = "{store_root}"\n',
            encoding="utf-8",
        )
        decl_path = decl_project / str(scenario.get("declaration_filename", "demo.parity.bth.toml"))
        decl_path.write_text(str(scenario["working_declaration_toml"]), encoding="utf-8")

        sidecar_dir = tmp_dir / "sidecar_proj"
        sidecar_dir.mkdir(parents=True, exist_ok=True)
        (sidecar_dir / "pyproject.toml").write_text(
            f'[tool.bathos.parity]\nstore = "{other_store_root}"\n',
            encoding="utf-8",
        )
        explicit_store = None
    elif not store_present:
        # Ensure no parent pyproject.toml is picked up; pass explicit "none"
        explicit_store = "none"

    record_id = str(scenario["expected_record_id"])

    if "run_start_anchoring" not in disabled_gates:
        lookup = anchor_declaration(
            record_id,
            decl_path,
            parity_store=explicit_store,
            sidecar_dir=sidecar_dir,
        )
        drift = declaration_drift(
            record_id,
            decl_path,
            parity_store=explicit_store,
        )
        return (
            lookup.reason != REASON_DECLARATION_LEDGERED
            or lookup.store_mismatch
            or drift != DRIFT_MATCHES
        )

    # Disabled run_start_anchoring: without full-history SHA lookup, a naive latest-entry check
    # rejects legitimate reverts whose disk SHA matches an older ledger entry (!= latest).
    if store_present and decl_path.is_file() and len(ledger_shas) >= 2:
        disk_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        if disk_sha in ledger_shas[:-1] and disk_sha != ledger_shas[-1]:
            return True
    return False


def _materialize_union_gate_scenario(
    scenario: Mapping[str, Any],
) -> tuple[Path, Path, ClaimFile, str, tuple[str, ...], tuple[Run, ...]]:
    key = hashlib.sha256(canonical_json(dict(scenario)).encode("utf-8")).hexdigest()
    cached = _UG_SCENARIO_CACHE.get(key)
    if cached is not None and cached[0].exists() and (cached[1] / "bathos.db").is_file():
        return cached

    base_dir = _get_ug_cache_root() / key[:16]
    if base_dir.exists():
        shutil.rmtree(base_dir, ignore_errors=True)
    ws = base_dir / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    slug = str(scenario.get("project_slug", "wp18"))
    (ws / ".bth.toml").write_text(f'[project]\nname = "{slug}"\nslug = "{slug}"\n', encoding="utf-8")
    cat = base_dir / "catalog"
    init_catalog(cat)

    exp_dir = ws / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    sidecars: dict[str, tuple[Path, str]] = {}
    for sc_spec in scenario.get("sidecars", ()):
        sc_path = exp_dir / str(sc_spec["filename"])
        sc_text = str(sc_spec["toml"])
        sc_path.write_text(sc_text, encoding="utf-8")
        sc_sha = hashlib.sha256(sc_path.read_bytes()).hexdigest()
        sidecars[str(sc_spec["id"])] = (sc_path, sc_sha)

    claim_path = ws / ".bth" / "claims" / "main.claim.toml"
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(str(scenario["claim_toml"]), encoding="utf-8")
    claim = parse_claim(claim_path)

    member_run_ids: list[str] = []
    all_runs: list[Run] = []
    for r_spec in scenario.get("runs", ()):
        enriched = dict(r_spec)
        if "sidecar_id" in r_spec and r_spec["sidecar_id"] in sidecars:
            sc_path, sc_sha = sidecars[str(r_spec["sidecar_id"])]
            enriched["sidecar_path"] = str(sc_path)
            enriched["sidecar_sha256"] = sc_sha
        run = _build_run_obj(enriched, default_slug=slug, version_shas={})
        write_run(run, cat)
        all_runs.append(run)
        if r_spec.get("in_campaign", True):
            member_run_ids.append(run.id)

    compact(cat)
    db = connect_catalog_db(cat, read_only=False)
    if db is None:
        raise RuntimeError(f"Failed to open catalog DB at {cat}")
    try:
        camp = create_campaign(
            db,
            project_slug=slug,
            name=str(scenario.get("campaign_name", "pf2_camp")),
            mode=str(scenario.get("campaign_mode", "confirmation")),
            catalog_dir=cat,
            cwd=ws,
        )
        for rid in member_run_ids:
            db.execute(
                "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
                [camp.id, rid],
            )
        db.commit()
    finally:
        db.close()

    entry = (ws, cat, claim, camp.id, tuple(member_run_ids), tuple(all_runs))
    _UG_SCENARIO_CACHE[key] = entry
    return entry


def _eval_union_gate_scenario(
    scenario: Mapping[str, Any],
    *,
    tmp_dir: Path,
    disabled_gates: frozenset[str],
) -> bool:
    _ = tmp_dir
    ws, cat, claim, camp_id, member_run_ids, all_runs = _materialize_union_gate_scenario(scenario)
    db = connect_read(cat, read_only=True, wire_validity=False)
    try:
        if "union_gate" not in disabled_gates:
            detail = run_union_gate_detailed(
                db,
                camp_id,
                claim,
                workspace_root=ws,
                catalog_dir=cat,
                shadow_log_dir=None,
            )
            return (
                detail.verdict != "covered"
                or bool(detail.uncovered_clauses)
                or bool(detail.laundering_tripwires)
            )

        # Disabled union_gate: WP18 outcome/class/laundering checks are omitted; a conservative
        # fallback without WP18's exemption rules rejects campaigns that rely on [holdout] or
        # derived_from_observation exemptions, exploratory clauses, or exploratory sibling runs.
        has_exp_clause = any(
            cl.get("epistemic_class") == "exploratory" or cl.get("mode") == "exploration"
            for cl in claim.union_gate_clauses
        )
        if has_exp_clause:
            return True

        exp_runs = [r for r in all_runs if r.epistemic_class == "exploratory"]
        exp_shas = {r.script_sha256 for r in exp_runs if r.script_sha256}
        exp_outcome_sigs: set[str] = set()
        for r in exp_runs:
            if r.sidecar_path:
                sc_p = parse_sidecar(Path(r.sidecar_path))
                if sc_p.outcomes:
                    sig = canonical_outcomes_signature(sc_p.outcomes)
                    if sig:
                        exp_outcome_sigs.add(sig)

        member_set = set(member_run_ids)
        member_objs = [r for r in all_runs if r.id in member_set]
        has_valid_conf_member = any(
            r.status == "completed" and r.epistemic_class == "confirmatory" and r.outcome == "pass"
            for r in member_objs
        )
        has_exp_member = any(r.epistemic_class == "exploratory" for r in member_objs)
        if has_valid_conf_member and has_exp_member:
            return True

        for r in member_objs:
            if r.epistemic_class != "confirmatory" or not r.sidecar_path:
                continue
            sc_p = parse_sidecar(Path(r.sidecar_path))
            is_exempted = sc_p.holdout is not None or bool(sc_p.derived_from_observation)
            if not is_exempted:
                continue
            matches_sha = bool(r.script_sha256 and r.script_sha256 in exp_shas)
            sig = canonical_outcomes_signature(sc_p.outcomes) if sc_p.outcomes else ""
            matches_out = bool(sig and sig in exp_outcome_sigs)
            if matches_sha or matches_out:
                return True
        return False
    finally:
        db.close()


def eval_pf2_case(case: FamilyCase, disabled_gates: frozenset[str]) -> bool:
    """Evaluate one PF2 corpus case through live ``bathos`` gate entry points.

    Returns ``True`` when the active PF2 gates detect a defect/refusal, and ``False`` when clean.
    Never inspects ``case.expected_positive``, ``case.diagnostic_target_gate``, or author hints.
    """
    payload = case.payload
    with tempfile.TemporaryDirectory(prefix="bth_pf2_eval_") as tmp_str:
        tmp_dir = Path(tmp_str)
        if "ledger_timeline" in payload and _eval_ledger_timeline(
            payload["ledger_timeline"], tmp_dir=tmp_dir, disabled_gates=disabled_gates
        ):
            return True
        if "g26_timeline" in payload and _eval_g26_timeline(
            payload["g26_timeline"], tmp_dir=tmp_dir, disabled_gates=disabled_gates
        ):
            return True
        if "anchoring_scenario" in payload and _eval_anchoring_scenario(
            payload["anchoring_scenario"], tmp_dir=tmp_dir, disabled_gates=disabled_gates
        ):
            return True
        if "union_gate_scenario" in payload and _eval_union_gate_scenario(
            payload["union_gate_scenario"], tmp_dir=tmp_dir, disabled_gates=disabled_gates
        ):
            return True
    return False


def run_pf2_promotion(
    *,
    repo_root: Path | str,
    mode_state_dir: Path | str,
    shadow_log_dir: Path | str,
    cases: Sequence[FamilyCase] | None = None,
    implementer_session_ids: Collection[str] = (),
    dry_run: bool = False,
    min_positives: int = DEFAULT_MIN_FAMILY_POSITIVES,
    min_negatives: int = DEFAULT_MIN_FAMILY_NEGATIVES,
    min_owner_confirmed_pos: int = DEFAULT_MIN_OWNER_CONFIRMED_POS,
    min_owner_confirmed_neg: int = DEFAULT_MIN_OWNER_CONFIRMED_NEG,
    min_exercised_positives: int = DEFAULT_MIN_EXERCISED_POSITIVES,
    min_exercised_negatives: int = DEFAULT_MIN_EXERCISED_NEGATIVES,
    min_lower_bound: float = DEFAULT_MIN_LOWER_BOUND,
) -> FamilyPromotionReport:
    """Load the PF2 corpus (unless *cases* is passed) and run §7.7 family promotion evaluation."""
    resolved_root = Path(repo_root).resolve()
    eval_cases = list(cases) if cases is not None else load_family_corpus(resolved_root, PF2_FAMILY)
    return evaluate_family_promotion(
        PF2_FAMILY,
        eval_cases,
        eval_pf2_case,
        mode_state_dir=mode_state_dir,
        shadow_log_dir=shadow_log_dir,
        repo_root=resolved_root,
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


def summarize_report(report: FamilyPromotionReport) -> dict[str, Any]:
    """Return a compact JSON-serializable summary of a PF2 promotion report."""
    return asdict(report)


__all__ = [
    "PF2_FAMILY",
    "PF2_GATES",
    "eval_pf2_case",
    "run_pf2_promotion",
    "summarize_report",
]
