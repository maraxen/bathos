"""Hash-chained metric-choice ledger, precedent queries, verify, G18 lookup, and OD16 report (WP15).

Implements Spec 261123 §3.12 and §12.2 WP15:
- Hash-chained append-only ledger under ``<store>/metric_ledger`` built on
  :mod:`bathos.parity.ledger`.
- Metric-choice entries are derived automatically on :func:`bathos.parity.register.register_parity_record`
  (one entry per ``[[use]]``). Direct manual creation without a backing registered record is refused.
- Outcome entries (``discriminated``, ``amended``, ``judged_wrong``) are appended and folded onto
  each metric choice.
- Four queries over CLI (``bth parity metrics ...``) & MCP: ``list``, ``by-output``, ``by-tool``,
  and ``precedents`` (with ``--same-purpose``, ``--overturned``, ``--by-kind``).
- ``verify_metric_ledger`` verifies the hash chain and detects orphan entries without a backing
  registered record.
- ``lookup_g18_precedent_data`` provides precedent-citation resolution for G18 (WP05b).
- ``build_od16_graduation_report`` proposes OD16 graduations only and NEVER writes corpus cards.
- Two immutable seed precedents (Bland & Altman 1986; Lin 1989) leave closed statistic sets and
  kind rules unchanged.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.judgement import load_judgement
from bathos.parity.ledger import (
    KIND_REGISTRATION,
    ParityLedgerEntry,
    ParityLedgerError,
    append_entry,
    read_entries,
    verify_chain,
)
from bathos.parity.schema import canonical_json, is_sha256_hex, parse_use_metric_spec
from bathos.parity.store import ParityStore, require_parity_store

logger = logging.getLogger(__name__)

METRIC_LEDGER_DIRNAME = "metric_ledger"
KIND_METRIC_CHOICE = "metric_choice"
KIND_METRIC_OUTCOME = "metric_outcome"

SEED_PRECEDENTS: tuple[dict[str, Any], ...] = (
    {
        "precedent_id": "seed_bland_altman_1986",
        "entry_id": "seed_bland_altman_1986",
        "is_seed": True,
        "plugin_statistic": True,
        "metric_id": "bland_altman_loa",
        "title": "Bland-Altman limits of agreement",
        "citation": "Bland & Altman 1986",
        "reference": "Bland & Altman (1986), The Lancet, doi:10.1016/S0140-6736(86)90837-8",
        "parity_kind": "distributional",
        "output_type": "scores",
        "purpose": "method_comparison_agreement",
        "tool": "seed",
        "component": "seed",
        "layer": "statistical",
        "record_id": "seed:bland_altman_1986",
        "judged_wrong": False,
        "amended": False,
        "discriminated": True,
        "notes": (
            "Limits of agreement (mean bias +/- 1.96*SD of paired differences) for continuous "
            "method-comparison agreement; registered as a plugin statistic without altering closed "
            "statistic sets or kind rules."
        ),
    },
    {
        "precedent_id": "seed_lin_ccc_1989",
        "entry_id": "seed_lin_ccc_1989",
        "is_seed": True,
        "plugin_statistic": True,
        "metric_id": "lin_ccc",
        "title": "Lin's concordance correlation coefficient",
        "citation": "Lin 1989",
        "reference": "Lin (1989), Biometrics 45(1):255-268",
        "parity_kind": "association",
        "output_type": "scores",
        "purpose": "method_comparison_agreement",
        "tool": "seed",
        "component": "seed",
        "layer": "statistical",
        "record_id": "seed:lin_ccc_1989",
        "judged_wrong": False,
        "amended": False,
        "discriminated": True,
        "notes": (
            "Concordance correlation coefficient combining precision and accuracy along the "
            "identity line (y = x) for continuous method comparison; registered as a plugin "
            "statistic without altering closed statistic sets or kind rules."
        ),
    },
)


class MetricLedgerError(RuntimeError):
    """Base error for parity metric-choice ledger operations."""


class MetricLedgerUnregisteredError(MetricLedgerError):
    """Raised when attempting to record metric-choice or outcome entries for an unregistered record."""


def metric_ledger_root(store_root: Path | str) -> Path:
    """Return the root directory hosting the hash-chained metric-choice ledger."""
    return Path(store_root) / METRIC_LEDGER_DIRNAME


def _resolve_store(parity_store: Path | str | ParityStore | None, *, start_dir: Path | None = None) -> ParityStore:
    if isinstance(parity_store, ParityStore):
        return parity_store
    store, _ = require_parity_store(explicit=parity_store, start_dir=start_dir)
    return store


def _registered_records_map(store: ParityStore) -> dict[tuple[str, str], ParityLedgerEntry]:
    """Return ``{(record_id, declaration_sha256): registration_entry}`` from the main parity ledger."""
    out: dict[tuple[str, str], ParityLedgerEntry] = {}
    for entry in read_entries(store.root):
        if entry.kind == KIND_REGISTRATION:
            out[(entry.record_id, entry.declaration_sha256)] = entry
    return out


def _require_registered_record(
    store: ParityStore,
    record_id: str,
    declaration_sha256: str | None = None,
) -> ParityLedgerEntry:
    regs = _registered_records_map(store)
    if declaration_sha256 is not None:
        hit = regs.get((record_id, declaration_sha256))
        if hit is not None:
            return hit
        raise MetricLedgerUnregisteredError(
            f"Record {record_id!r} with declaration sha256 {declaration_sha256!r} is not registered in {store.root}; "
            "metric-choice entries are derived only via `bth parity register`"
        )
    matches = [entry for (rid, _sha), entry in regs.items() if rid == record_id]
    if not matches:
        raise MetricLedgerUnregisteredError(
            f"Record {record_id!r} is not registered in {store.root}; "
            "metric-choice entries are derived only via `bth parity register`"
        )
    return matches[-1]


def _parse_payload(entry: ParityLedgerEntry) -> dict[str, Any]:
    try:
        parsed = json.loads(entry.payload)
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    except (ValueError, TypeError):
        return {}


def _sha256_impl_if_path(
    impl: str,
    *,
    decl_path: Path | None,
    store: ParityStore | None = None,
) -> str:
    cand = impl.strip()
    if not cand:
        return ""
    if cand.startswith("file:"):
        rest = cand[len("file:") :]
        rel_path, sep, attr_pin = rest.partition(":")
        _attr, has_at, sha_raw = attr_pin.partition("@")
        sha_norm = sha_raw.strip().lower()
        if has_at and is_sha256_hex(sha_norm):
            if decl_path is not None:
                p = (decl_path.parent / rel_path).resolve()
                if p.is_file():
                    return hashlib.sha256(p.read_bytes()).hexdigest()
            if store is not None and store.has(sha_norm):
                return sha_norm
            return sha_norm
        if sep and decl_path is not None:
            p = (decl_path.parent / rel_path).resolve()
            if p.is_file():
                return hashlib.sha256(p.read_bytes()).hexdigest()
    if ":" in cand:
        if cand.startswith("bathos.parity.metrics:"):
            return hashlib.sha256(cand.encode("utf-8")).hexdigest()
        raw_impl, has_at, sha_raw = cand.partition("@")
        if has_at and is_sha256_hex(sha_raw.strip().lower()):
            return sha_raw.strip().lower()
        mod_name = raw_impl.split(":", 1)[0].strip()
        if mod_name:
            try:
                import importlib.util

                spec = importlib.util.find_spec(mod_name)
                if spec is not None and spec.origin is not None:
                    orig = Path(spec.origin)
                    if orig.is_file():
                        return hashlib.sha256(orig.read_bytes()).hexdigest()
            except Exception as exc:
                logger.debug("Could not inspect origin for %s: %s", mod_name, exc)
        return hashlib.sha256(cand.encode("utf-8")).hexdigest()
    p = Path(cand)
    if not p.is_absolute() and decl_path is not None:
        p = (decl_path.parent / p).resolve()
    if p.is_file():
        return hashlib.sha256(p.read_bytes()).hexdigest()
    return hashlib.sha256(cand.encode("utf-8")).hexdigest()


def _extract_use_threshold(use: Mapping[str, Any], declaration: Mapping[str, Any]) -> tuple[str, str]:
    use_id = str(use.get("id", ""))
    raw_metric = use.get("metric")
    metric_tbl: Mapping[str, Any] = raw_metric if isinstance(raw_metric, Mapping) else {}
    tol_ids: list[str] = []
    for cell in declaration.get("cell_plan", ()) or ():
        if isinstance(cell, Mapping) and str(cell.get("use_id", "")) == use_id:
            tid = cell.get("tolerance_id")
            if isinstance(tid, str) and tid.strip() and tid not in tol_ids:
                tol_ids.append(tid.strip())
    tolerances = {
        str(t.get("id")): t
        for t in (declaration.get("tolerance", ()) or ())
        if isinstance(t, Mapping) and t.get("id")
    }
    matched_tol: Mapping[str, Any] | None = None
    if tol_ids and tol_ids[0] in tolerances:
        matched_tol = tolerances[tol_ids[0]]
    else:
        for t in tolerances.values():
            if str(t.get("use_id", "")) == use_id:
                matched_tol = t
                break
    if matched_tol is not None:
        if "atol" in matched_tol or "rtol" in matched_tol:
            thr = f"atol={matched_tol.get('atol')}, rtol={matched_tol.get('rtol')}"
        elif "value" in matched_tol:
            thr = str(matched_tol.get("value"))
        else:
            thr = str(matched_tol.get("id"))
        basis = str(matched_tol.get("basis") or metric_tbl.get("basis") or use.get("basis") or "")
        return thr, basis
    if "threshold" in use or "threshold" in metric_tbl:
        thr_val = use["threshold"] if "threshold" in use else metric_tbl["threshold"]
        basis = str(metric_tbl.get("basis") or use.get("basis") or use.get("parity_kind", ""))
        return str(thr_val), basis
    if "quality_budget" in use:
        basis = str(metric_tbl.get("basis") or use.get("basis") or use.get("quality_metric", ""))
        return str(use.get("quality_budget")), basis
    return "", str(metric_tbl.get("basis") or use.get("basis") or use.get("parity_kind", ""))


def _extract_use_precedent(store: ParityStore, use: Mapping[str, Any]) -> dict[str, Any]:
    jid = str(use.get("judgement_id", "")).strip()
    if jid:
        try:
            rec = load_judgement(store.root, jid)
            if isinstance(rec.precedent, Mapping):
                return {
                    "followed": list(rec.precedent.get("followed", [])),
                    "departure_reason": str(rec.precedent.get("departure_reason", "")),
                }
        except Exception as exc:
            logger.debug("Could not load judgement %s for precedent extraction: %s", jid, exc)
    raw_prec = use.get("precedent")
    if isinstance(raw_prec, Mapping):
        return {
            "followed": [str(x) for x in raw_prec.get("followed", []) if str(x).strip()],
            "departure_reason": str(raw_prec.get("departure_reason", "")),
        }
    return {"followed": [], "departure_reason": ""}


def _extract_session_for_use(
    store: ParityStore,
    use: Mapping[str, Any],
    *,
    registration_entry_id: str | None,
    explicit_session_id: str | None,
) -> str:
    if explicit_session_id and explicit_session_id.strip():
        return explicit_session_id.strip()
    jid = str(use.get("judgement_id", "")).strip()
    if jid:
        try:
            rec = load_judgement(store.root, jid)
            if rec.actor.session_id.strip():
                return rec.actor.session_id.strip()
            if rec.actor.dispatch_id.strip():
                return rec.actor.dispatch_id.strip()
        except Exception as exc:
            logger.debug("Could not load judgement %s for actor session extraction: %s", jid, exc)
    return registration_entry_id or ""


def append_metric_choice_entry(
    parity_store: Path | str | ParityStore,
    *,
    record_id: str,
    declaration_sha256: str,
    use_id: str,
    tool: str,
    component: str,
    purpose: str,
    output_type: str,
    layer: str,
    parity_kind: str,
    metric_id: str,
    metric_impl: str,
    threshold: str,
    threshold_basis: str,
    judgement_id: str,
    evidence_run_ids: Sequence[str],
    precedent: Mapping[str, Any],
    metric_impl_sha256: str = "",
    registration_entry_id: str = "",
    dataset_ids: Sequence[str] = (),
    session_id: str = "",
    discriminated: bool | None = None,
    outcome: str = "unknown",
    source_kind: str = "",
    package: str = "",
    version: str = "",
    kwargs_sha256: str = "",
) -> ParityLedgerEntry:
    """Append a metric-choice entry ONLY when backed by a registered parity record."""
    store = _resolve_store(parity_store)
    reg_entry = _require_registered_record(store, record_id, declaration_sha256)
    m_root = metric_ledger_root(store.root)
    payload = {
        "entry_type": KIND_METRIC_CHOICE,
        "precedent_id": f"{record_id}:{use_id}@{declaration_sha256[:12]}",
        "record_id": record_id,
        "declaration_sha256": declaration_sha256,
        "registration_entry_id": registration_entry_id or reg_entry.entry_id,
        "use_id": use_id,
        "tool": tool,
        "component": component,
        "purpose": purpose,
        "output_type": output_type,
        "layer": layer,
        "parity_kind": parity_kind,
        "metric_id": metric_id,
        "metric_impl": metric_impl,
        "metric_impl_sha256": metric_impl_sha256,
        "source_kind": source_kind,
        "package": package,
        "version": version,
        "kwargs_sha256": kwargs_sha256,
        "threshold": threshold,
        "threshold_basis": threshold_basis,
        "judgement_id": judgement_id,
        "evidence_run_ids": list(evidence_run_ids),
        "precedent": {
            "followed": [str(x) for x in precedent.get("followed", ())],
            "departure_reason": str(precedent.get("departure_reason", "")),
        },
        "dataset_ids": sorted({str(d) for d in dataset_ids if str(d).strip()}),
        "session_id": session_id,
        "discriminated": discriminated,
        "amended": False,
        "amendment_reason": "",
        "judged_wrong": False,
        "overturned_judgement_id": "",
        "outcome": outcome,
        "is_seed": False,
    }
    return append_entry(
        m_root,
        kind=KIND_METRIC_CHOICE,
        record_id=record_id,
        declaration_sha256=declaration_sha256,
        pair_key=reg_entry.pair_key,
        payload=payload,
        store=store,
    )


def derive_metric_entries_on_register(
    parity_store: Path | str | ParityStore,
    *,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
    record_id: str,
    declaration_sha256: str,
    registration_entry_id: str | None = None,
    decl_path: Path | None = None,
    dataset_id: str | None = None,
    session_id: str | None = None,
) -> list[ParityLedgerEntry]:
    """Derive one metric-choice ledger entry per ``[[use]]`` on ``register_parity_record``."""
    store = _resolve_store(parity_store)
    _require_registered_record(store, record_id, declaration_sha256)
    m_root = metric_ledger_root(store.root)

    existing_keys: set[tuple[str, str, str]] = set()
    for e in read_entries(m_root):
        if e.kind == KIND_METRIC_CHOICE:
            pl = _parse_payload(e)
            existing_keys.add((e.record_id, e.declaration_sha256, str(pl.get("use_id", ""))))

    impl_sec = declaration.get("implementation", {})
    parity_sec = declaration.get("parity", {})
    tool = str(impl_sec.get("name") or impl_sec.get("repo") or "").strip()
    layer = str(
        parity_sec.get("layer_under_test")
        or impl_sec.get("layer")
        or parity_sec.get("layer")
        or ""
    ).strip()

    cells = [c for c in (result.get("cells") or ()) if isinstance(c, Mapping)]
    created_entries: list[ParityLedgerEntry] = []

    for use in declaration.get("use", ()) or ():
        if not isinstance(use, Mapping):
            continue
        use_id = str(use.get("id", "")).strip()
        if not use_id or (record_id, declaration_sha256, use_id) in existing_keys:
            continue

        use_cells = [c for c in cells if str(c.get("use_id", "")) == use_id]
        components = sorted({str(c.get("component_id", "")) for c in use_cells if c.get("component_id")})
        if not components:
            components = sorted(
                {
                    str(pc.get("component_id", ""))
                    for pc in (declaration.get("cell_plan") or ())
                    if isinstance(pc, Mapping) and str(pc.get("use_id", "")) == use_id and pc.get("component_id")
                }
            )
        component = ",".join(components)

        ev_run_ids = sorted(
            {
                str(rid)
                for c in use_cells
                for rid in (c.get("evidence_run_ids") or ())
                if str(rid).strip()
            }
        )
        ds_ids: set[str] = set()
        if dataset_id and dataset_id.strip():
            ds_ids.add(dataset_id.strip())
        for c in use_cells:
            inp = c.get("input_sha256")
            if isinstance(inp, Mapping):
                for side in ("ours", "reference"):
                    for sha in inp.get(side, ()) or ():
                        if str(sha).strip():
                            ds_ids.add(str(sha).strip())

        verdicts = [str(c.get("verdict", "")) for c in use_cells if c.get("verdict")]
        if not verdicts:
            outcome = "not_run"
        elif "fail" in verdicts:
            outcome = "fail"
        elif "inconclusive" in verdicts or "contested" in verdicts:
            outcome = "inconclusive"
        elif all(v in ("pass", "waived", "not_covered", "declared_deviation") for v in verdicts):
            outcome = "pass"
        else:
            outcome = verdicts[0]

        flags = {str(fl) for c in use_cells for fl in (c.get("flags") or ())}
        g23_passed = any(
            g.get("code") == "G23" and g.get("stage") in ("shadow", "advisory", "enforce")
            for g in (result.get("gates") or ())
            if isinstance(g, Mapping)
        )
        discriminated: bool | None
        if "use_not_discriminated" in flags:
            discriminated = False
        elif use_cells and g23_passed:
            discriminated = True
        else:
            discriminated = None

        metric_tbl = use.get("metric", {}) if isinstance(use.get("metric"), Mapping) else {}
        metric_id = str(metric_tbl.get("id", "")).strip()
        metric_impl = str(metric_tbl.get("impl", "")).strip()
        metric_impl_sha = _sha256_impl_if_path(metric_impl, decl_path=decl_path, store=store)
        parsed_m = parse_use_metric_spec(metric_tbl) if metric_tbl else {}
        kwargs_sha = str(parsed_m.get("kwargs_sha256") or hashlib.sha256(canonical_json({}).encode("utf-8")).hexdigest())
        source_kind = str(parsed_m.get("source") or "")
        pkg_name = str(parsed_m.get("package") or "")
        pkg_ver = str(parsed_m.get("version") or "")
        threshold, basis = _extract_use_threshold(use, declaration)
        precedent = _extract_use_precedent(store, use)
        sess = _extract_session_for_use(
            store,
            use,
            registration_entry_id=registration_entry_id,
            explicit_session_id=session_id,
        )

        entry = append_metric_choice_entry(
            store,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            use_id=use_id,
            tool=tool,
            component=component,
            purpose=str(use.get("purpose", "")),
            output_type=str(use.get("output_type", "")),
            layer=layer,
            parity_kind=str(use.get("parity_kind", "")),
            metric_id=metric_id,
            metric_impl=metric_impl,
            metric_impl_sha256=metric_impl_sha,
            threshold=threshold,
            threshold_basis=basis,
            judgement_id=str(use.get("judgement_id", "")),
            evidence_run_ids=ev_run_ids,
            precedent=precedent,
            registration_entry_id=registration_entry_id or "",
            dataset_ids=sorted(ds_ids),
            session_id=sess,
            discriminated=discriminated,
            outcome=outcome,
            source_kind=source_kind,
            package=pkg_name,
            version=pkg_ver,
            kwargs_sha256=kwargs_sha,
        )
        created_entries.append(entry)
    return created_entries


def record_metric_outcome(
    parity_store: Path | str | ParityStore,
    *,
    record_id: str,
    use_id: str,
    outcome: str,
    discriminated: bool | None = None,
    amended: bool = False,
    amendment_reason: str = "",
    judged_wrong: bool = False,
    judgement_id: str = "",
    session_id: str | None = None,
    dataset_id: str | None = None,
) -> ParityLedgerEntry:
    """Append an outcome entry linked to a registered record's metric choice."""
    store = _resolve_store(parity_store)
    reg_entry = _require_registered_record(store, record_id)
    if judged_wrong and not judgement_id.strip():
        raise MetricLedgerError("judged_wrong=True requires a non-empty judgement_id")
    if amended and not amendment_reason.strip():
        raise MetricLedgerError("amended=True requires a non-empty amendment_reason")

    m_root = metric_ledger_root(store.root)
    choices = [
        e
        for e in read_entries(m_root)
        if e.kind == KIND_METRIC_CHOICE
        and e.record_id == record_id
        and str(_parse_payload(e).get("use_id", "")) == use_id
    ]
    if not choices:
        raise MetricLedgerUnregisteredError(
            f"No metric-choice entry found for registered record {record_id!r}, use_id {use_id!r}"
        )
    target_choice = choices[-1]
    payload: dict[str, Any] = {
        "entry_type": KIND_METRIC_OUTCOME,
        "target_entry_id": target_choice.entry_id,
        "record_id": record_id,
        "declaration_sha256": target_choice.declaration_sha256,
        "use_id": use_id,
        "outcome": outcome,
        "discriminated": discriminated,
        "amended": bool(amended),
        "amendment_reason": amendment_reason.strip(),
        "judged_wrong": bool(judged_wrong),
        "overturned_judgement_id": judgement_id.strip(),
    }
    if session_id and session_id.strip():
        payload["session_id"] = session_id.strip()
    if dataset_id and dataset_id.strip():
        payload["dataset_id"] = dataset_id.strip()

    return append_entry(
        m_root,
        kind=KIND_METRIC_OUTCOME,
        record_id=record_id,
        declaration_sha256=target_choice.declaration_sha256,
        pair_key=reg_entry.pair_key,
        payload=payload,
        supersedes=target_choice.entry_id,
        store=store,
    )


def _folded_metric_entries(store: ParityStore) -> list[dict[str, Any]]:
    """Read metric-choice entries and fold appended outcome entries onto them."""
    m_root = metric_ledger_root(store.root)
    entries = read_entries(m_root)
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_entry_id: dict[str, dict[str, Any]] = {}

    for e in entries:
        pl = _parse_payload(e)
        if e.kind == KIND_METRIC_CHOICE:
            rec = dict(pl)
            rec["entry_id"] = e.entry_id
            rec["entry_hash"] = e.entry_hash
            rec["appended_at"] = e.appended_at
            key = (e.record_id, e.declaration_sha256, str(pl.get("use_id", "")))
            by_key[key] = rec
            by_entry_id[e.entry_id] = rec
        elif e.kind == KIND_METRIC_OUTCOME:
            target = by_entry_id.get(str(pl.get("target_entry_id", "")))
            if target is None:
                key = (e.record_id, e.declaration_sha256, str(pl.get("use_id", "")))
                target = by_key.get(key)
            if target is None:
                continue
            if pl.get("outcome") is not None:
                target["outcome"] = pl["outcome"]
            if pl.get("discriminated") is not None:
                target["discriminated"] = bool(pl["discriminated"])
            if pl.get("amended"):
                target["amended"] = True
                target["amendment_reason"] = str(pl.get("amendment_reason", ""))
            if pl.get("judged_wrong"):
                target["judged_wrong"] = True
                target["overturned_judgement_id"] = str(pl.get("overturned_judgement_id", ""))
            if isinstance(pl.get("session_id"), str) and pl["session_id"].strip():
                target["session_id"] = pl["session_id"].strip()
            if isinstance(pl.get("dataset_id"), str) and pl["dataset_id"].strip():
                ds = list(target.get("dataset_ids", []))
                ds_val = pl["dataset_id"].strip()
                if ds_val not in ds:
                    ds.append(ds_val)
                target["dataset_ids"] = ds
                target["dataset_id"] = ds_val
    return list(by_key.values())


def _filter_entries(
    rows: Sequence[Mapping[str, Any]],
    *,
    record_id: str | None = None,
    output_type: str | None = None,
    purpose: str | None = None,
    same_purpose: str | None = None,
    tool: str | None = None,
    kind: str | None = None,
    metric_id: str | None = None,
    overturned: bool = False,
) -> list[dict[str, Any]]:
    eff_purpose = same_purpose if same_purpose is not None else purpose
    out: list[dict[str, Any]] = []
    for row in rows:
        if record_id and str(row.get("record_id", "")) != record_id:
            continue
        if output_type and str(row.get("output_type", "")).lower() != output_type.strip().lower():
            continue
        if eff_purpose and str(row.get("purpose", "")).strip().lower() != eff_purpose.strip().lower():
            continue
        if tool and str(row.get("tool", "")).strip().lower() != tool.strip().lower():
            continue
        if kind and str(row.get("parity_kind", "")).strip().lower() != kind.strip().lower():
            continue
        if metric_id and str(row.get("metric_id", "")).strip().lower() != metric_id.strip().lower():
            continue
        if overturned and not (bool(row.get("judged_wrong")) or bool(row.get("amended"))):
            continue
        out.append(dict(row))
    return out


def query_metrics_list(
    parity_store: Path | str | ParityStore | None = None,
    *,
    record_id: str | None = None,
    kind: str | None = None,
    overturned: bool = False,
    include_seeds: bool = True,
    start_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Query 1: list metric-choice ledger entries (optionally filtered by record, kind, overturned)."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    rows: list[dict[str, Any]] = [dict(s) for s in SEED_PRECEDENTS] if include_seeds else []
    rows.extend(_folded_metric_entries(store))
    return _filter_entries(rows, record_id=record_id, kind=kind, overturned=overturned)


def query_metrics_by_output(
    parity_store: Path | str | ParityStore | None = None,
    output_type: str = "",
    *,
    purpose: str | None = None,
    same_purpose: str | None = None,
    kind: str | None = None,
    overturned: bool = False,
    include_seeds: bool = True,
    start_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Query 2: query metric choices by ``output_type`` and optional ``purpose`` / ``--same-purpose``."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    rows: list[dict[str, Any]] = [dict(s) for s in SEED_PRECEDENTS] if include_seeds else []
    rows.extend(_folded_metric_entries(store))
    return _filter_entries(
        rows,
        output_type=output_type or None,
        purpose=purpose,
        same_purpose=same_purpose,
        kind=kind,
        overturned=overturned,
    )


def query_metrics_by_tool(
    parity_store: Path | str | ParityStore | None = None,
    tool: str = "",
    *,
    kind: str | None = None,
    overturned: bool = False,
    include_seeds: bool = False,
    start_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Query 3: query metric choices by tool / implementation."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    rows: list[dict[str, Any]] = [dict(s) for s in SEED_PRECEDENTS] if include_seeds else []
    rows.extend(_folded_metric_entries(store))
    return _filter_entries(rows, tool=tool or None, kind=kind, overturned=overturned)


def query_metric_precedents(
    parity_store: Path | str | ParityStore | None = None,
    *,
    output_type: str | None = None,
    purpose: str | None = None,
    same_purpose: str | None = None,
    kind: str | None = None,
    metric_id: str | None = None,
    overturned: bool = False,
    include_seeds: bool = True,
    start_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Query 4: query metric precedents (including seed entries and derived record entries)."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    rows: list[dict[str, Any]] = [dict(s) for s in SEED_PRECEDENTS] if include_seeds else []
    rows.extend(_folded_metric_entries(store))
    return _filter_entries(
        rows,
        output_type=output_type,
        purpose=purpose,
        same_purpose=same_purpose,
        kind=kind,
        metric_id=metric_id,
        overturned=overturned,
    )


def verify_metric_ledger(
    parity_store: Path | str | ParityStore | None = None,
    *,
    start_dir: Path | None = None,
) -> dict[str, Any]:
    """Verify hash-chain integrity and confirm every entry is backed by a registered record."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    m_root = metric_ledger_root(store.root)
    findings: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []

    try:
        verdict = verify_chain(m_root)
    except ParityLedgerError as exc:
        return {
            "ok": False,
            "store_root": str(store.root),
            "entries_checked": 0,
            "chain": {"ok": False, "first_broken": None, "reason": str(exc)},
            "orphans": [],
            "findings": [{"code": "metric_ledger_error", "message": str(exc)}],
        }

    if not verdict.ok:
        findings.append(
            {
                "code": "metric_ledger_chain_broken",
                "entry_id": verdict.first_broken,
                "message": f"Metric ledger chain broken at {verdict.first_broken}: {verdict.reason}",
            }
        )

    reg_map = _registered_records_map(store)
    entries = read_entries(m_root) if verdict.ok else []
    known_choices: set[str] = set()

    for e in entries:
        pl = _parse_payload(e)
        if e.kind == KIND_METRIC_CHOICE:
            if (e.record_id, e.declaration_sha256) not in reg_map:
                orphan = {
                    "code": "metric_orphan_entry",
                    "entry_id": e.entry_id,
                    "kind": e.kind,
                    "record_id": e.record_id,
                    "declaration_sha256": e.declaration_sha256,
                    "use_id": pl.get("use_id"),
                    "message": (
                        f"Orphan metric_choice entry {e.entry_id} for unregistered "
                        f"({e.record_id}, {e.declaration_sha256})"
                    ),
                }
                orphans.append(orphan)
                findings.append(orphan)
            else:
                known_choices.add(e.entry_id)
        elif e.kind == KIND_METRIC_OUTCOME:
            target_id = str(pl.get("target_entry_id", ""))
            if (e.record_id, e.declaration_sha256) not in reg_map or (target_id and target_id not in known_choices):
                orphan = {
                    "code": "metric_orphan_outcome",
                    "entry_id": e.entry_id,
                    "kind": e.kind,
                    "record_id": e.record_id,
                    "declaration_sha256": e.declaration_sha256,
                    "target_entry_id": target_id,
                    "message": (
                        f"Orphan metric_outcome entry {e.entry_id} without backing registered "
                        f"metric_choice ({e.record_id}, target={target_id})"
                    ),
                }
                orphans.append(orphan)
                findings.append(orphan)
        else:
            orphan = {
                "code": "metric_unknown_entry_kind",
                "entry_id": e.entry_id,
                "kind": e.kind,
                "record_id": e.record_id,
                "message": f"Unknown metric ledger entry kind {e.kind!r} at {e.entry_id}",
            }
            orphans.append(orphan)
            findings.append(orphan)

    return {
        "ok": len(findings) == 0,
        "store_root": str(store.root),
        "entries_checked": verdict.entries_checked,
        "chain": {
            "ok": verdict.ok,
            "first_broken": verdict.first_broken,
            "reason": verdict.reason,
        },
        "orphans": orphans,
        "findings": findings,
    }


def lookup_g18_precedent_data(
    parity_store: Path | str | ParityStore | None = None,
    *,
    precedent: Mapping[str, Any] | None = None,
    use: Mapping[str, Any] | None = None,
    start_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve G18 precedent citations against seed and recorded metric-choice ledger entries."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    prec_map: Mapping[str, Any]
    if precedent is not None:
        prec_map = precedent
    elif use is not None:
        prec_map = _extract_use_precedent(store, use)
    else:
        prec_map = {}

    followed = [str(x).strip() for x in (prec_map.get("followed") or ()) if str(x).strip()]
    departure_reason = str(prec_map.get("departure_reason", "")).strip()

    all_rows = query_metric_precedents(store, include_seeds=True)
    index: dict[str, dict[str, Any]] = {}
    tuple_index: dict[tuple[str, str, str], dict[str, Any]] = {}
    use_tuple: tuple[str, str, str] | None = None
    if isinstance(use, Mapping) and isinstance(use.get("metric"), Mapping):
        pm = parse_use_metric_spec(use["metric"])
        if pm["id"] and pm["sha256"]:
            use_tuple = (str(pm["id"]), str(pm["sha256"]), str(pm["kwargs_sha256"]))
    for row in all_rows:
        tkey = (
            str(row.get("metric_id") or "").strip(),
            str(row.get("metric_impl_sha256") or "").strip().lower(),
            str(row.get("kwargs_sha256") or "").strip().lower(),
        )
        if tkey[0] and tkey[1]:
            tuple_index.setdefault(tkey, row)
        for key in (
            row.get("precedent_id"),
            row.get("entry_id"),
            row.get("metric_id"),
            f"{row.get('record_id')}:{row.get('use_id')}" if row.get("use_id") else None,
        ):
            if isinstance(key, str) and key.strip():
                index.setdefault(key.strip(), row)

    resolved: list[str] = []
    unresolved: list[str] = []
    overturned_citations: list[str] = []
    for fid in followed:
        match = None
        if use_tuple is not None and fid == use_tuple[0] and use_tuple in tuple_index:
            match = tuple_index[use_tuple]
        if match is None:
            match = index.get(fid)
        if match is None:
            unresolved.append(fid)
        else:
            resolved.append(fid)
            if bool(match.get("judged_wrong")) or bool(match.get("amended")):
                overturned_citations.append(fid)

    has_basis = bool(followed or departure_reason)
    valid = has_basis and len(unresolved) == 0
    if not has_basis:
        reason = "G18: neither precedent.followed nor precedent.departure_reason is non-empty"
    elif unresolved:
        reason = f"G18: unresolved precedent citation(s): {', '.join(unresolved)}"
    elif overturned_citations:
        reason = f"G18: cited precedent(s) were overturned/amended: {', '.join(overturned_citations)}"
    else:
        reason = "ok"

    return {
        "valid": valid,
        "followed": followed,
        "followed_resolved": resolved,
        "followed_unresolved": unresolved,
        "overturned_citations": overturned_citations,
        "departure_reason": departure_reason,
        "reason": reason,
    }


def build_od16_graduation_report(
    parity_store: Path | str | ParityStore | None = None,
    *,
    start_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate OD16 precedent graduation criteria. Proposes only; NEVER writes corpus cards."""
    store = _resolve_store(parity_store, start_dir=start_dir)
    rows = _folded_metric_entries(store)

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        metric_id = str(row.get("metric_id", "")).strip()
        purpose = str(row.get("purpose", "")).strip()
        if not metric_id or not purpose:
            continue
        groups.setdefault((metric_id, purpose), []).append(row)

    proposals: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for (metric_id, purpose), members in sorted(groups.items()):
        # Eligible records: discriminated=True, not amended, not judged_wrong
        clean = [
            m
            for m in members
            if m.get("discriminated") is True and not m.get("amended") and not m.get("judged_wrong")
        ]
        # Distinct records
        by_record: dict[str, dict[str, Any]] = {}
        for m in clean:
            by_record.setdefault(str(m.get("record_id", "")), m)

        n_records = len(by_record)
        tools = sorted({str(m.get("tool", "")).strip() for m in by_record.values() if str(m.get("tool", "")).strip()})
        sessions = sorted(
            {str(m.get("session_id", "")).strip() for m in by_record.values() if str(m.get("session_id", "")).strip()}
        )
        datasets: set[str] = set()
        for m in by_record.values():
            ds_list = m.get("dataset_ids") or []
            if isinstance(ds_list, list) and ds_list:
                # Dataset signature of this record
                ds_key = "|".join(sorted(str(x) for x in ds_list if str(x).strip()))
                if ds_key:
                    datasets.add(ds_key)
            elif isinstance(m.get("dataset_id"), str) and m["dataset_id"].strip():
                datasets.add(m["dataset_id"].strip())

        reasons: list[str] = []
        if any(m.get("amended") or m.get("judged_wrong") for m in members):
            reasons.append("group contains amended or judged_wrong entry")
        if n_records < 3:
            reasons.append(f"requires at least 3 discriminated records (found {n_records})")
        if len(tools) < 2:
            reasons.append(f"requires at least 2 distinct tools (found {len(tools)}: {tools})")
        if len(sessions) < min(3, max(n_records, 3)):
            reasons.append(f"requires distinct sessions across records (found {len(sessions)})")
        if len(datasets) < min(3, max(n_records, 3)):
            reasons.append(f"requires distinct datasets across records (found {len(datasets)})")

        candidate_summary = {
            "metric_id": metric_id,
            "purpose": purpose,
            "record_ids": sorted(by_record),
            "tools": tools,
            "sessions": sessions,
            "datasets": sorted(datasets),
        }
        if reasons:
            rejected.append({**candidate_summary, "reason": "; ".join(reasons)})
        else:
            proposals.append(
                {
                    **candidate_summary,
                    "severity": "info",
                    "source_check_mode": "report_only",
                    "target_dir": "agent_assets/corpus/design/",
                    "requires_owner_confirmation": True,
                    "proposed_card_title": f"Metric precedent for {purpose}: {metric_id}",
                }
            )

    return {
        "ok": True,
        "store_root": str(store.root),
        "proposals": proposals,
        "rejected": rejected,
        "cards_written": 0,
    }
