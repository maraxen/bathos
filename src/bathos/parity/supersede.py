"""Parity run supersession helper (`bth parity supersede`, #4124).

Lists a parity record's evidence runs (declaration SHA, code SHA, status, current pooling),
proposes run->run supersession edges for runs under a superseded declaration or failed gates,
and records edges via ``bathos.supersession.add_supersession_edge`` with a required reason.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.config import default_catalog_dir
from bathos.errors import ParitySupersedeError
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.grader import (
    _evidence_stored_at,
    _is_strictly_later,
    _load_run_supersession_edges,
    _load_runs_by_id,
    _load_standalone_runs,
)
from bathos.parity.ledger import KIND_DECLARATION, read_entries
from bathos.parity.record_config import ResolvedRecordOptions, resolve_record_options
from bathos.parity.run_order import AFTER, started_after_stored
from bathos.parity.schema import evidence_run_counts_as_dirty
from bathos.parity.store import require_parity_store, resolve_start_dir
from bathos.parity.superseded_note import superseded_in_stored_results
from bathos.schema import Run
from bathos.supersession import add_supersession_edge
from bathos.validity import resolve_validity


@dataclass(frozen=True)
class SupersedeReport:
    """Result of inspecting or applying run supersession edges for a parity record."""

    record_id: str
    current_declaration_sha256: str | None
    mode: str
    resolved_options: ResolvedRecordOptions
    evidence_runs: list[dict[str, Any]]
    proposed_edges: list[dict[str, Any]]
    unpaired_candidates: list[dict[str, Any]]
    recorded_edges: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "record_id": self.record_id,
            "current_declaration_sha256": self.current_declaration_sha256,
            "mode": self.mode,
            "resolved": self.resolved_options.to_dict(),
            "evidence_runs": self.evidence_runs,
            "proposed_edges": self.proposed_edges,
            "unpaired_candidates": self.unpaired_candidates,
            "recorded_edges": self.recorded_edges,
            "warnings": self.warnings,
        }


def _resolve_catalog_dir(catalog_dir: str | Path | None) -> Path:
    if catalog_dir is not None and str(catalog_dir).strip():
        return Path(catalog_dir).expanduser().resolve()
    env_cat = os.environ.get("BTH_CATALOG_DIR", "").strip()
    if env_cat:
        return Path(env_cat).expanduser().resolve()
    return default_catalog_dir().resolve()


def _run_failed_gate_reasons(run: Run | None) -> list[str]:
    if run is None:
        return ["missing_catalog_run"]
    reasons: list[str] = []
    if run.status == "failed":
        reasons.append("failed_run_status")
    elif run.status != "completed":
        reasons.append(f"non_terminal_status:{run.status}")
    if run.outcome in ("fail", "invariant_fail", "invalid_measurement"):
        reasons.append(f"outcome:{run.outcome}")
    er_proxy = {
        "run_id": run.id,
        "git_hash": getattr(run, "git_hash", None),
        "git_dirty": bool(getattr(run, "git_dirty", False)),
        "git_provenance_source": getattr(run, "git_provenance_source", "git") or "git",
        "git_group_status": "captured",
        "is_hidden": False,
        "cited_by_counted_cell": True,
    }
    if evidence_run_counts_as_dirty(er_proxy):
        reasons.append("dirty_git_state")
    env_comp = getattr(run, "env_completeness", None)
    if env_comp and env_comp != "complete":
        reasons.append(f"env_completeness:{env_comp}")
    return reasons


def _edge_ignored_because(old_id: str, new_id: str, runs: Mapping[str, Run]) -> str:
    """Why grade does not apply the edge ``old -> new``, or "" when nothing here says so.

    A replaced run that nobody holds is judged by when its evidence was stored, which the edge
    is checked against when it is recorded.
    """
    new, old = runs.get(new_id), runs.get(old_id)
    if new is None:
        return f"the replacement {new_id} cannot be found"
    if old is not None and not _is_strictly_later(new, old):
        return (
            f"{new_id} did not start after {old_id}, and only a later run replaces one; run the "
            "cell again, supersede with the new run, then regrade and register"
        )
    return ""


def uncounted_supersessions(
    result: Mapping[str, Any],
    catalog_dir: str | Path | None,
    parity_store: str | Path | None = None,
) -> list[str]:
    """One line for each supersession edge on a counted run that the grade did not apply."""
    cells = [c for c in result.get("cells") or () if isinstance(c, Mapping)]
    cat_dir = _resolve_catalog_dir(catalog_dir)
    edges = [e for e in _load_run_supersession_edges(cat_dir) if e[2].strip() and e[0] != e[1]]
    ids = {rid for old, new, _ in edges for rid in (old, new)}
    if not cells or not ids:
        return []
    runs = _load_runs_by_id(cat_dir, sorted(ids))
    if parity_store is not None and str(parity_store).strip():
        store, _ = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(None))
        standalone, _receipts = _load_standalone_runs(store, str(result.get("record_id") or ""))
        runs = {**standalone, **runs}
    lines: list[str] = []
    for cell in cells:
        counted = set(cell.get("evidence_run_ids") or ())
        applied = set(cell.get("superseded_run_ids") or ())
        for old, new, _reason in edges:
            if old not in counted or old in applied:
                continue
            why = _edge_ignored_because(old, new, runs)
            if not why and new not in counted:
                why = f"{new} has no evidence for this cell"
            lines.append(
                f"SUPERSESSION DOES NOT COUNT [{str(cell.get('cell_id'))[:12]}]: {old} -> {new}: "
                f"{why or 'the replacement is not a usable run of this project'}. "
                f"Run {old} is still counted."
            )
    return lines


def supersede_parity_runs(
    record: str = "",
    *,
    decl_path: str | Path | None = None,
    parity_store: str | Path | None = None,
    catalog_dir: str | Path | None = None,
    project_root: str | Path | None = None,
    apply: bool = False,
    from_runs: Sequence[str] = (),
    to_run: str = "",
    reason: str = "",
) -> SupersedeReport:
    """List evidence runs, propose run->run supersession edges, and optionally record them."""
    rec_arg = record.strip() or None
    if rec_arg is None and not (decl_path and str(decl_path).strip()):
        raise ParitySupersedeError(
            "supersede requires --record <id> (or positional <record>) or --decl-path"
        )

    resolved = resolve_record_options(
        rec_arg,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        decl_path=decl_path,
        project_root=project_root,
    )

    dpath: Path | None = (
        Path(resolved.declaration).expanduser().resolve() if resolved.declaration else None
    )
    decl_data: Mapping[str, Any] = {}
    current_decl_sha: str | None = None
    if dpath is not None:
        if not dpath.is_file():
            raise ParitySupersedeError(f"Declaration file not found: {dpath}")
        raw_decl, decl_data = load_parsed_declaration(dpath)
        import hashlib

        current_decl_sha = hashlib.sha256(raw_decl).hexdigest()
        decl_rid = str(decl_data.get("parity", {}).get("record_id") or "").strip()
        if rec_arg is not None and decl_rid and rec_arg != decl_rid:
            raise ParitySupersedeError(
                f"Record id {rec_arg!r} does not match declaration record_id {decl_rid!r} in {dpath}"
            )
        eff_record_id = decl_rid or (rec_arg or "")
    else:
        eff_record_id = rec_arg or ""

    if not eff_record_id:
        raise ParitySupersedeError("Unable to determine parity record_id")

    anchor_dir = resolve_start_dir(
        dpath or (Path(resolved.project_root).resolve() if resolved.project_root else None)
    )
    store, _store_res = require_parity_store(explicit=resolved.store, start_dir=anchor_dir)
    cat_dir = _resolve_catalog_dir(resolved.catalog)

    if current_decl_sha is None:
        decl_entries = [
            e
            for e in read_entries(store.root)
            if e.kind == KIND_DECLARATION and e.record_id == eff_record_id
        ]
        if decl_entries:
            current_decl_sha = decl_entries[-1].declaration_sha256
            if store.has(current_decl_sha):
                import tomllib

                try:
                    decl_data = tomllib.loads(store.get_bytes(current_decl_sha).decode("utf-8"))
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                    decl_data = {}

    mode = str((decl_data.get("parity") or {}).get("mode") or "confirmatory").strip()

    manifests = load_cell_evidence_for_record(store, eff_record_id)
    cells_by_run: dict[str, set[str]] = {}
    manifest_decl_sha_by_run: dict[str, str] = {}
    for m in manifests:
        rid = str(m.get("run_id") or "").strip()
        if not rid:
            continue
        cid = str(m.get("cell_id") or "").strip()
        if cid:
            cells_by_run.setdefault(rid, set()).add(cid)
        m_dsha = str(m.get("declaration_sha256") or "").strip().lower()
        if m_dsha and rid not in manifest_decl_sha_by_run:
            manifest_decl_sha_by_run[rid] = m_dsha

    all_rids = sorted(cells_by_run)
    # A run made by parity-run is in no catalog: its receipt in the store is its record.
    standalone, _receipts = _load_standalone_runs(store, eff_record_id)
    runs_by_id = {**standalone, **(_load_runs_by_id(cat_dir, all_rids) if all_rids else {})}
    validity_by_id = resolve_validity(all_rids, cat_dir) if all_rids else {}
    existing_edges = _load_run_supersession_edges(cat_dir)
    successors = sorted({sid for eid, sid, _ in existing_edges if eid in cells_by_run})
    edge_runs = {
        **standalone,
        **runs_by_id,
        **(_load_runs_by_id(cat_dir, successors) if successors else {}),
    }
    superseded_by_map: dict[str, list[str]] = {}
    ignored_edges: set[str] = set()
    for eid, sid, rsn in existing_edges:
        if rsn.strip() and eid in cells_by_run:
            if _edge_ignored_because(eid, sid, edge_runs):
                ignored_edges.add(eid)
            else:
                superseded_by_map.setdefault(eid, []).append(sid)

    run_rows: list[dict[str, Any]] = []
    run_meta_by_id: dict[str, dict[str, Any]] = {}
    for rid in all_rids:
        run = runs_by_id.get(rid)
        val = validity_by_id.get(rid)
        run_decl_sha = (
            str(getattr(run, "declaration_blob_sha256", None) or "").strip().lower()
            if run is not None
            else ""
        ) or manifest_decl_sha_by_run.get(rid, "")
        code_sha = (
            str(getattr(run, "git_hash", None) or "unknown") if run is not None else "unknown"
        )
        status = str(getattr(run, "status", None) or "unknown") if run is not None else "unknown"
        outcome = str(getattr(run, "outcome", None) or "") if run is not None else ""
        ts = str(getattr(run, "timestamp", None) or "") if run is not None else ""

        # The catalog calls any run with an edge superseded; grade ignores some of those edges.
        only_ignored = rid in ignored_edges and not superseded_by_map.get(rid)
        if only_ignored and val is not None and val.state == "superseded":
            val = None
        already_superseded = bool(superseded_by_map.get(rid)) or (
            val is not None and val.state == "superseded"
        )
        stale_decl = bool(
            current_decl_sha and run_decl_sha and run_decl_sha != current_decl_sha.lower()
        )
        gate_reasons = _run_failed_gate_reasons(run)
        triggers: list[str] = []
        if stale_decl:
            triggers.append("superseded_declaration")
        triggers.extend(gate_reasons)

        if already_superseded:
            pooling = "superseded"
        elif val is not None and val.is_hidden:
            pooling = f"hidden:{val.state}"
        elif run is None:
            pooling = "excluded:missing_run"
        elif run.status == "failed" or run.outcome == "invariant_fail" or run.status != "completed":
            pooling = "excluded:failed"
        elif mode == "confirmatory" and stale_decl:
            pooling = "excluded:stale_declaration"
        elif stale_decl:
            pooling = "pooled:stale_declaration"
        else:
            pooling = "pooled"

        row = {
            "run_id": rid,
            "declaration_sha256": run_decl_sha or None,
            "code_sha": code_sha,
            "status": status,
            "outcome": outcome or None,
            "timestamp": ts or None,
            "cell_ids": sorted(cells_by_run.get(rid, set())),
            "current_pooling": pooling,
            "stale_declaration": stale_decl,
            "already_superseded": already_superseded,
            "superseded_by": sorted(set(superseded_by_map.get(rid, []))),
            "triggers": triggers,
        }
        run_rows.append(row)
        run_meta_by_id[rid] = row

    run_rows.sort(key=lambda r: (str(r.get("timestamp") or ""), str(r["run_id"])))

    # Healthy candidate successors: pooled, non-superseded, current declaration, no failed gates, non-hidden
    healthy_runs = [
        r
        for r in run_rows
        if not r["already_superseded"]
        and not r["stale_declaration"]
        and not r["triggers"]
        and r["current_pooling"] == "pooled"
        and r["status"] == "completed"
        and r["outcome"] not in ("fail", "invariant_fail", "invalid_measurement")
        and r["run_id"] in runs_by_id
        and not (
            (val_entry := validity_by_id.get(str(r["run_id"]))) is not None
            and val_entry.is_hidden
            and not (val_entry.state == "superseded" and str(r["run_id"]) in ignored_edges)
        )
    ]

    # A result can list a run as superseded while this catalog holds no such supersession (an
    # imported record, or another catalog). A new grade here then counts the run: say both.
    elsewhere: list[str] = []
    replaced_here = {eid for eid, _sid, rsn in existing_edges if rsn.strip()}
    listed = superseded_in_stored_results(eff_record_id, store.root, dpath)
    for row in run_rows:
        rid = str(row["run_id"])
        if rid in listed and rid not in replaced_here and not row["already_superseded"]:
            row["current_pooling"] += ", superseded in a stored result"
            elsewhere.append(rid)

    proposed_edges: list[dict[str, Any]] = []
    unpaired_candidates: list[dict[str, Any]] = []
    for row in run_rows:
        rid = str(row["run_id"])
        if row["already_superseded"] or not row["triggers"]:
            continue
        old_run = runs_by_id.get(rid)
        old_cells = set(row["cell_ids"])
        # Find strictly later healthy replacement run sharing at least one cell
        candidates = [
            cand
            for cand in healthy_runs
            if cand["run_id"] != rid
            and old_run is not None
            and _is_strictly_later(runs_by_id[cand["run_id"]], old_run)
            and (old_cells & set(cand["cell_ids"]))
        ]
        if candidates:
            target = candidates[-1]  # latest healthy replacement
            shared = sorted(old_cells & set(target["cell_ids"]))
            proposed_edges.append(
                {
                    "entity_id": rid,
                    "superseded_by_id": target["run_id"],
                    "cell_ids": shared,
                    "triggers": list(row["triggers"]),
                    "suggested_reason": (
                        f"superseded by {target['run_id']} ({', '.join(row['triggers'])})"
                    ),
                }
            )
        else:
            unpaired_candidates.append(
                {
                    "run_id": rid,
                    "triggers": list(row["triggers"]),
                    "cell_ids": list(row["cell_ids"]),
                }
            )

    clean_from = [str(x).strip() for x in from_runs if str(x).strip()]
    clean_to = to_run.strip()
    wants_record = bool(apply or clean_from or clean_to)
    clean_reason = reason.strip()

    recorded_edges: list[dict[str, Any]] = []
    warnings: list[str] = []
    if not wants_record:
        warnings += [
            f"a stored result of this record lists run {rid} as superseded, but the catalog used "
            f"here ({cat_dir}) holds no such supersession, so a new grade here counts it. Use the "
            "catalog that holds it (--catalog-dir), or record it here: `bth parity supersede "
            f"--record {eff_record_id} --from-run {rid} --to-run <the run that replaced it> "
            "--reason <why>`, with the same --decl-path and store options."
            for rid in elsewhere
        ]
    if wants_record:
        if not clean_reason:
            raise ParitySupersedeError(
                "--reason is required (non-empty) when recording supersession edges"
            )
        ws_root = (
            Path(resolved.project_root).resolve()
            if resolved.project_root
            else (dpath.parent if dpath is not None else anchor_dir)
        )
        pairs_to_write: list[tuple[str, str]] = []
        if clean_from:
            if clean_to:
                pairs_to_write = [(fid, clean_to) for fid in clean_from]
            else:
                prop_by_from = {e["entity_id"]: e["superseded_by_id"] for e in proposed_edges}
                for fid in clean_from:
                    if fid not in prop_by_from:
                        raise ParitySupersedeError(
                            f"No proposed replacement run found for {fid!r}; pass --to-run explicitly"
                        )
                    pairs_to_write.append((fid, prop_by_from[fid]))
        elif clean_to:
            for row in run_rows:
                rid = str(row["run_id"])
                if (
                    rid != clean_to
                    and not row["already_superseded"]
                    and row["triggers"]
                    and (set(row["cell_ids"]) & cells_by_run.get(clean_to, set()))
                ):
                    pairs_to_write.append((rid, clean_to))
            if not pairs_to_write:
                raise ParitySupersedeError(
                    f"No eligible run found to supersede into {clean_to!r}; pass --from-run explicitly"
                )
        else:
            pairs_to_write = [
                (str(e["entity_id"]), str(e["superseded_by_id"])) for e in proposed_edges
            ]

        # A run that the record's evidence cites but that nothing holds any more may be superseded
        # when both ends are named, and the replacement is a run that can be read.
        for old_rid, new_rid in pairs_to_write:
            # A receipt in the store is what shows that a standalone run exists.
            known: set[str] = {old_rid, new_rid} & set(standalone)
            if (
                clean_from
                and clean_to
                and old_rid in cells_by_run
                and old_rid not in runs_by_id
            ):
                new_known = new_rid in runs_by_id or new_rid in standalone
                if not new_known or not cells_by_run[old_rid] & cells_by_run.get(new_rid, set()):
                    raise ParitySupersedeError(
                        f"Run {old_rid!r} cannot be found: superseding it needs --to-run to name a "
                        "run that can be found and has evidence for the same cell"
                    )
                stored = _evidence_stored_at(manifests).get(old_rid, "")
                replacement = runs_by_id.get(new_rid) or standalone[new_rid]
                if started_after_stored(replacement, stored) != AFTER:
                    raise ParitySupersedeError(
                        f"Run {new_rid!r} cannot replace {old_rid!r}, which cannot be found: it "
                        "did not start after the evidence of that run was stored (or the order "
                        "cannot be known); run the cell again, supersede with the new run, then "
                        "regrade and register."
                    )
                known = {old_rid, new_rid}
            edge = add_supersession_edge(
                entity_type="run",
                entity_id=old_rid,
                superseded_by_type="run",
                superseded_by_id=new_rid,
                reason=clean_reason,
                catalog_dir=cat_dir,
                workspace_root=ws_root,
                known_ids=known,
            )
            recorded_edges.append(edge.to_dict())
            why = _edge_ignored_because(
                old_rid,
                new_rid,
                {**standalone, **_load_runs_by_id(cat_dir, [old_rid, new_rid])},
            )
            if why:
                warnings.append(
                    f"supersession {old_rid} -> {new_rid} is recorded but does not count in a "
                    f"grade: {why}. Run {old_rid} is still counted."
                )

    return SupersedeReport(
        record_id=eff_record_id,
        current_declaration_sha256=current_decl_sha,
        mode=mode,
        resolved_options=resolved,
        evidence_runs=run_rows,
        proposed_edges=proposed_edges,
        unpaired_candidates=unpaired_candidates,
        recorded_edges=recorded_edges,
        warnings=warnings,
    )
