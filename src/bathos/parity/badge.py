"""Badge renderer (`T0`/`T1`), badge validation, and disclosure lints (WP30a).

Implements Spec 261123 §9.3.3, §9.3.4, §9.3.5, and §12.2 WP30a.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.axes import ACTIVE_G_CODES, dual_display_is_superseded_not_rerun
from bathos.parity.headline import (
    base_unknown,
    headline_qualifier,
    is_pass_value,
    qualify,
    record_headline,
)
from bathos.parity.schema import (
    APPLICABLE_G_CODES,
    DATA_TIERS,
    PARITY_KINDS_ORDER,
    PROBE_CONTRACT_VERSION_RE,
    STANDARD_VERSION,
    WEIGHTS_CHECKPOINT_STATUSES_GRADABLE,
    evidence_run_counts_as_dirty,
    resolve_authoritative_reference_from_list,
)

# Word 'parity' MUST be followed by one of: a kind word, "record(s)", or "report(s)" (§9.3.4, Rev 9 L2260).
# Hyphenated/underscored identifiers (e.g. "aminx-parity-v1", "my_parity_check") are excluded.
#: A command quoted as code (`` `bth parity regrade` ``) names a program and claims nothing.
_BARE_PARITY_RE = re.compile(
    r"(?<!`bth )(?<![\w./-])parity(?![\w/-]|\.\w)(?!\s+(?:bitwise|within[- ]tolerance|distributional|behavioural|association|approximate|records?|reports?)\b)",
    re.IGNORECASE,
)
_PASSES_OR_VALID_RE = re.compile(r"\b(?:PASSES|VALID)\b")
_PROVISIONAL_TOKEN_RE = re.compile(r"(?<![a-zA-Z0-9_-])\bPROVISIONAL\b(?![_-])")
_STD_VERSION_RE = re.compile(r"\bstd\s+\d+\.\d+\.\d+\b")


class BadgeValidationError(ValueError):
    """Raised when a T0/T1 badge fails structural validation (§9.3.4)."""


class ReportLintError(ValueError):
    """Raised when rendered report text violates bare-'parity' or PROVISIONAL rules (§9.3.4)."""


def format_kind_set(
    kinds: Sequence[str], *, fallback_from: str | None = None, incompat_class: str | None = None
) -> str:
    """Format KIND-SET in §3.4 order (uppercased with hyphen for within-tolerance)."""
    upper = [k.upper().replace("_", "-") for k in kinds]
    joined = " + ".join(upper)
    if fallback_from:
        fb_up = fallback_from.upper().replace("_", "-")
        cls_txt = incompat_class or "declared"
        return f"{joined} (fallback from {fb_up}: {cls_txt})"
    return joined


def format_reference_qualifier(
    references: Sequence[Mapping[str, Any]],
    *,
    chained_base: Mapping[str, Any] | None = None,
    reference_set: Mapping[str, Any] | None = None,
    headline: bool = False,
) -> str:
    """Render `<REFERENCE-QUALIFIER>@<REF-REV>` per §9.3.4."""
    if not references:
        return "upstream unknown@000000000000"
    ref = resolve_authoritative_reference_from_list(references, reference_set)
    kind = str(ref.get("kind", ""))
    ref_id = str(ref.get("id", "unknown"))
    ident = ref.get("identity", {})
    if kind == "upstream_live":
        if ident.get("commit"):
            rev = str(ident.get("commit", ""))[:12]
            base = f"upstream {ref_id}@{rev}"
        else:
            pkg = str(ident.get("package", ref_id))
            ver = str(ident.get("version", "unknown"))
            asha = str(ident.get("artifact_sha256", ""))[:12]
            base = f"upstream {pkg}@{ver} (artifact {asha})"
    elif kind == "chained_record":
        brec = str(ident.get("base_record", f"{ref_id}@000000000000"))
        bres = str(
            (chained_base or {}).get("base_reading") or (chained_base or {}).get("result") or "base"
        )
        base_result = str((chained_base or {}).get("result") or "")
        missing = headline_qualifier({"chained_base": chained_base or {}}) if headline else ""
        if base_result and missing:
            bres = bres.replace(base_result, qualify(base_result, missing), 1)
        base = f"chained record {brec} ({bres})"
    elif kind == "sealed_dump":
        ucommit = str(ident.get("upstream_commit", ""))[:12]
        dsha = str(ident.get("dump_sha256", ""))[:12]
        base = f"sealed dump {ref_id}@{ucommit} (dump {dsha})"
    elif kind == "published_values":
        doi = str(ident.get("doi", ref_id))
        trun = str(ident.get("transcription_run_id", ""))[:12]
        base = f"published values {doi}@{trun}"
    elif kind == "experimental_data":
        acc = str(ident.get("accession") or ref_id)
        dsha = str(ident.get("dataset_sha256") or ident.get("accession") or "")[:12]
        base = f"experiment {acc} (VALIDITY)@{dsha}"
    elif kind == "own_prior_version":
        rev = str(ident.get("commit", ""))[:12]
        base = f"own prior version (REGRESSION)@{rev}"
    elif kind == "reference_implementation":
        rev = str(ident.get("commit", ""))[:12]
        base = f"reference implementation {ref_id}@{rev}"
    else:
        base = f"{kind} {ref_id}@000000000000"
    if len(references) > 1:
        auth = ref.get("id")
        base = f"{base} (authoritative: {auth})"
    return base


def _cell_coverage_token(cov: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    nr = int(cov.get("not_run") or 0)
    nc = int(cov.get("not_covered") or 0)
    if nr > 0:
        parts.append(f"{nr} not run")
    if nc > 0:
        parts.append(f"{nc} not covered")
    if not parts:
        return None
    return f"partial ({', '.join(parts)})"


def _knob_coverage_token(cov: Mapping[str, Any]) -> str | None:
    u = cov.get("knobs_uncovered")
    if u is not None and int(u) > 0:
        noun = "knob" if int(u) == 1 else "knobs"
        return f"partial ({int(u)} {noun} uncovered)"
    return None


def _coverage_parts_token(cov: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    nr = int(cov.get("not_run") or 0)
    nc = int(cov.get("not_covered") or 0)
    u = cov.get("knobs_uncovered")
    if nr > 0:
        parts.append(f"{nr} not run")
    if nc > 0:
        parts.append(f"{nc} not covered")
    if u is not None and int(u) > 0:
        noun = "knob" if int(u) == 1 else "knobs"
        parts.append(f"{int(u)} {noun} uncovered")
    if cov.get("base_partial"):
        parts.append("base")
    if not parts:
        return None
    return f"partial ({', '.join(parts)})"


def _clauses_differ_in_cell_coverage(clauses: Sequence[Mapping[str, Any]]) -> bool:
    if len(clauses) <= 1:
        return False
    pairs = {
        (
            int(cl["axes"]["coverage"].get("not_run") or 0),
            int(cl["axes"]["coverage"].get("not_covered") or 0),
        )
        for cl in clauses
    }
    return len(pairs) > 1


def _axis_tokens_for_clause(
    clause: Mapping[str, Any],
    *,
    include_knobs_not_computed: bool,
    split_cell_and_knob_coverage: bool = False,
) -> list[str]:
    axes = clause["axes"]
    tokens: list[str] = []

    cov = axes["coverage"]
    if cov.get("value") != "full":
        if split_cell_and_knob_coverage:
            cell_pt = _cell_coverage_token(cov)
            if cell_pt is not None:
                tokens.append(cell_pt)
            if include_knobs_not_computed:
                if cov.get("knobs_uncovered") is None:
                    tokens.append("knobs not computed")
                else:
                    knob_pt = _knob_coverage_token(cov)
                    if knob_pt is not None:
                        tokens.append(knob_pt)
        else:
            pt = _coverage_parts_token(cov)
            if pt is not None:
                tokens.append(pt)
            elif cov.get("base_partial"):
                tokens.append("partial (base)")
            if cov.get("knobs_uncovered") is None and include_knobs_not_computed:
                tokens.append("knobs not computed")

    fresh = axes["freshness"]
    if fresh.get("value") == "stale":
        stale_k = int(fresh.get("stale_count") or 0)
        if fresh.get("base_stale"):
            tokens.append(f"stale ({stale_k}, base)" if stale_k > 0 else "stale (base)")
        else:
            tokens.append(f"stale ({stale_k})")

    reg = axes["registration"]
    if reg.get("value") in ("retrospective", "amended"):
        reg_tok = str(reg["value"])
        if reg.get("from_base"):
            reg_tok = f"{reg_tok} (base)"
        tokens.append(reg_tok)

    return tokens


def _render_clauses_and_shared_tokens(
    clauses: Sequence[Mapping[str, Any]],
    *,
    include_knobs_not_computed_in_axes: bool,
    force_inline_for_segment: bool = False,
    qualifier: str = "",
) -> tuple[str, list[str]]:
    if not clauses:
        return "NO RESULT WITHIN-TOLERANCE 0/0", []

    split_cov = (not force_inline_for_segment) and _clauses_differ_in_cell_coverage(clauses)
    per_clause_tokens = [
        _axis_tokens_for_clause(
            cl,
            include_knobs_not_computed=include_knobs_not_computed_in_axes,
            split_cell_and_knob_coverage=split_cov,
        )
        for cl in clauses
    ]

    if force_inline_for_segment:
        shared: list[str] = []
    else:
        # Shared tokens = tokens present in EVERY clause (preserving canonical order)
        first_set = set(per_clause_tokens[0])
        shared = [
            tok
            for tok in per_clause_tokens[0]
            if tok in first_set and all(tok in set(tlist) for tlist in per_clause_tokens[1:])
        ]

    shared_set = set(shared)
    rendered_clauses: list[str] = []
    for cl, tlist in zip(clauses, per_clause_tokens, strict=True):
        res_val = qualify(str(cl["axes"]["result"]["value"]), qualifier)
        kset = format_kind_set(
            cl["kinds"],
            fallback_from=cl.get("fallback_from"),
            incompat_class=cl.get("incompatibility_class"),
        )
        counts_txt = f"{int(cl['passing'])}/{int(cl['required'])}"
        inline = [tok for tok in tlist if tok not in shared_set]
        head = f"{res_val} {kset} {counts_txt}"
        if inline:
            rendered_clauses.append(f"{head}, {', '.join(inline)}")
        else:
            rendered_clauses.append(head)

    return "; ".join(rendered_clauses), shared


def needs_headline(report_body: Mapping[str, Any]) -> bool:
    """Whether something is missing beside a pass value of the report or its dual display."""
    dual = report_body.get("dual_display_result")
    return bool(headline_qualifier(report_body)) or bool(
        isinstance(dual, Mapping)
        and not dual_display_is_superseded_not_rerun(dual)
        and any(
            is_pass_value(((c.get("axes") or {}).get("result") or {}).get("value", ""))
            for c in dual.get("clauses") or ()
        )
        and headline_qualifier(report_body, dual=dual)
    )


def pins_headline(report_body: Mapping[str, Any]) -> bool:
    """Whether a new report stores a headline.

    Not when all that is missing is what an old chained base did not keep: the store may tell, and
    a stored "unknown" would outlive that. :func:`display_badge` still never shows it as complete.
    """
    if not needs_headline(report_body):
        return False
    return not base_unknown(report_body) or needs_headline({**report_body, "chained_base": {}})


def display_badge(report: Mapping[str, Any]) -> tuple[str, str]:
    """``(T0, T1)`` as a person should read them.

    The stored badge of a report built before the headline rule may say a bare ``PASSES``. It is
    part of the report's hash chain, so it stays as stored; what is shown is rendered again with the
    rule, keeping the stored tier hashes.
    """
    badge = report.get("badge")
    badge = badge if isinstance(badge, Mapping) else {}
    stored = str(badge.get("t0") or ""), str(badge.get("t1") or "")
    from bathos.parity.base_gaps import shown_with_base_gaps

    view = shown_with_base_gaps(report)
    if "headline" in view or not needs_headline(view):
        return stored
    body = {k: v for k, v in view.items() if k != "badge"}
    body["headline"] = record_headline(body)
    t0 = render_t0(body, str(badge.get("t1_sha256") or ""))
    t1 = render_t1(body, str(badge.get("t2_sha256") or ""))
    return t0, t1


def _render_dual_display(
    dual: Mapping[str, Any] | None,
    report_body: Mapping[str, Any] | None = None,
) -> str | None:
    if not dual:
        return None
    basis = str(dual.get("basis", "first_declared"))
    basis_label = "as registered" if basis == "registered" else "as first declared"
    if dual_display_is_superseded_not_rerun(dual):
        am_date = str(dual.get("amendment_date") or "").strip()
        am_jid = str(dual.get("amendment_judgement_id") or "").strip()
        details = [f"amended {am_date}" if am_date else "amended", "runs superseded"]
        if am_jid:
            details.append(am_jid)
        return f"{basis_label} ({', '.join(details)}): not re-run"
    prefix = f"{basis_label}:"
    seg_clauses_text, _ = _render_clauses_and_shared_tokens(
        dual.get("clauses", []),
        include_knobs_not_computed_in_axes=False,
        force_inline_for_segment=True,
        qualifier=(
            headline_qualifier(report_body, dual=dual)
            if report_body is not None and "headline" in report_body
            else ""
        ),
    )
    return f"{prefix} {seg_clauses_text}"


def _gate_counts(gates: Sequence[Mapping[str, Any]]) -> tuple[int, int, int, int]:
    enforce = sum(1 for g in gates if g.get("stage") == "enforce")
    advisory = sum(1 for g in gates if g.get("stage") == "advisory")
    shadow = sum(1 for g in gates if g.get("stage") == "shadow")
    not_active = sum(1 for g in gates if g.get("stage") == "not_active")
    return enforce, advisory, shadow, not_active


def _pairing_summary(report_body: Mapping[str, Any]) -> str:
    pairings = {
        str(c.get("pairing"))
        for c in report_body.get("cells", [])
        if c.get("pairing") in ("fixture", "live")
    }
    if not pairings:
        return "fixture"
    if len(pairings) == 1:
        return next(iter(pairings))
    return "mixed"


def _evidence_token(ev_level: str) -> str:
    if ev_level == "reexecuted":
        return "reexecuted"
    if ev_level == "none":
        return "no evidence"
    return "self-reported"


def format_impl_revision(raw_rev: str) -> str:
    """Format the 12-char implementation revision token (spec §9.3.4: ``<IMPL>@<rev>``, no suffix)."""
    return str(raw_rev or "000000000000")[:12]


_UNCONFIRMED_TOKEN = "implementation commit not confirmed: run-script checkout"


def _unconfirmed_checkout(block: Any) -> bool:
    """True when the named commit is the run script's, not confirmed as the implementation's."""
    return isinstance(block, Mapping) and block.get("commit_source") == "run_script_checkout"


_STATIC_IMPORT_TOKEN = "implementation commit confirmed without a loaded-files record"


def _implementation_revision_tokens(
    report_body: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(risk, declared)`` tokens for the measured implementation revision (debt 4325).

    Both are ``None`` for a report body without ``implementation_revision``, which renders as before.
    """
    block = report_body.get("implementation_revision")
    if not isinstance(block, Mapping):
        return None, None
    status = block.get("status")
    risk: str | None = None
    if status == "stated":
        risk = "implementation commit stated by adapter, tree not checked"
    elif status == "dirty":
        risk = "implementation code had uncommitted changes"
    elif status == "mixed":
        commits = ", ".join(str(c)[:12] for c in block.get("evidence_commits") or ())
        risk = f"implementation commits differ across evidence ({commits})"
    elif status != "observed":
        risk = "implementation commit not determined"
    declared = block.get("declared_commit")
    # A run-script commit is not confirmed to be the implementation's (see _unconfirmed_checkout_token),
    # so a differing declared commit is shown with that caveat beside it.
    prefix = "run-script checkout, " if _unconfirmed_checkout(block) else ""
    declared_tok = (
        f"{prefix}declared at {str(declared)[:12]}"
        if declared and declared != block.get("commit")
        else None
    )
    return risk, declared_tok


def _dirty_runs_count(report_body: Mapping[str, Any]) -> int:
    """Return ``k``, the distinct evidence runs that count as dirty (spec §3.11.2).

    Recomputed from ``environment.evidence_runs`` with the same predicate the grader uses.
    """
    ev_runs = report_body.get("environment", {}).get("evidence_runs", [])
    return len(
        {
            str(er.get("run_id"))
            for er in ev_runs
            if isinstance(er, Mapping) and er.get("run_id") and evidence_run_counts_as_dirty(er)
        }
    )


def _weights_attested_only_checked(parity_meta: Mapping[str, Any]) -> bool:
    w_status = parity_meta.get("weights_status")
    raw_wao = parity_meta.get("weights_attested_only")
    if raw_wao is not None and not isinstance(raw_wao, bool):
        raise BadgeValidationError(
            f"parity_metadata.weights_attested_only must be boolean, got {raw_wao!r}"
        )
    if w_status is not None:
        if not isinstance(w_status, str) or w_status not in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE:
            raise BadgeValidationError(f"invalid parity_metadata.weights_status {w_status!r}")
        expected_wao = w_status.startswith("attested_only")
        if raw_wao is not None and raw_wao is not expected_wao:
            raise BadgeValidationError(
                f"weights_attested_only={raw_wao!r} inconsistent with weights_status={w_status!r}"
            )
        return expected_wao
    return bool(raw_wao)


def _is_registry_unverified(report_body: Mapping[str, Any]) -> bool:
    parity_meta = report_body.get("parity_metadata", {})
    if bool(parity_meta.get("registry_unverified")):
        return True
    return any(
        "registry_unverified" in (c.get("flags") or ())
        for c in report_body.get("cells", [])
        if isinstance(c, Mapping)
    )


def _deviation_summary_token(report_body: Mapping[str, Any]) -> str | None:
    """Format ``deviations: <DEV-SPLIT> (<n> of <N> inputs)`` when categorized deviations exist."""
    counts = report_body.get("cell_counts", {})
    dev_cnt = int(counts.get("declared_deviations") or 0)
    dev_cats = counts.get("deviations_by_category")
    if dev_cnt <= 0 or not isinstance(dev_cats, Mapping):
        return None
    defect_n = int(dev_cats.get("defect") or 0)
    policy_n = int(dev_cats.get("policy") or 0)
    mixed_n = int(dev_cats.get("mixed") or 0)
    if defect_n + policy_n + mixed_n <= 0:
        return None
    split_parts: list[str] = []
    if defect_n > 0:
        split_parts.append(f"defect {defect_n}")
    if policy_n > 0:
        split_parts.append(f"policy {policy_n}")
    if mixed_n > 0:
        split_parts.append(f"mixed {mixed_n}")
    n_aff = int(counts.get("deviation_inputs_affected") or 0)
    n_tot = int(counts.get("deviation_inputs_total") or 0)
    return f"deviations: {', '.join(split_parts)} ({n_aff} of {n_tot} inputs)"


def _attribution_summary_token(report_body: Mapping[str, Any]) -> str | None:
    attr = report_body.get("attribution")
    if not isinstance(attr, Mapping) or not attr.get("present"):
        return None
    explained = int(attr.get("explained_count") or 0)
    total_fail = int(attr.get("total_baseline_failing") or 0)
    unexp = int(attr.get("ablation_unexplained_count") or 0)
    merged_parts: dict[str, int] = {}
    for suite in attr.get("suites") or ():
        if not isinstance(suite, Mapping):
            continue
        pcounts = suite.get("part_counts")
        if isinstance(pcounts, Mapping):
            for k, v in pcounts.items():
                if str(k) == "ablation_unexplained":
                    continue
                merged_parts[str(k)] = merged_parts.get(str(k), 0) + int(v or 0)
    part_items = [f"{v} {k}" for k, v in sorted(merged_parts.items()) if v > 0]
    inner = (
        f"{', '.join(part_items)}, {unexp} unexplained" if part_items else f"{unexp} unexplained"
    )
    return f"attribution: {explained}/{total_fail} ({inner})"


def _predictions_summary_token(report_body: Mapping[str, Any]) -> str | None:
    adjs = report_body.get("discrepancy_adjudications")
    if not isinstance(adjs, Mapping) or not adjs:
        return None
    total = len(adjs)
    status_counts: dict[str, int] = {}
    bases: set[str] = set()
    for info in adjs.values():
        if not isinstance(info, Mapping):
            continue
        st = str(info.get("adjudication_status") or "post_hoc")
        status_counts[st] = status_counts.get(st, 0) + 1
        pb = str(info.get("prediction_basis") or "")
        if pb:
            bases.add(pb)
    confirmed = status_counts.get("confirmed", 0)
    if confirmed == total and len(bases) == 1:
        summary = f"confirmed [{next(iter(bases))}]"
    else:
        ordered = ("confirmed", "partial", "refuted", "incomplete", "post_hoc")
        summary = ", ".join(
            f"{status_counts[s]} {s}" for s in ordered if status_counts.get(s, 0) > 0
        )
    return f"predictions: {confirmed}/{total} ({summary})"


def _t0_unexplained_warning_token(report_body: Mapping[str, Any]) -> str | None:
    attr = report_body.get("attribution")
    unexp = int(attr.get("ablation_unexplained_count") or 0) if isinstance(attr, Mapping) else 0
    adjs = report_body.get("discrepancy_adjudications")
    refuted = (
        sum(
            1
            for a in adjs.values()
            if isinstance(a, Mapping) and a.get("adjudication_status") == "refuted"
        )
        if isinstance(adjs, Mapping)
        else 0
    )
    if unexp > 0:
        return f"unexplained: {unexp}"
    if refuted > 0:
        return f"unexplained: {refuted}"
    return None


def format_prior_records_on_pair(count: int) -> str | None:
    """Render the informational ``prior records on this pair (k)`` report line (§3.17.1)."""
    if count > 0:
        return f"prior records on this pair ({int(count)})"
    return None


def _amendment_qualifier_counts(am_obj: Any) -> tuple[int, int, int, int] | None:
    """Return ``(m_count, v_count, p_count, r_count)`` from ``amendments``, or ``None`` if uncomputed."""
    if am_obj is None or isinstance(am_obj, str):
        return None
    if isinstance(am_obj, Mapping):
        if isinstance(am_obj.get("entries"), list):
            items: Sequence[Any] = am_obj["entries"]
        else:
            return (
                int(am_obj.get("m_count") or len(am_obj.get("m", ()) or ())),
                int(am_obj.get("v_count") or 0),
                int(am_obj.get("p_count") or 0),
                int(am_obj.get("r_count") or 0),
            )
    elif isinstance(am_obj, Sequence):
        items = am_obj
    else:
        return None

    m_cnt = v_cnt = p_cnt = r_cnt = 0
    for item in items:
        if not isinstance(item, Mapping):
            m_cnt += 1
            continue
        is_cleared = item.get("status") == "cleared" or item.get("cleared") is True
        if not is_cleared:
            m_cnt += 1
            continue
        route = str(item.get("route") or "").strip().upper()
        if route == "V":
            v_cnt += 1
        elif route == "P":
            p_cnt += 1
        elif route == "R":
            r_cnt += 1
    return m_cnt, v_cnt, p_cnt, r_cnt


def _amendment_qualifiers(report_body: Mapping[str, Any]) -> list[str]:
    counts = _amendment_qualifier_counts(report_body.get("amendments"))
    if counts is None:
        return []
    m_cnt, v_cnt, p_cnt, r_cnt = counts
    out: list[str] = []
    if m_cnt > 0:
        out.append(f"amendments after results ({m_cnt})")
    if v_cnt > 0:
        out.append(f"amended, re-derived from reference ({v_cnt})")
    if p_cnt > 0:
        out.append(f"amended, confirmed on held-out inputs ({p_cnt})")
    if r_cnt > 0:
        out.append(f"amended, re-run under unchanged criteria ({r_cnt})")
    return out


def _qualifiers(report_body: Mapping[str, Any]) -> list[str]:
    quals: list[str] = []
    parity_meta = report_body.get("parity_metadata", {})
    tool = report_body.get("tool", {})
    cells = report_body.get("cells", [])
    counts = report_body.get("cell_counts", {})
    clauses = report_body.get("clauses", [])

    if parity_meta.get("instrumentation") == "black_box":
        quals.append("black-box")
    quals.extend(t for t in _implementation_revision_tokens(report_body) if t is not None)
    if _unconfirmed_checkout(report_body.get("implementation_revision")):
        quals.append(_UNCONFIRMED_TOKEN)
    revision = report_body.get("implementation_revision")
    if isinstance(revision, Mapping) and revision.get("import_check") == "static":
        quals.append(_STATIC_IMPORT_TOKEN)
    if any(c.get("incompatibility_class") == "rng_scheme" for c in cells):
        quals.append("no RNG injection")

    contested_cnt = sum(1 for c in cells if c.get("verdict") == "contested")
    if contested_cnt > 0:
        quals.append(f"contested ({contested_cnt})")

    # declared deviations (k) unless result step 5 set the result (§9.3.4), or categorized WP44 token
    any_step5 = any(
        "EXCEPT DECLARED DEVIATIONS" in str(cl["axes"]["result"]["value"]) for cl in clauses
    )
    dev_cnt = int(counts.get("declared_deviations") or 0)
    dev_tok = _deviation_summary_token(report_body)
    if dev_cnt > 0 and not any_step5 and dev_tok is None:
        quals.append(f"declared deviations ({dev_cnt})")

    late_dev_cnt = sum(1 for c in cells if "deviation_declared_after_results" in c.get("flags", []))
    if late_dev_cnt > 0:
        quals.append(f"deviations declared after results ({late_dev_cnt})")

    waived_cnt = int(counts.get("waived") or 0)
    if waived_cnt > 0:
        quals.append(f"waived ({waived_cnt})")

    incompat_cnt = sum(1 for c in cells if c.get("incompatibility_class"))
    if incompat_cnt > 0:
        quals.append(f"incompatibility declared ({incompat_cnt})")

    quals.extend(_amendment_qualifiers(report_body))

    if parity_meta.get("has_owner_stated_tolerance"):
        quals.append("owner-stated tolerance")
    if _is_registry_unverified(report_body):
        quals.append("registry unverified")
    if _weights_attested_only_checked(parity_meta):
        quals.append("weights attested-only")

    sup_cnt = int(parity_meta.get("superseded_runs_count") or 0)
    if sup_cnt > 0:
        quals.append(f"superseded runs ({sup_cnt})")

    unprobed_k = int(counts.get("unprobed_assumptions") or 0)
    if unprobed_k > 0:
        quals.append(f"unprobed assumptions ({unprobed_k})")

    if tool.get("third_party"):
        quals.append("kinds declared by us")
    if _has_in_house_reference(report_body):
        quals.append("in-house reference")
    if parity_meta.get("control"):
        quals.append("control")
    if parity_meta.get("self_attested_ordering"):
        quals.append("self-attested ordering")
    if parity_meta.get("legacy"):
        quals.append("legacy")
    has_entry_point, has_file_pinned = _declared_metric_tokens(report_body)
    if has_entry_point:
        quals.append("plugin metric")
    if has_file_pinned:
        quals.append("sha256-pinned metric")
    dirty_k = _dirty_runs_count(report_body)
    if dirty_k > 0:
        quals.append(f"dirty runs ({dirty_k})")
    if dev_tok is not None:
        quals.append(dev_tok)
    known_def_k = (
        int(counts.get("known_defect_deviations") or 0) if isinstance(counts, Mapping) else 0
    )
    if known_def_k > 0:
        quals.append(f"known-defect deviations ({known_def_k})")
    attr_tok = _attribution_summary_token(report_body)
    if attr_tok is not None:
        quals.append(attr_tok)
    pred_tok = _predictions_summary_token(report_body)
    if pred_tok is not None:
        quals.append(pred_tok)
    counts = report_body.get("cell_counts", {})
    if isinstance(counts, Mapping):
        tol_f = int(counts.get("tolerated_failing") or 0)
        tol_t = int(counts.get("tolerated_total") or 0)
        if tol_f > 0 and tol_t > 0:
            quals.append(f"tolerated failing inputs ({tol_f} of {tol_t})")

    shared_k = _shared_stages_count(report_body)
    if shared_k > 0:
        quals.append(f"shared stages ({shared_k})")

    ev_level = str(report_body.get("evidence_level", "self_reported"))
    quals.append(_evidence_token(ev_level))
    if parity_meta.get("reference_self_reported"):
        quals.append("reference self-reported")

    return quals


def _has_in_house_reference(report_body: Mapping[str, Any]) -> bool:
    return any(
        isinstance(r, Mapping)
        and r.get("in_house") is True
        and r.get("role", "comparator") == "comparator"
        for r in report_body.get("references", [])
    )


def _shared_stages_count(report_body: Mapping[str, Any]) -> int:
    ss = report_body.get("shared_stages")
    if isinstance(ss, Mapping):
        stages = ss.get("stages")
        if isinstance(stages, Sequence) and not isinstance(stages, (str, bytes)):
            return len(stages)
        cnt = ss.get("declared_count")
        if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 0:
            return cnt
        return 0
    if isinstance(ss, Sequence) and not isinstance(ss, (str, bytes)):
        return len(ss)
    raw = report_body.get("shared_stage")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return len(raw)
    return 0


def _declared_metric_tokens(report_body: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(has_entry_point, has_file_pinned)`` for T1 badge qualifiers."""
    from bathos.parity.schema import parse_use_metric_spec

    has_entry_point = False
    has_file_pinned = False
    saw_declared = False

    decl_metrics = report_body.get("declared_metrics")
    if isinstance(decl_metrics, Mapping) and decl_metrics:
        for info in decl_metrics.values():
            if not isinstance(info, Mapping):
                continue
            src = str(info.get("source") or "").strip()
            if src == "entry_point":
                has_entry_point = True
                saw_declared = True
            elif src == "file_pinned":
                has_file_pinned = True
                saw_declared = True

    for u in report_body.get("uses", ()) or ():
        if not isinstance(u, Mapping):
            continue
        m = u.get("metric")
        if not isinstance(m, Mapping):
            continue
        parsed = parse_use_metric_spec(m)
        if parsed["source"] == "entry_point":
            has_entry_point = True
            saw_declared = True
        elif parsed["source"] == "file_pinned":
            has_file_pinned = True
            saw_declared = True

    if not saw_declared:
        # RW1 legacy fallback: cells[*].metric_values["plugin_metric"] is True without declared_metrics
        parity_meta = report_body.get("parity_metadata", {})
        if (isinstance(parity_meta, Mapping) and bool(parity_meta.get("has_plugin_metric"))) or any(
            isinstance(c, Mapping)
            and isinstance(c.get("metric_values"), Mapping)
            and c["metric_values"].get("plugin_metric") is True
            for c in report_body.get("cells", ()) or ()
        ):
            has_entry_point = True

    return has_entry_point, has_file_pinned


def _has_plugin_metric(report_body: Mapping[str, Any]) -> bool:
    return _declared_metric_tokens(report_body)[0]


_T1_GROUP_SEP = "‖"
_RISK_EXACT = frozenset(
    {
        "black-box",
        "no RNG injection",
        "owner-stated tolerance",
        "registry unverified",
        "weights attested-only",
        "self-attested ordering",
    }
)
_RISK_PREFIXES = (
    "contested (",
    "declared deviations (",
    "deviations declared after results (",
    "waived (",
    "incompatibility declared (",
    "amendments after results (",
    "amended, re-derived from reference (",
    "amended, confirmed on held-out inputs (",
    "amended, re-run under unchanged criteria (",
    "superseded runs (",
    "unprobed assumptions (",
    "dirty runs (",
    "deviations:",
    "known-defect deviations (",
    "attribution:",
    "predictions:",
    "tolerated failing inputs (",
    "implementation commit",
    "implementation code had uncommitted changes",
)
_NEUTRAL_EXACT = frozenset(
    {
        "kinds declared by us",
        "in-house reference",
        "control",
        "legacy",
        "plugin metric",
        "sha256-pinned metric",
        "self-reported",
        "reexecuted",
        "no evidence",
        "reference self-reported",
    }
)


def _is_risk_qualifier(token: str) -> bool:
    if token in _RISK_EXACT:
        return True
    return token.startswith(_RISK_PREFIXES)


def _risk_qualifiers(report_body: Mapping[str, Any]) -> list[str]:
    """Return caveat/disqualifier tokens, with high-severity flags first."""
    raw = [tok for tok in _qualifiers(report_body) if _is_risk_qualifier(tok)]
    priority = (
        "implementation commit",
        "implementation code had uncommitted changes",
        "owner-stated tolerance",
        "registry unverified",
        "weights attested-only",
        "dirty runs (",
        "self-attested ordering",
        "amendments after results (",
        "deviations declared after results (",
    )

    def _rank(tok: str) -> tuple[int, int]:
        for idx, key in enumerate(priority):
            if tok == key or tok.startswith(key):
                return (0, idx)
        return (1, 0)

    indexed = list(enumerate(raw))
    indexed.sort(key=lambda pair: (*_rank(pair[1]), pair[0]))
    return [tok for _, tok in indexed]


def _neutral_qualifiers(report_body: Mapping[str, Any]) -> list[str]:
    return [
        tok
        for tok in _qualifiers(report_body)
        if not _is_risk_qualifier(tok)
        and (tok in _NEUTRAL_EXACT or tok.startswith(("shared stages (", "declared at ", "run-script checkout, ")))
    ]


def _t0_risk_flag_count(report_body: Mapping[str, Any]) -> int:
    return len(_risk_qualifiers(report_body))


def split_t1_groups(t1: str) -> dict[str, list[str]]:
    """Split a rendered T1 badge into verdict / risk / provenance token groups."""
    segs = [s for s in t1.split(" · ") if s]
    groups: dict[str, list[str]] = {"verdict": [], "risk": [], "provenance": []}
    sep_count = sum(1 for seg in segs if seg == _T1_GROUP_SEP)
    # Canonical T1 always emits two separators (verdict ‖ risk ‖ provenance). A single
    # separator is the legacy clean-badge form: empty risk, remainder is provenance.
    if sep_count <= 1:
        bucket = "verdict"
        for seg in segs:
            if seg == _T1_GROUP_SEP:
                bucket = "provenance"
                continue
            groups[bucket].append(seg)
        return groups
    bucket = "verdict"
    for seg in segs:
        if seg == _T1_GROUP_SEP:
            bucket = "risk" if bucket == "verdict" else "provenance"
            continue
        groups[bucket].append(seg)
    return groups


def render_t1(report_body: Mapping[str, Any], h2_full: str) -> str:
    """Render the full T1 badge line carrying ``T2 <h2[:12]>`` (§9.3.4)."""
    parity_meta = report_body.get("parity_metadata", {})
    tool = report_body.get("tool", {})
    clauses = report_body.get("clauses", [])
    counts = report_body.get("cell_counts", {})
    gates = report_body.get("gates", [])

    verdict: list[str] = []
    if parity_meta.get("mode") == "exploratory":
        verdict.append("EXPLORATORY")

    # With no clauses there is no computed assurance: the pending count is every applicable check the
    # grader has not activated, derived from the same constants the grader uses (not a literal).
    no_clause_pending = len([c for c in APPLICABLE_G_CODES if c not in ACTIVE_G_CODES])
    assur = (
        clauses[0]["axes"]["assurance"]
        if clauses
        else (
            {"value": "PROVISIONAL", "pending_count": no_clause_pending}
            if no_clause_pending > 0
            else {"value": "gated", "pending_count": 0}
        )
    )
    if assur.get("value") == "PROVISIONAL":
        k_pend = int(assur.get("pending_count") or 0)
        base_pend = assur.get("base_pending_count")
        if base_pend is not None:
            verdict.append(f"PROVISIONAL ({k_pend} checks pending, base {int(base_pend)})")
        elif k_pend > 0:
            verdict.append(f"PROVISIONAL ({k_pend} checks pending)")

    clauses_txt, shared_tokens = _render_clauses_and_shared_tokens(
        clauses,
        include_knobs_not_computed_in_axes=False,  # T1 puts 'knobs not computed' once in knobs segment
        force_inline_for_segment=False,
        qualifier=headline_qualifier(report_body) if "headline" in report_body else "",
    )
    verdict.append(clauses_txt)
    verdict.extend(shared_tokens)

    dual_txt = _render_dual_display(report_body.get("dual_display_result"), report_body)
    if dual_txt:
        verdict.append(dual_txt)

    impl_name = str(tool.get("name", "unknown"))
    impl_rev = format_impl_revision(str(tool.get("revision", "000000000000")))
    ref_qual = format_reference_qualifier(
        report_body.get("references", []),
        chained_base=report_body.get("chained_base"),
        reference_set=report_body.get("reference_set"),
        headline="headline" in report_body,
    )
    verdict.append(f"{impl_name}@{impl_rev} vs {ref_qual}")

    risk = _risk_qualifiers(report_body)

    provenance: list[str] = [
        f"layer {parity_meta.get('layer_under_test', 'model')}",
        f"tier {parity_meta.get('badge_min_tier', 'toy')}",
        f"pairing {_pairing_summary(report_body)}",
    ]
    cov_knobs = counts.get("registry_knobs_covered")
    tot_knobs = counts.get("registry_knobs_non_excluded")
    if cov_knobs is not None and tot_knobs is not None:
        provenance.append(f"knobs {int(cov_knobs)}/{int(tot_knobs)}")
    else:
        provenance.append("knobs not computed")

    enf, adv, shd, na = _gate_counts(gates)
    provenance.append(f"gates: {enf} enforce, {adv} advisory, {shd} shadow, {na} not active")
    provenance.extend(_neutral_qualifiers(report_body))

    std_ver = str(report_body.get("standard_version", STANDARD_VERSION))
    provenance.append(f"std {std_ver}")
    probe_ver = report_body.get("probe_contract_version")
    if isinstance(probe_ver, str) and probe_ver.strip():
        provenance.append(f"probe {probe_ver.strip()}")
    provenance.append(f"T2 {h2_full[:12]}")

    parts = list(verdict)
    parts.append(_T1_GROUP_SEP)
    parts.extend(risk)
    parts.append(_T1_GROUP_SEP)
    parts.extend(provenance)
    return " · ".join(parts)


def render_t0(report_body: Mapping[str, Any], h1_full: str) -> str:
    """Render the short T0 badge carrying ``T1 <h1[:12]>`` (§9.3.4)."""
    parity_meta = report_body.get("parity_metadata", {})
    tool = report_body.get("tool", {})
    clauses = report_body.get("clauses", [])

    parts: list[str] = []
    if parity_meta.get("mode") == "exploratory":
        parts.append("EXPLORATORY")

    no_clause_pending = len([c for c in APPLICABLE_G_CODES if c not in ACTIVE_G_CODES])
    assur = (
        clauses[0]["axes"]["assurance"]
        if clauses
        else {"value": "PROVISIONAL" if no_clause_pending > 0 else "gated"}
    )
    if assur.get("value") == "PROVISIONAL":
        parts.append("PROVISIONAL")

    clauses_txt, shared_tokens = _render_clauses_and_shared_tokens(
        clauses,
        include_knobs_not_computed_in_axes=True,
        force_inline_for_segment=False,
        qualifier=headline_qualifier(report_body) if "headline" in report_body else "",
    )
    parts.append(clauses_txt)
    parts.extend(shared_tokens)

    dual_txt = _render_dual_display(report_body.get("dual_display_result"), report_body)
    if dual_txt:
        parts.append(dual_txt)

    impl_name = str(tool.get("name", "unknown"))
    impl_rev = format_impl_revision(str(tool.get("revision", "000000000000")))
    ref_qual = format_reference_qualifier(
        report_body.get("references", []),
        chained_base=report_body.get("chained_base"),
        reference_set=report_body.get("reference_set"),
        headline="headline" in report_body,
    )
    parts.append(f"{impl_name}@{impl_rev} vs {ref_qual}")
    if _unconfirmed_checkout(report_body.get("implementation_revision")):
        parts.append("run-script checkout")

    if parity_meta.get("has_owner_stated_tolerance"):
        parts.append("owner-stated tolerance")
    if parity_meta.get("self_attested_ordering"):
        parts.append("self-attested ordering")
    if _has_in_house_reference(report_body):
        parts.append("in-house reference")
    dirty_k = _dirty_runs_count(report_body)
    if dirty_k > 0:
        parts.append(f"dirty runs ({dirty_k})")
    dev_tok = _deviation_summary_token(report_body)
    if dev_tok is not None:
        parts.append(dev_tok)
    unexp_tok = _t0_unexplained_warning_token(report_body)
    if unexp_tok is not None:
        parts.append(unexp_tok)
    risk_k = _t0_risk_flag_count(report_body)
    if risk_k > 0:
        parts.append(f"risk flags ({risk_k})")

    ev_level = str(report_body.get("evidence_level", "self_reported"))
    parts.append(_evidence_token(ev_level))
    if parity_meta.get("reference_self_reported"):
        parts.append("reference self-reported")

    std_ver = str(report_body.get("standard_version", STANDARD_VERSION))
    parts.append(f"std {std_ver}")
    probe_ver = report_body.get("probe_contract_version")
    if isinstance(probe_ver, str) and probe_ver.strip():
        parts.append(f"probe {probe_ver.strip()}")
    parts.append(f"T1 {h1_full[:12]}")
    return " · ".join(parts)


def _has_impl_vs_ref_segment(segments: Sequence[str]) -> bool:
    for seg in segments:
        if " vs " not in seg:
            continue
        left, right = seg.split(" vs ", 1)
        if "@" not in left or "@" not in right:
            continue
        impl_name, impl_rev = left.rsplit("@", 1)
        ref_qual, ref_rev = right.rsplit("@", 1)
        if impl_name.strip() and impl_rev.strip() and ref_qual.strip() and ref_rev.strip():
            return True
    return False


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and text.startswith(", ", i):
            parts.append(text[start:i].strip())
            start = i + 2
            i += 2
            continue
        i += 1
    parts.append(text[start:].strip())
    return parts


def _segment_has_token(segments: Sequence[str], token: str) -> bool:
    if token in segments:
        return True
    for seg in segments:
        for clause_seg in seg.split("; "):
            # Inline axis tokens on clause segments are comma-separated after the clause head
            if ", " in clause_seg:
                _, tail = clause_seg.split(", ", 1)
                if token in _split_top_level_commas(tail):
                    return True
    return False


def validate_badge(
    t0: str,
    t1: str,
    report_body: Mapping[str, Any],
    *,
    require_version_pair: bool = False,
) -> list[str]:
    """Validate structural completeness of rendered T0 and T1 strings (§9.3.4)."""
    errors: list[str] = []
    t0_segs = t0.split(" · ")
    t1_segs = t1.split(" · ")
    raw_std = report_body.get("standard_version")
    expected_std_tok = (
        f"std {str(raw_std).strip()}" if isinstance(raw_std, str) and raw_std.strip() else None
    )
    has_probe_field = "probe_contract_version" in report_body
    raw_probe = report_body.get("probe_contract_version")
    expected_probe_tok: str | None = None
    if has_probe_field or require_version_pair:
        if not isinstance(raw_probe, str) or not PROBE_CONTRACT_VERSION_RE.match(raw_probe.strip()):
            errors.append(
                f"report.probe_contract_version {raw_probe!r} missing or invalid for version pair"
            )
        else:
            expected_probe_tok = f"probe {raw_probe.strip()}"

    for label, text, segs, expected_link in (
        ("T0", t0, t0_segs, "T1 "),
        ("T1", t1, t1_segs, "T2 "),
    ):
        if not _has_impl_vs_ref_segment(segs):
            errors.append(f"{label} missing <IMPL>@<rev> vs <REFERENCE-QUALIFIER>@<REF-REV>")
        if not _STD_VERSION_RE.search(text):
            errors.append(f"{label} missing 'std x.y.z'")
        elif expected_std_tok is not None and expected_std_tok not in segs:
            errors.append(f"{label} missing standard version token {expected_std_tok!r}")
        if expected_probe_tok is not None and expected_probe_tok not in segs:
            errors.append(f"{label} missing version pair token {expected_probe_tok!r}")
        if (
            not segs
            or not segs[-1].startswith(expected_link)
            or len(segs[-1]) <= len(expected_link)
        ):
            errors.append(f"{label} missing tier link '{expected_link}<hash>'")

    parity_meta = report_body.get("parity_metadata", {})
    if parity_meta.get("mode") == "exploratory":
        if not t0_segs or t0_segs[0] != "EXPLORATORY":
            errors.append("T0 missing leading EXPLORATORY when mode is exploratory")
        if not t1_segs or t1_segs[0] != "EXPLORATORY":
            errors.append("T1 missing leading EXPLORATORY when mode is exploratory")
    elif parity_meta.get("mode") == "confirmatory":
        if "EXPLORATORY" in t0_segs:
            errors.append("T0 must not contain EXPLORATORY when mode is confirmatory")
        if "EXPLORATORY" in t1_segs:
            errors.append("T1 must not contain EXPLORATORY when mode is confirmatory")

    for token in _implementation_revision_tokens(report_body):
        if token is not None and token not in t1_segs:
            errors.append(f"T1 missing {token!r} qualifier")
    if _unconfirmed_checkout(report_body.get("implementation_revision")):
        if "run-script checkout" not in t0_segs:
            errors.append("T0 missing 'run-script checkout' qualifier")
        if _UNCONFIRMED_TOKEN not in t1_segs:
            errors.append(f"T1 missing {_UNCONFIRMED_TOKEN!r} qualifier")

    if parity_meta.get("has_owner_stated_tolerance"):
        if "owner-stated tolerance" not in t0_segs:
            errors.append("T0 missing 'owner-stated tolerance' qualifier")
        if "owner-stated tolerance" not in t1_segs:
            errors.append("T1 missing 'owner-stated tolerance' qualifier")
    if _has_in_house_reference(report_body):
        if "in-house reference" not in t0_segs:
            errors.append("T0 missing 'in-house reference' qualifier")
        if "in-house reference" not in t1_segs:
            errors.append("T1 missing 'in-house reference' qualifier")

    ev_level = str(report_body.get("evidence_level", "self_reported"))
    expected_ev_tok = _evidence_token(ev_level)
    if expected_ev_tok not in t0_segs:
        errors.append(f"T0 missing evidence level token {expected_ev_tok!r}")
    if expected_ev_tok not in t1_segs:
        errors.append(f"T1 missing evidence level token {expected_ev_tok!r}")
    if parity_meta.get("reference_self_reported"):
        if "reference self-reported" not in t0_segs:
            errors.append("T0 missing 'reference self-reported' qualifier")
        if "reference self-reported" not in t1_segs:
            errors.append("T1 missing 'reference self-reported' qualifier")
    if parity_meta.get("self_attested_ordering"):
        if "self-attested ordering" not in t0_segs:
            errors.append("T0 missing 'self-attested ordering' qualifier")
        if "self-attested ordering" not in t1_segs:
            errors.append("T1 missing 'self-attested ordering' qualifier")
    else:
        if "self-attested ordering" in t0_segs:
            errors.append("T0 must not contain 'self-attested ordering' qualifier")
        if "self-attested ordering" in t1_segs:
            errors.append("T1 must not contain 'self-attested ordering' qualifier")
    try:
        is_attested_only = _weights_attested_only_checked(parity_meta)
    except BadgeValidationError as exc:
        errors.append(str(exc))
        is_attested_only = False
    if is_attested_only and "weights attested-only" not in t1_segs:
        errors.append("T1 missing 'weights attested-only' qualifier")
    if "weights attested-only" in t0_segs:
        errors.append("T0 must not contain 'weights attested-only' qualifier")
    if not is_attested_only and "weights attested-only" in t1_segs:
        errors.append(
            "T1 must not contain 'weights attested-only' when weights are not attested-only"
        )

    reg_unverified = _is_registry_unverified(report_body)
    if reg_unverified and "registry unverified" not in t1_segs:
        errors.append("T1 missing 'registry unverified' qualifier")
    if not reg_unverified and "registry unverified" in t1_segs:
        errors.append("T1 must not contain 'registry unverified' when registry is verified")
    if "registry unverified" in t0_segs:
        errors.append("T0 must not contain 'registry unverified' qualifier")
    if "registry unverified" in t1_segs:
        ru_idx = t1_segs.index("registry unverified")
        if "owner-stated tolerance" in t1_segs and t1_segs.index("owner-stated tolerance") > ru_idx:
            errors.append(
                "T1 'registry unverified' must appear after 'owner-stated tolerance' (§9.3.4)"
            )
        for later_exact in (
            "weights attested-only",
            "kinds declared by us",
            "in-house reference",
            "control",
            "self-attested ordering",
            "legacy",
            "self-reported",
            "reexecuted",
            "no evidence",
            "reference self-reported",
        ):
            if later_exact in t1_segs and t1_segs.index(later_exact) < ru_idx:
                errors.append(
                    f"T1 'registry unverified' must appear before {later_exact!r} (§9.3.4)"
                )
        for idx, seg in enumerate(t1_segs):
            if idx < ru_idx and seg.startswith(
                ("superseded runs (", "unprobed assumptions (", "dirty runs (", "std ", "probe ")
            ):
                errors.append(f"T1 'registry unverified' must appear before {seg!r} (§9.3.4)")

    try:
        dirty_k: int | None = _dirty_runs_count(report_body)
    except ValueError as exc:
        errors.append(str(exc))
        dirty_k = None
    if dirty_k is not None:
        expected_dirty_tok = f"dirty runs ({dirty_k})"
        counted_cell_k = report_body.get("cell_counts", {}).get("dirty_runs")
        # A result always records cell_counts.dirty_runs (the result schema requires it); a synthetic body
        # that omits it is not checked here. A present value must be a non-bool int equal to k.
        if counted_cell_k is not None:
            if not (isinstance(counted_cell_k, int) and not isinstance(counted_cell_k, bool)):
                errors.append(
                    f"cell_counts.dirty_runs {counted_cell_k!r} must be an integer (not bool)"
                )
            elif counted_cell_k != dirty_k:
                errors.append(
                    f"cell_counts.dirty_runs {counted_cell_k!r} disagrees with evidence_runs[] (k = {dirty_k})"
                )
        for label, segs in (("T0", t0_segs), ("T1", t1_segs)):
            # Any segment that mentions a dirty-runs claim must be exactly 'dirty runs (<n>)': a claim
            # embedded in another segment (for example 'self-reported dirty runs (3)') is refused.
            claims = [s for s in segs if "dirty runs" in s]
            exact = [s for s in claims if re.fullmatch(r"dirty runs \((\d+)\)", s)]
            for s in claims:
                if s not in exact:
                    errors.append(
                        f"{label} has a dirty-runs segment that is not exactly 'dirty runs (<n>)': {s!r}"
                    )
            if len(exact) > 1:
                errors.append(f"{label} has {len(exact)} 'dirty runs (k)' tokens; expected one")
            if dirty_k > 0 and expected_dirty_tok not in segs:
                errors.append(f"{label} missing {expected_dirty_tok!r} qualifier")
            if dirty_k == 0 and exact:
                errors.append(f"{label} must not contain 'dirty runs (k)' when k = 0")
    sup_cnt = int(parity_meta.get("superseded_runs_count") or 0)
    if sup_cnt > 0:
        expected_sup_tok = f"superseded runs ({sup_cnt})"
        if expected_sup_tok not in t1_segs:
            errors.append(f"T1 missing {expected_sup_tok!r} qualifier")
        if any(s.startswith("superseded runs (") for s in t0_segs):
            errors.append("T0 must not contain 'superseded runs (k)' qualifier")
    if parity_meta.get("legacy") and "legacy" not in t1_segs:
        errors.append("T1 missing 'legacy' qualifier")
    if "plugin metric" in t0_segs:
        errors.append("T0 must not contain 'plugin metric' qualifier")
    if "sha256-pinned metric" in t0_segs:
        errors.append("T0 must not contain 'sha256-pinned metric' qualifier")
    has_ep_tok, has_fp_tok = _declared_metric_tokens(report_body)
    if has_ep_tok and "plugin metric" not in t1_segs:
        errors.append("T1 missing 'plugin metric' qualifier")
    elif not has_ep_tok and "plugin metric" in t1_segs:
        errors.append(
            "T1 must not contain 'plugin metric' without entry_point or legacy plugin metric"
        )
    if has_fp_tok and "sha256-pinned metric" not in t1_segs:
        errors.append("T1 missing 'sha256-pinned metric' qualifier")
    elif not has_fp_tok and "sha256-pinned metric" in t1_segs:
        errors.append("T1 must not contain 'sha256-pinned metric' without file_pinned metric")

    cell_counts = report_body.get("cell_counts", {})
    tol_f = (
        int(cell_counts.get("tolerated_failing") or 0) if isinstance(cell_counts, Mapping) else 0
    )
    tol_t = int(cell_counts.get("tolerated_total") or 0) if isinstance(cell_counts, Mapping) else 0
    if any(s.startswith("tolerated failing inputs (") for s in t0_segs):
        errors.append("T0 must not contain 'tolerated failing inputs (<f> of <T>)' qualifier")
    if tol_f > 0 and tol_t > 0:
        expected_tol_tok = f"tolerated failing inputs ({tol_f} of {tol_t})"
        if expected_tol_tok not in t1_segs:
            errors.append(f"T1 missing {expected_tol_tok!r} qualifier")
    elif any(s.startswith("tolerated failing inputs (") for s in t1_segs):
        errors.append("T1 must not contain 'tolerated failing inputs' when tolerated_failing == 0")

    shared_k = _shared_stages_count(report_body)
    ss_obj = report_body.get("shared_stages")
    if isinstance(ss_obj, Mapping):
        dc = ss_obj.get("declared_count")
        st_list = ss_obj.get("stages")
        if (
            isinstance(dc, int)
            and not isinstance(dc, bool)
            and isinstance(st_list, Sequence)
            and not isinstance(st_list, (str, bytes))
            and dc != len(st_list)
        ):
            errors.append(
                f"shared_stages.declared_count ({dc}) disagrees with len(shared_stages.stages) ({len(st_list)})"
            )
    if any("shared stages" in s for s in t0_segs):
        errors.append("T0 must not contain 'shared stages (k)' qualifier")
    ss_claims = [s for s in t1_segs if "shared stages" in s]
    ss_exact = [s for s in ss_claims if re.fullmatch(r"shared stages \((\d+)\)", s)]
    for s in ss_claims:
        if s not in ss_exact:
            errors.append(
                f"T1 has a shared-stages segment that is not exactly 'shared stages (<k>)': {s!r}"
            )
    if len(ss_exact) > 1:
        errors.append(f"T1 has {len(ss_exact)} 'shared stages (k)' tokens; expected one")
    if shared_k > 0:
        expected_ss_tok = f"shared stages ({shared_k})"
        if expected_ss_tok not in t1_segs:
            errors.append(f"T1 missing {expected_ss_tok!r} qualifier")
    elif ss_exact:
        errors.append("T1 must not contain 'shared stages (k)' when k = 0")

    # Deviations split validation on both T0 and T1 when deviations_by_category is provided (§9.3.4)
    decl_dev_k = int(cell_counts.get("declared_deviations") or 0)
    dev_cats = cell_counts.get("deviations_by_category")
    if dev_cats is not None:
        if not isinstance(dev_cats, Mapping):
            errors.append("cell_counts.deviations_by_category must be an object")
        else:
            defect_n = dev_cats.get("defect", 0)
            policy_n = dev_cats.get("policy", 0)
            mixed_n = dev_cats.get("mixed", 0)
            if (
                not isinstance(defect_n, int)
                or isinstance(defect_n, bool)
                or defect_n < 0
                or not isinstance(policy_n, int)
                or isinstance(policy_n, bool)
                or policy_n < 0
                or not isinstance(mixed_n, int)
                or isinstance(mixed_n, bool)
                or mixed_n < 0
            ):
                errors.append(
                    "cell_counts.deviations_by_category defect/policy/mixed must be non-negative ints"
                )
            elif defect_n + policy_n + mixed_n != decl_dev_k:
                errors.append(
                    f"cell_counts.deviations_by_category sum ({defect_n + policy_n + mixed_n}) != declared_deviations ({decl_dev_k})"
                )
            elif decl_dev_k > 0:
                n_aff = cell_counts.get("deviation_inputs_affected")
                n_tot = cell_counts.get("deviation_inputs_total")
                if (
                    not isinstance(n_aff, int)
                    or isinstance(n_aff, bool)
                    or n_aff < 0
                    or not isinstance(n_tot, int)
                    or isinstance(n_tot, bool)
                    or n_tot < 1
                    or n_aff > n_tot
                ):
                    errors.append(
                        f"cell_counts deviation_inputs_affected={n_aff!r} / deviation_inputs_total={n_tot!r} invalid"
                    )
                else:
                    expected_dev_tok = _deviation_summary_token(report_body)
                    for label, segs in (("T0", t0_segs), ("T1", t1_segs)):
                        claims = [s for s in segs if s.startswith("deviations:")]
                        if expected_dev_tok not in segs:
                            errors.append(f"{label} missing {expected_dev_tok!r} qualifier")
                        if len(claims) > 1:
                            errors.append(
                                f"{label} has {len(claims)} 'deviations:' segments; expected one"
                            )

    # Known-defect deviations from another record (#4133)
    raw_kd = (
        cell_counts.get("known_defect_deviations") if isinstance(cell_counts, Mapping) else None
    )
    if raw_kd is not None:
        if not isinstance(raw_kd, int) or isinstance(raw_kd, bool) or raw_kd < 0:
            errors.append(
                f"cell_counts.known_defect_deviations {raw_kd!r} must be a non-negative integer"
            )
            kd_k = 0
        else:
            kd_k = raw_kd
    else:
        kd_k = 0
    if any(s.startswith("known-defect deviations (") for s in t0_segs):
        errors.append("T0 must not contain 'known-defect deviations (<k>)' qualifier")
    kd_claims = [s for s in t1_segs if "known-defect deviations" in s]
    kd_exact = [s for s in kd_claims if re.fullmatch(r"known-defect deviations \((\d+)\)", s)]
    for s in kd_claims:
        if s not in kd_exact:
            errors.append(
                f"T1 has a known-defect-deviations segment that is not 'known-defect deviations (<k>)': {s!r}"
            )
    if len(kd_exact) > 1:
        errors.append(f"T1 has {len(kd_exact)} 'known-defect deviations (k)' tokens; expected one")
    if kd_k > 0:
        expected_kd_tok = f"known-defect deviations ({kd_k})"
        if expected_kd_tok not in t1_segs:
            errors.append(f"T1 missing {expected_kd_tok!r} qualifier")
    elif kd_exact:
        errors.append("T1 must not contain 'known-defect deviations (k)' when k = 0")

    # Attribution / prediction badge token parity (R11, #4126)
    expected_attr_tok = _attribution_summary_token(report_body)
    if expected_attr_tok is not None:
        if expected_attr_tok not in t1_segs:
            errors.append(f"T1 missing {expected_attr_tok!r} qualifier")
        if any(s.startswith("attribution:") for s in t0_segs):
            errors.append("T0 must not contain 'attribution:' qualifier")
    expected_pred_tok = _predictions_summary_token(report_body)
    if expected_pred_tok is not None:
        if expected_pred_tok not in t1_segs:
            errors.append(f"T1 missing {expected_pred_tok!r} qualifier")
        if any(s.startswith("predictions:") for s in t0_segs):
            errors.append("T0 must not contain 'predictions:' qualifier")
    expected_unexp_tok = _t0_unexplained_warning_token(report_body)
    if expected_unexp_tok is not None:
        if expected_unexp_tok not in t0_segs:
            errors.append(f"T0 missing {expected_unexp_tok!r} warning token")
    elif any(s.startswith("unexplained:") for s in t0_segs):
        errors.append("T0 must not contain 'unexplained:' when unexplained == 0")

    # Chained base 5-axis floor check (§9.3.2)
    chained_base = report_body.get("chained_base")
    if isinstance(chained_base, Mapping) and chained_base.get("status") == "ok":
        from bathos.parity.axes import _REG_ORDER, _result_sort_rank

        base_res_val = str(chained_base.get("result", ""))
        base_res_rank = _result_sort_rank(base_res_val)
        base_cov_val = str(chained_base.get("coverage", "full"))
        raw_base_assur = chained_base.get("assurance")
        base_assur_val = (
            str(raw_base_assur.get("value", "")) if isinstance(raw_base_assur, Mapping) else ""
        )
        base_fresh_val = str(chained_base.get("freshness", "current"))
        base_reg_val = str(chained_base.get("registration", "prospective"))
        for cl in report_body.get("clauses", []):
            axes = cl["axes"]
            if (
                base_res_rank < 4
                and _result_sort_rank(str(axes["result"]["value"])) > base_res_rank
            ):
                errors.append(
                    f"clause {cl.get('clause_id')} result {axes['result']['value']!r} violates chained base floor {base_res_val!r}"
                )
            if base_cov_val == "partial" and axes["coverage"].get("value") != "partial":
                errors.append(
                    f"clause {cl.get('clause_id')} coverage violates chained base partial floor"
                )
            if base_assur_val == "PROVISIONAL" and axes["assurance"].get("value") != "PROVISIONAL":
                errors.append(
                    f"clause {cl.get('clause_id')} assurance violates chained base PROVISIONAL floor"
                )
            if base_fresh_val == "stale" and axes["freshness"].get("value") != "stale":
                errors.append(
                    f"clause {cl.get('clause_id')} freshness violates chained base stale floor"
                )
            if _REG_ORDER.get(base_reg_val, 99) < _REG_ORDER.get(
                str(axes["registration"].get("value")), 99
            ):
                errors.append(
                    f"clause {cl.get('clause_id')} registration violates chained base {base_reg_val!r} floor"
                )

    clauses = report_body.get("clauses", [])
    split_cov = _clauses_differ_in_cell_coverage(clauses)
    saw_amended = False
    for cl in clauses:
        axes = cl["axes"]
        assur = axes["assurance"]["value"]
        cov = axes["coverage"]
        fresh = axes["freshness"]["value"]
        reg = axes["registration"]["value"]
        if reg == "amended" and not axes["registration"].get("from_base"):
            saw_amended = True

        if assur == "PROVISIONAL":
            if "PROVISIONAL" not in t0_segs:
                errors.append("T0 missing PROVISIONAL when assurance is PROVISIONAL")
            if not any(
                s.startswith("PROVISIONAL (") and "checks pending" in s and s.endswith(")")
                for s in t1_segs
            ):
                errors.append("T1 missing 'PROVISIONAL (<k> checks pending)'")
        if cov["value"] == "partial":
            if split_cov:
                cell_pt = _cell_coverage_token(cov)
                if cell_pt and (
                    not _segment_has_token(t0_segs, cell_pt)
                    or not _segment_has_token(t1_segs, cell_pt)
                ):
                    errors.append(f"badge missing coverage token {cell_pt!r}")
                if cov.get("knobs_uncovered") is None:
                    if not _segment_has_token(
                        t0_segs, "knobs not computed"
                    ) or not _segment_has_token(t1_segs, "knobs not computed"):
                        errors.append("badge missing 'knobs not computed' for uncomputed u")
                else:
                    knob_pt = _knob_coverage_token(cov)
                    if knob_pt:
                        if not _segment_has_token(t0_segs, knob_pt):
                            errors.append(f"T0 missing knob coverage token {knob_pt!r}")
                        if not _segment_has_token(t1_segs, knob_pt) and not any(
                            s.startswith("knobs ") for s in t1_segs
                        ):
                            errors.append(
                                f"T1 missing knob coverage token {knob_pt!r} or 'knobs <cov>/<tot>'"
                            )
            else:
                pt = _coverage_parts_token(cov)
                if pt is None and cov.get("base_partial"):
                    pt = "partial (base)"
                if pt and (
                    not _segment_has_token(t0_segs, pt) or not _segment_has_token(t1_segs, pt)
                ):
                    errors.append(f"badge missing coverage token {pt!r}")
                if cov.get("knobs_uncovered") is None and (
                    not _segment_has_token(t0_segs, "knobs not computed")
                    or not _segment_has_token(t1_segs, "knobs not computed")
                ):
                    errors.append("badge missing 'knobs not computed' for uncomputed u")
        if fresh == "stale":
            stale_k = int(axes["freshness"].get("stale_count") or 0)
            if axes["freshness"].get("base_stale"):
                st_tok = f"stale ({stale_k}, base)" if stale_k > 0 else "stale (base)"
            else:
                st_tok = f"stale ({stale_k})"
            if not _segment_has_token(t0_segs, st_tok) or not _segment_has_token(t1_segs, st_tok):
                errors.append(f"badge missing non-default freshness token {st_tok!r}")
        if reg in ("retrospective", "amended"):
            reg_tok = f"{reg} (base)" if axes["registration"].get("from_base") else reg
            if not _segment_has_token(t0_segs, reg_tok) or not _segment_has_token(t1_segs, reg_tok):
                errors.append(f"badge missing non-default registration token {reg_tok!r}")

    am_counts = _amendment_qualifier_counts(report_body.get("amendments"))
    if am_counts is not None:
        m_cnt, v_cnt, p_cnt, r_cnt = am_counts
        for cnt, prefix in (
            (m_cnt, "amendments after results ("),
            (v_cnt, "amended, re-derived from reference ("),
            (p_cnt, "amended, confirmed on held-out inputs ("),
            (r_cnt, "amended, re-run under unchanged criteria ("),
        ):
            expected_tok = f"{prefix}{cnt})"
            if cnt > 0 and expected_tok not in t1_segs:
                errors.append(f"T1 missing {expected_tok!r} qualifier")
            elif cnt == 0 and any(s.startswith(prefix) for s in t1_segs):
                errors.append(f"T1 must not contain {prefix}...) when count is 0")

    # Stage 5 T1 grouping: risk/caveat tokens appear before provenance/contract metadata.
    # Relative order among remaining revision-11 tokens is preserved inside each bucket.
    r11_checks: list[tuple[str, int]] = []
    for idx, seg in enumerate(t1_segs):
        if re.fullmatch(r"dirty runs \(\d+\)", seg):
            r11_checks.append(("dirty runs", idx))
        elif seg.startswith("deviations:"):
            r11_checks.append(("deviations:", idx))
        elif seg.startswith("tolerated failing inputs ("):
            r11_checks.append(("tolerated failing inputs", idx))
        elif seg == "in-house reference":
            r11_checks.append(("in-house reference", idx))
        elif seg == "plugin metric":
            r11_checks.append(("plugin metric", idx))
        elif seg == "sha256-pinned metric":
            r11_checks.append(("sha256-pinned metric", idx))
        elif re.fullmatch(r"shared stages \(\d+\)", seg):
            r11_checks.append(("shared stages", idx))
    r11_order = {
        "dirty runs": 0,
        "deviations:": 1,
        "tolerated failing inputs": 2,
        "in-house reference": 3,
        "plugin metric": 4,
        "sha256-pinned metric": 5,
        "shared stages": 6,
    }
    for pos in range(len(r11_checks) - 1):
        name_a, idx_a = r11_checks[pos]
        name_b, idx_b = r11_checks[pos + 1]
        if r11_order[name_a] > r11_order[name_b] and idx_a < idx_b:
            errors.append(
                f"T1 revision-11 qualifiers out of order ({name_a!r} before {name_b!r}; expected §9.3.4 order)"
            )
    if "‖" in t1_segs:
        layer_idx = next((i for i, seg in enumerate(t1_segs) if seg.startswith("layer ")), None)
        if layer_idx is not None:
            for tok in (
                "dirty runs",
                "owner-stated tolerance",
                "registry unverified",
                "weights attested-only",
                "self-attested ordering",
            ):
                tok_idx = next(
                    (
                        i
                        for i, seg in enumerate(t1_segs)
                        if seg == tok
                        or (tok == "dirty runs" and re.fullmatch(r"dirty runs \(\d+\)", seg))
                    ),
                    None,
                )
                if tok_idx is not None and tok_idx > layer_idx:
                    errors.append(f"T1 risk flag {tok!r} must appear before provenance metadata")

    dual = report_body.get("dual_display_result")
    am_obj = report_body.get("amendments")
    has_post_baseline_amendments = False
    if isinstance(am_obj, Sequence) and not isinstance(am_obj, str):
        has_post_baseline_amendments = any(
            isinstance(it, Mapping) and it.get("from_baseline_diff") is True for it in am_obj
        )
    elif isinstance(am_obj, Mapping) and isinstance(am_obj.get("entries"), list):
        has_post_baseline_amendments = any(
            isinstance(it, Mapping) and it.get("from_baseline_diff") is True
            for it in am_obj["entries"]
        )
    if (saw_amended or has_post_baseline_amendments) and dual is None:
        errors.append(
            "registration is 'amended' or has post-baseline amendments but dual_display_result is missing"
        )
    if (
        clauses
        and all(cl["axes"]["assurance"]["value"] == "gated" for cl in clauses)
        and ("PROVISIONAL" in t0_segs or any(s.startswith("PROVISIONAL") for s in t1_segs))
    ):
        errors.append("badge must not contain PROVISIONAL when assurance is gated")
    if dual is not None:
        basis = dual.get("basis", "first_declared")
        has_reg_flags = {
            cl["axes"]["registration"].get("has_registered_declaration")
            for cl in clauses
            if "has_registered_declaration" in cl.get("axes", {}).get("registration", {})
        }
        if has_reg_flags == {True} and basis != "registered":
            errors.append(
                "dual_display_result.basis must be 'registered' when a registered declaration exists"
            )
        elif has_reg_flags == {False} and basis != "first_declared":
            errors.append(
                "dual_display_result.basis must be 'first_declared' when no registered declaration exists"
            )
        basis_label = "as registered" if basis == "registered" else "as first declared"
        if dual_display_is_superseded_not_rerun(dual):
            expected_dual = _render_dual_display(dual, report_body)
            if expected_dual and (expected_dual not in t0_segs or expected_dual not in t1_segs):
                errors.append(f"badge missing required dual-display segment {expected_dual!r}")
        else:
            seg = f"{basis_label}:"
            if not any(s.startswith(seg) for s in t0_segs) or not any(
                s.startswith(seg) for s in t1_segs
            ):
                errors.append(f"badge missing required dual-display segment {seg!r}")

    # Sanity check known tokens
    _ = PARITY_KINDS_ORDER, DATA_TIERS
    return errors


def lint_rendered_text(text: str, *, checks_pending: bool) -> list[str]:
    """Enforce WP30a renderer lints (§9.3.4):

    1. Generated text must never contain bare ``parity`` (not followed by a kind word,
       ``record``, or ``report``).
    2. ``PASSES`` or ``VALID`` must never appear without ``PROVISIONAL`` on the same line
       while checks are pending (``X`` non-empty).
    """
    issues: list[str] = []
    for match in _BARE_PARITY_RE.finditer(text):
        snippet = text[max(0, match.start() - 20) : min(len(text), match.end() + 20)].replace(
            "\n", " "
        )
        issues.append(f"bare 'parity' without kind word/'record'/'report' near {snippet!r}")

    if checks_pending:
        for lineno, line in enumerate(text.splitlines(), 1):
            pass_match = _PASSES_OR_VALID_RE.search(line)
            if pass_match is not None:
                prov_match = _PROVISIONAL_TOKEN_RE.search(line)
                if prov_match is None or prov_match.start() > pass_match.start():
                    issues.append(
                        f"line {lineno}: PASSES/VALID printed without PROVISIONAL while checks are pending"
                    )
    return issues
