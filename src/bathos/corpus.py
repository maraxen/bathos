"""Rule-card corpus: machine-addressable methodological guidance shipped with bathos.

A *card* is one rule with an ID that other machinery can cite. That citability is the whole
point — prose in a handbook cannot be referenced by a lint advisory, recorded in a post-mortem
as `violated_cards`, or evaluated against a specific experiment. An ID can.

Cards live in `agent_assets/corpus/<domain>/<ID>_<slug>.md` as markdown with TOML frontmatter:

    +++
    id = "STAT-001"
    title = "Multiple comparisons inflate the false-positive rate"
    severity = "warning"
    applies_when = "n_outcome_branches > 2"
    source_check = "check_multiple_comparisons"
    tags = ["statistics", "outcomes"]
    see_also = ["STAT-002"]
    +++

    Markdown body: what the rule is, why it matters, what to do.

`applies_when` is an optional DuckDB scalar SQL fragment evaluated against a single row of
facts about a script and its sidecar (see `CONTEXT_COLUMNS`). It shares the evaluation
*mechanism* with `[outcomes].condition` — both go through
`sidecar.single_row_projection` — but NOT the columns: outcome conditions see a script's
`result` dict, while `applies_when` sees the context below.

Design note on failure: a malformed card, or one whose `applies_when` references an unknown
column, is **skipped and reported — never fatal**. One bad card must not make `bth ref
applicable` useless for every other script. Callers read `CorpusLoad.errors` to surface them.

Spec: `.praxia/docs/specs/260729_post-mortem-obligations-targeted-review-schema-and-a-shipped-rule-card-corpus.md`
"""

from __future__ import annotations

import importlib.resources
import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

import bathos
from bathos.index import catalog_readable, connect_read
from bathos.sidecar import single_row_projection

logger = logging.getLogger(__name__)

FRONTMATTER_DELIM = "+++"

#: Columns available to an `applies_when` fragment. Documented here because a card author
#: has no other way to know what they may reference — and because an unknown column makes a
#: card silently inapplicable rather than loudly wrong.
CONTEXT_COLUMNS: dict[str, str] = {
    "script_stem": "str  — script filename without extension",
    "script_dir": "str  — directory bucket, e.g. 'experiments', 'benchmarks', 'debug'",
    "sidecar_kind": "str  — 'experiment' | 'benchmark' | 'validation' | 'debug' | '' if none",
    "stage_name": "str  — declared stage, e.g. 'exploration', 'validation'; '' if unset",
    "has_sidecar": "bool — a <stem>.bth.toml exists next to the script",
    "n_outcome_branches": "int  — count of [outcomes.*] tables declared",
    "n_pass_branches": "int  — outcome branches that are neither residual nor marginal/error/unknown",
    "has_popper": "bool — a [popper] block is declared",
    "has_reproduction": "bool — [reproduction] declares reproduces_paper or reproduces_run",
    "has_controls": "bool — [controls].positive_outcome is declared (negative alone does NOT count)",
    "has_differential": "bool — a [differential] block is declared",
    "has_null_capable_outcome": "bool — a 'fail' label or any is_residual branch exists",
    "has_pass_branch": "bool — an outcome labelled exactly 'pass' exists",
    "declares_novel": "bool — [experiment].novel is true",
    "n_adversarial_checks": "int  — outcome branches carrying an adversarial_check",
    "n_threshold_sources": "int  — outcome branches carrying a source justification",
    "has_uncovered_aggregate": "bool — a worst-case aggregate gates a verdict with no [breakdown]/waive",
    "has_unit_of_independence_risk": "bool — sidecar mixes replica/seed pooling anti-patterns or omits independence unit",
    "has_source_batch_confound_risk": "bool — projection/classifier sidecar has unstratified or ungated source/batch/coverage confounds",
    "has_calibration_gate": "bool — a [calibration_gate] block is declared",
    "has_uncertain_calibration": "bool — dynamic range is marked uncertain or [calibration_gate].status is uncertain/unestablished",
    "has_borrowed_lit_threshold": "bool — an outcome or benchmark threshold cites source/basis starting with 'lit:'",
    "has_unprovenanced_lit_threshold": "bool — a numeric lit: threshold lacks threshold_convention or [result_schema_meta.<col>].convention on its referenced column(s)",
    "n_measure_provenance_cols": "int  — count of [result_schema_meta.<col>] tables declaring defining_source or convention",
    "has_estimand": "bool — an [estimand] block is declared",
    "n_unverified_assumptions": "int  — count of sidecar [[assumptions]] entries with status='unverified'",
    "has_intermediate_metric": "bool — [direction].metric_role is 'intermediate'",
    "has_headroom_anchor": "bool — [direction].headroom_run_id is non-empty",
    "has_ratchet": "bool — [ratchet] block is declared",
    "has_benchmark_bounds": "bool — benchmark sidecar declares [breakdown] bounds",
    "has_parity": "bool — script sidecar declares [parity] / [parity.regime] or literature_parity",
    "has_port_provenance": "bool — script sidecar declares [port_provenance]",
    "run_count": "int  — runs of this script in the catalog (0 when unavailable)",
    "campaign_run_count": "int  — runs in the script's campaign (0 when unavailable)",
}


class CorpusError(Exception):
    """Raised only for failures that make the corpus unusable as a whole."""


@dataclass(frozen=True)
class Card:
    """One rule card."""

    id: str
    title: str
    path: Path
    body: str
    severity: str = "info"
    applies_when: str | None = None
    source_check: str | None = None
    tags: tuple[str, ...] = ()
    see_also: tuple[str, ...] = ()

    @property
    def domain(self) -> str:
        """Directory bucket the card lives in (``stat``, ``design``, …)."""
        return self.path.parent.name


@dataclass
class CorpusLoad:
    """Result of loading the corpus: the cards that parsed, and why any did not."""

    cards: list[Card] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)

    def by_id(self) -> dict[str, Card]:
        return {c.id: c for c in self.cards}


def get_corpus_root() -> Path:
    """Locate ``agent_assets/corpus``.

    Mirrors :func:`bathos.export.get_skill_source_path` — repo layout first for editable
    installs, then packaged data. Kept deliberately parallel so there is one way to find
    shipped assets, not two.
    """
    package_dir = Path(bathos.__file__).parent
    candidate = package_dir.parent.parent / "agent_assets" / "corpus"
    if candidate.is_dir():
        return candidate
    try:
        ref = importlib.resources.files("bathos") / "agent_assets" / "corpus"
        with importlib.resources.as_file(ref) as p:
            if p.is_dir():
                return p
    except Exception as exc:
        logger.debug("Package resource lookup for agent_assets/corpus failed: %s", exc)
    raise CorpusError(
        "Could not locate agent_assets/corpus. Ensure bathos is installed in editable mode "
        "or that package data is complete."
    )


def parse_card(path: Path) -> Card:
    """Parse one card file. Raises ValueError with a path-anchored message on bad input."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith(FRONTMATTER_DELIM):
        raise ValueError(f"{path}: missing opening '{FRONTMATTER_DELIM}' frontmatter delimiter")

    rest = text[len(FRONTMATTER_DELIM) :]
    end = rest.find(f"\n{FRONTMATTER_DELIM}")
    if end == -1:
        raise ValueError(f"{path}: unterminated frontmatter (no closing '{FRONTMATTER_DELIM}')")

    raw_fm = rest[:end]
    body = rest[end + len(FRONTMATTER_DELIM) + 1 :].lstrip("\n")

    try:
        meta = tomllib.loads(raw_fm)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: malformed TOML frontmatter: {e}") from e

    for required in ("id", "title"):
        if not meta.get(required):
            raise ValueError(f"{path}: frontmatter is missing required key '{required}'")

    # The spec states severity "reuses IssueSeverity"; enforce that rather than leaving the
    # claim unbacked. Imported lazily to keep corpus.py free of a hard dependency on the
    # linter module. An unknown value raises, so load_corpus skips and reports the card —
    # consistent with the module's skip-and-report posture, not a new fatal path.
    from bathos.linter import IssueSeverity

    severity = str(meta.get("severity", IssueSeverity.INFO.value))
    valid = {s.value for s in IssueSeverity}
    if severity not in valid:
        raise ValueError(
            f"{path}: severity '{severity}' is not one of {sorted(valid)} (see IssueSeverity)"
        )

    return Card(
        id=str(meta["id"]),
        title=str(meta["title"]),
        path=path,
        body=body.rstrip() + "\n",
        severity=severity,
        applies_when=meta.get("applies_when") or None,
        source_check=meta.get("source_check") or None,
        tags=tuple(meta.get("tags", ())),
        see_also=tuple(meta.get("see_also", ())),
    )


def load_corpus(root: Path | None = None) -> CorpusLoad:
    """Load every card, collecting per-card failures instead of raising on the first one."""
    root = root or get_corpus_root()
    load = CorpusLoad()
    seen: dict[str, Path] = {}

    for path in sorted(root.rglob("*.md")):
        try:
            card = parse_card(path)
        except (ValueError, OSError) as e:
            # OSError too, not just ValueError: read_text can raise PermissionError,
            # IsADirectoryError, or FileNotFoundError (TOCTOU vs rglob). Letting those
            # escape would break the whole corpus for one unreadable file, contradicting
            # this module's stated skip-and-report guarantee. UnicodeDecodeError is already
            # covered — it subclasses ValueError.
            load.errors.append((path, str(e)))
            continue
        if card.id in seen:
            load.errors.append((path, f"duplicate card id '{card.id}' (also in {seen[card.id]})"))
            continue
        seen[card.id] = path
        load.cards.append(card)

    load.cards.sort(key=lambda c: c.id)
    return load


def get_card(card_id: str, root: Path | None = None) -> Card:
    """Fetch one card by exact id (case-insensitive)."""
    load = load_corpus(root)
    for card in load.cards:
        if card.id.lower() == card_id.lower():
            return card
    raise CorpusError(
        f"No card with id '{card_id}'. Known ids: {', '.join(c.id for c in load.cards)}"
    )


def search_cards(query: str, root: Path | None = None) -> list[Card]:
    """Case-insensitive substring search over id, title, tags and body."""
    load = load_corpus(root)
    q = query.lower().strip()
    if not q:
        return []
    hits = []
    for card in load.cards:
        haystack = " ".join([card.id, card.title, " ".join(card.tags), card.body]).lower()
        if q in haystack:
            hits.append(card)
    return hits


def evaluate_applies_when(fragment: str, context: dict) -> bool:
    """Evaluate one `applies_when` fragment against a context row.

    Raises ``duckdb.Error`` when the fragment is malformed or names an unknown column;
    :func:`applicable_cards` converts that into a skip so one bad card cannot break the run.
    """
    cols = single_row_projection(context)
    rows = duckdb.execute(f"SELECT ({fragment}) FROM (SELECT {cols})").fetchall()
    return bool(rows and rows[0][0])


def applicable_cards(
    context: dict, root: Path | None = None
) -> tuple[list[Card], list[tuple[Card, str]]]:
    """Return ``(fired, unevaluable)`` for the given context.

    A card with no ``applies_when`` never fires — it is reference material, reachable via
    ``show``/``search`` but not claimed to apply to any particular experiment. Silence from
    this function means "no card matched", which is why unevaluable cards are returned
    separately rather than being dropped: a card that *could not* be checked must not be
    indistinguishable from one that was checked and did not match.
    """
    load = load_corpus(root)
    fired: list[Card] = []
    unevaluable: list[tuple[Card, str]] = []

    for card in load.cards:
        if not card.applies_when:
            continue
        try:
            if evaluate_applies_when(card.applies_when, context):
                fired.append(card)
        except Exception as e:
            unevaluable.append((card, str(e).strip().splitlines()[0]))

    return fired, unevaluable


def _raw_toml_has_parity(obj: object) -> bool:
    """Return True if raw TOML declares ``[parity]`` / ``[parity.regime]`` or ``literature_parity``."""
    if isinstance(obj, dict):
        if "parity" in obj:
            return True
        return any(
            (isinstance(k, str) and "literature_parity" in k.lower())
            or _raw_toml_has_parity(v)
            for k, v in obj.items()
        )
    if isinstance(obj, list):
        return any(_raw_toml_has_parity(v) for v in obj)
    if isinstance(obj, str):
        return "literature_parity" in obj.lower()
    return False


def build_context(script: Path, catalog_dir: Path | None = None) -> dict:
    """Assemble the `applies_when` context row for a script.

    Every key in :data:`CONTEXT_COLUMNS` is always present — a card must never fail merely
    because a fact was unavailable. Catalog-derived counts fall back to 0 when the catalog
    cannot be read, which is why ``run_count``/``campaign_run_count`` are documented as
    "0 when unavailable" rather than as trustworthy zeroes.
    """
    from bathos.sidecar import SidecarError, find_sidecar, parse_sidecar, uncovered_aggregates

    script = Path(script)
    ctx: dict = {
        "script_stem": script.stem,
        "script_dir": script.parent.name,
        "sidecar_kind": "",
        "stage_name": "",
        "has_sidecar": False,
        "n_outcome_branches": 0,
        "n_pass_branches": 0,
        "has_popper": False,
        "has_reproduction": False,
        "has_controls": False,
        "has_differential": False,
        "has_null_capable_outcome": False,
        "has_pass_branch": False,
        "declares_novel": False,
        "n_adversarial_checks": 0,
        "n_threshold_sources": 0,
        "has_uncovered_aggregate": False,
        "has_unit_of_independence_risk": False,
        "has_source_batch_confound_risk": False,
        "has_calibration_gate": False,
        "has_uncertain_calibration": False,
        "has_borrowed_lit_threshold": False,
        "has_unprovenanced_lit_threshold": False,
        "n_measure_provenance_cols": 0,
        "has_estimand": False,
        "n_unverified_assumptions": 0,
        "has_intermediate_metric": False,
        "has_headroom_anchor": False,
        "has_ratchet": False,
        "has_benchmark_bounds": False,
        "has_parity": False,
        "has_port_provenance": False,
        "run_count": 0,
        "campaign_run_count": 0,
    }

    sidecar_path = None
    try:
        sidecar_path = find_sidecar(script)
    except Exception:
        sidecar_path = None

    if sidecar_path and Path(sidecar_path).exists():
        ctx["has_sidecar"] = True
        raw_toml: dict | None = None
        try:
            parsed_raw = tomllib.loads(Path(sidecar_path).read_text(encoding="utf-8"))
            if isinstance(parsed_raw, dict):
                raw_toml = parsed_raw
                ctx["has_parity"] = _raw_toml_has_parity(raw_toml)
                ctx["has_port_provenance"] = "port_provenance" in raw_toml
        except Exception:
            raw_toml = None

        try:
            sc = parse_sidecar(Path(sidecar_path))
        except (SidecarError, ValueError, OSError):
            return ctx
        ctx["sidecar_kind"] = getattr(getattr(sc, "kind", None), "value", "") or ""
        ctx["stage_name"] = getattr(sc, "stage_name", "") or ""
        outcomes = getattr(sc, "outcomes", {}) or {}
        ctx["n_outcome_branches"] = len(outcomes)
        ctx["n_pass_branches"] = sum(
            1
            for label, spec in outcomes.items()
            if not getattr(spec, "is_residual", False)
            and label not in ("marginal", "error", "unknown")
        )
        ctx["n_adversarial_checks"] = sum(
            1 for spec in outcomes.values() if getattr(spec, "adversarial_check", None)
        )
        ctx["n_threshold_sources"] = sum(
            1 for spec in outcomes.values() if getattr(spec, "source", "")
        )
        ctx["has_popper"] = getattr(sc, "popper_null_pass_rate", None) is not None

        # Reproduction/controls/differential live in nested blocks, NOT flat attributes. An
        # earlier version read `sc.reproduces_paper` / `sc.control_positive_outcome`, which do
        # not exist on Sidecar — getattr silently returned the default, so both flags were
        # False for every script and DSGN-001/DSGN-002 fired on everything. Mirrors the
        # canonical form in linter.py:210-212 and :281.
        repro = sc.reproduction
        ctx["has_reproduction"] = bool(
            repro is not None and (repro.reproduces_paper or repro.reproduces_run)
        )
        controls = sc.controls
        # Only the POSITIVE control satisfies the underlying check (linter.py:281); a negative
        # control alone must not suppress the card.
        ctx["has_controls"] = bool(controls is not None and controls.positive_outcome)
        ctx["has_differential"] = getattr(sc, "differential", None) is not None
        ctx["declares_novel"] = bool(getattr(sc, "novel", False))
        if getattr(sc, "port_provenance", None) is not None:
            ctx["has_port_provenance"] = True
        ctx["has_uncovered_aggregate"] = bool(uncovered_aggregates(sc))
        dir_blk = getattr(sc, "direction", None)
        if dir_blk is not None:
            ctx["has_intermediate_metric"] = getattr(dir_blk, "metric_role", "") == "intermediate"
            ctx["has_headroom_anchor"] = bool(getattr(dir_blk, "headroom_run_id", ""))
        ctx["has_ratchet"] = getattr(sc, "ratchet", None) is not None
        if ctx["sidecar_kind"] == "benchmark":
            from bathos.sidecar import expand_breakdown_aggregates

            expanded_aggs, _ = expand_breakdown_aggregates(sc)
            ctx["has_benchmark_bounds"] = any(
                getattr(agg, "bound", None) is not None for agg in expanded_aggs.values()
            )

        # A "null-capable" outcome could legitimately fire when the effect is genuinely
        # absent — a `fail` label or any residual catch-all. check_positive_control_missing
        # only fires for these, so the card must not either.
        ctx["has_null_capable_outcome"] = any(
            label == "fail" or getattr(spec, "is_residual", False)
            for label, spec in outcomes.items()
        )
        # check_adversarial_checks only inspects the `pass` branch.
        ctx["has_pass_branch"] = "pass" in outcomes

        # idea-004, #3096, #2677 context columns
        from bathos.sidecar import columns_referenced

        cg = getattr(sc, "calibration_gate", None)
        cal = getattr(sc, "calibrate", None)
        rsm = getattr(sc, "result_schema_meta", {}) or {}
        ctx["has_calibration_gate"] = cg is not None
        ctx["has_uncertain_calibration"] = bool(
            (cal is not None and getattr(cal, "dynamic_range_mode", "") == "uncertain")
            or (cg is not None and getattr(cg, "status", "") in ("uncertain", "unestablished"))
            or any(
                isinstance(m, dict) and m.get("calibration_uncertain") is True
                for m in rsm.values()
            )
        )
        ctx["n_measure_provenance_cols"] = sum(
            1
            for m in rsm.values()
            if isinstance(m, dict)
            and (str(m.get("defining_source", "") or "").strip() or str(m.get("convention", "") or "").strip())
        )
        ctx["has_estimand"] = getattr(sc, "estimand", None) is not None
        ctx["n_unverified_assumptions"] = sum(
            1 for a in (getattr(sc, "assumptions", ()) or ()) if getattr(a, "status", "") == "unverified"
        )

        num_lit_re = re.compile(
            r"(?<![A-Za-z0-9_])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
        )
        schema_keys = set((getattr(sc, "result_schema", {}) or {}).keys())
        has_lit = False
        has_unprov_lit = False
        for spec in outcomes.values():
            src = (getattr(spec, "source", "") or "").strip()
            if src.lower().startswith("lit:"):
                has_lit = True
                cond = getattr(spec, "condition", "") or ""
                if num_lit_re.search(cond):
                    t_conv = (getattr(spec, "threshold_convention", "") or "").strip()
                    ref_cols = columns_referenced(cond, schema_keys)
                    has_col_conv = any(
                        isinstance(rsm.get(c), dict)
                        and bool(str(rsm[c].get("convention", "") or "").strip())
                        for c in ref_cols
                    )
                    if not t_conv and not has_col_conv:
                        has_unprov_lit = True
        if getattr(getattr(sc, "kind", None), "value", "") == "benchmark" and (
            getattr(sc, "regression_threshold", 0.0) or 0.0
        ) > 0:
            basis = (getattr(sc, "regression_threshold_basis", "") or "").strip()
            if basis.lower().startswith("lit:"):
                has_lit = True
                metric = getattr(sc, "metric", "") or ""
                m_conv = (
                    str(rsm.get(metric, {}).get("convention", "") or "").strip()
                    if metric and isinstance(rsm.get(metric), dict)
                    else ""
                )
                r_conv = (getattr(sc, "regression_threshold_convention", "") or "").strip()
                if not r_conv and not m_conv:
                    has_unprov_lit = True
        ctx["has_borrowed_lit_threshold"] = has_lit
        ctx["has_unprovenanced_lit_threshold"] = has_unprov_lit

        # Pure TOML reads for STAT-007 (#3094) and STAT-008 (#3095)
        if raw_toml is not None:
            try:
                from bathos.linter import (
                    assess_source_batch_confound_sidecar,
                    assess_unit_of_independence_sidecar,
                )

                sp = Path(sidecar_path)
                ctx["has_unit_of_independence_risk"] = bool(
                    assess_unit_of_independence_sidecar(raw_toml, sp)
                )
                ctx["has_source_batch_confound_risk"] = bool(
                    assess_source_batch_confound_sidecar(raw_toml, sp)
                )
            except Exception as exc:
                logger.debug("Could not assess sidecar risk flags for %s: %s", sidecar_path, exc)

    if catalog_dir is not None:
        ctx.update(_catalog_counts(script, Path(catalog_dir)))

    return ctx


def _catalog_counts(script: Path, catalog_dir: Path) -> dict:
    """Best-effort run counts from the warm catalog.

    Failure is silent and returns zeroes *by design*: a missing or unreadable catalog is the
    normal case for a fresh project, and a card must not become unevaluable because of it.
    The cost is that a zero is ambiguous between "no runs" and "could not read", which is why
    CONTEXT_COLUMNS documents these as "0 when unavailable" rather than as counts.
    """
    if not catalog_readable(Path(catalog_dir)):
        return {}
    stem = script.stem
    # An empty stem would become LIKE '%%', which matches every run in the catalog. Returning
    # zeroes is the honest answer for "no identifiable script", not a count of everything.
    if not stem:
        return {}
    try:
        con = connect_read(Path(catalog_dir), read_only=True)
    except Exception:
        return {}
    try:
        # `_` and `%` are LIKE wildcards. Script stems are snake_case by this project's own
        # naming convention, so an unescaped `fit_model` also matched `fit-model`/`fitXmodel`
        # and silently inflated the count.
        pattern = "%" + stem.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        row = con.execute(
            "SELECT COUNT(*) FROM runs WHERE command LIKE ? ESCAPE '\\'", [pattern]
        ).fetchone()
        run_count = int(row[0]) if row else 0
        row = con.execute(
            "SELECT COUNT(*) FROM runs WHERE campaign_id IS NOT NULL AND campaign_id != '' "
            "AND campaign_id IN (SELECT campaign_id FROM runs WHERE command LIKE ? ESCAPE '\\')",
            [pattern],
        ).fetchone()
        campaign_run_count = int(row[0]) if row else 0
        return {"run_count": run_count, "campaign_run_count": campaign_run_count}
    except Exception:
        return {}
    finally:
        con.close()


def slugify(text: str) -> str:
    """Lowercase-hyphen slug, for card filenames."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
