"""Judgement records (spec 261123 §10.2, WP14).

A judgement holds the reason behind a parity choice: the choice, its rationale, the alternatives set
aside, the actor and ``wrong_if``. Records live in their own hash chain under ``<store>/judgements``,
written through the WP02 append API (:func:`bathos.parity.ledger.append_entry`). They do not go in the
declaration chain: a judgement entry there has no declaration sha256 and would be read as a declaration
version by the declaration index (spec §10.2, revision 11).

What a record proves. A stored record proves that its payload was appended at that position of the
judgement chain, and that an edit to any earlier entry (or a removed middle entry) is detectable by
:func:`verify_judgement_chain`. It does NOT prove who the actor was. The ids and names in ``actor``
are whatever the writer supplied. Independence between two actors is only as strong as a later
audit's resolution of ``dispatch_id`` against the real dispatch records; this module checks that the
two ids differ, not that they are true. A tail of the chain can be rewritten and is not caught
without an external anchor of the tail hash (see :mod:`bathos.parity.ledger`).

Rules apply at two points. Content rules (scaffold text, placeholders, the secret scan, the actor and
trace forms) run when a record is parsed for append. Reading a stored record checks its structure, its
entry hash and the required fields of its step, so a later tightening of the content rules does not make
an old chain unreadable. :func:`validate_recorded_judgement` is the check other packages call.

Known limits (stated, not defects of this module):

- An agent with a ``dispatch_id`` and the main session without one, in the same session, are different
  actors. That is the owner's rule as written (2026-11-30): only two agents with neither id are one session.
- The chain is read more than once per append and per validation. Cost grows with chain length; a
  follow-up will index it.
- ``declaration_sha256`` is empty on judgement entries. The integrity field is ``entry_hash``. The
  declaration index and blob readers (:func:`bathos.parity.ledger.check_index_against_scan`) have no
  kind filter and must not be pointed at the judgements directory.
- The chain lock is an ``flock`` on one host. Cross-host behaviour on network filesystems is untested.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa

from bathos import env_capture as _env
from bathos.errors import ParityRecordConfigError
from bathos.parity.ledger import (
    ChainVerdict,
    ParityLedgerEntry,
    ParityLedgerError,
    append_entry,
    entry_hash_of,
    read_entries,
    verify_chain,
)
from bathos.parity.schema import canonical_json
from bathos.telemetry import get_logger

JUDGEMENT_DIRNAME = "judgements"
KIND_JUDGEMENT = "judgement"

#: Closed list of ``step`` values (spec §10.2, revision 11). Any other value is refused.
JUDGEMENT_STEPS: tuple[str, ...] = (
    "choose_metric",
    "set_tolerance",
    "build_alias_map",
    "review_alias_map",
    "declare_knob",
    "waive_cell",
    "split_components",
    "choose_rng",
    "issue_clean_room",
    "amend",
    "select_authoritative_source",
    "resolve_discrepancy",
)
#: Steps that must name at least one alternative set aside.
CHOOSE_STEPS = frozenset({"choose_metric", "choose_rng"})
#: Steps whose record must carry at least one alternative on write and read (CHOOSE_STEPS + §3.14.3).
ALTERNATIVES_REQUIRED_STEPS = CHOOSE_STEPS | frozenset({"resolve_discrepancy"})
#: Steps whose record must carry a non-scaffold ``wrong_if``.
WRONG_IF_STEPS = frozenset({"choose_metric", "set_tolerance"})
AMEND_STEP = "amend"

#: Scaffold text that ``rationale`` and ``wrong_if`` may not equal (spec §10.2, revision 11).
#: ``bth judgement add`` prints these as the template. Compared after case folding, whitespace
#: collapsing and trailing-punctuation stripping.
SCAFFOLD_RATIONALE = "REQUIRED: say why this choice was made, in your own words."
SCAFFOLD_WRONG_IF = "REQUIRED: name an observation that would show this choice wrong."

_ID_RE = re.compile(r"^jdg_[0-9a-f]{16}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
#: Dispatch ids minted by the praxia dispatch header rule: ``dsp_`` plus 16 hex characters
#: (the user's agent-dispatch-header rule; spec §10.2 shows the form only as ``dsp_…``).
_DISPATCH_RE = re.compile(r"^dsp_[0-9a-f]{16}$")
_PLACEHOLDER_RE = re.compile(r"<[^>]*>")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_TRAILING_PUNCT = ".,;:!?"
_CHUNK = 1 << 20

_TOP_KEYS = frozenset(
    {
        "id",
        "step",
        "subject",
        "choice",
        "rationale",
        "alternatives",
        "wrong_if",
        "actor",
        "trace",
        "precedent",
        "supersedes",
        "created_at",
    }
)
#: Fields an amend judgement carries (spec §3.17.4): observed and evidence[] as observation ids,
#: why_original_wrong; alternatives is already a top-level field.
_AMEND_KEYS = frozenset({"observed", "evidence", "why_original_wrong"})
_AGENT_KEYS = frozenset({"kind", "name", "model", "session_id", "dispatch_id", "agent_id"})
_PERSON_KEYS = frozenset({"kind", "name"})
_TRACE_KEYS = frozenset({"transcript_archive_sha256", "transcript_source_path", "event_range", "excerpt_sha256"})
_PRECEDENT_KEYS = frozenset({"followed", "departure_reason"})


class JudgementError(RuntimeError):
    """Base class for judgement record failures."""


class JudgementInvalidError(JudgementError):
    """A judgement fails validation: missing or malformed field, unknown step, scaffold text, same actor."""


class JudgementSecretError(JudgementInvalidError):
    """A string field of a judgement matches a secret pattern; the record is refused, not redacted."""


class JudgementTranscriptError(JudgementError):
    """A transcript named for a judgement is missing, unreadable or not a regular file; nothing is recorded."""


class JudgementNotFoundError(JudgementError):
    """No judgement with the requested id is in the store's judgement chain."""


class JudgementConflictError(JudgementError):
    """A judgement id is already recorded, or a record is superseded twice; judgements are append-only."""


class JudgementAppendError(JudgementError):
    """The durable append to the judgement chain failed, or the chain could not be read; nothing was recorded."""


@dataclass(frozen=True)
class JudgementActor:
    """The actor of a judgement, in the two shapes of spec §10.2."""

    kind: str
    name: str
    model: str = ""
    session_id: str = ""
    dispatch_id: str = ""
    agent_id: str = ""

    def to_dict(self) -> dict[str, str]:
        if self.kind == "person":
            return {"kind": "person", "name": self.name}
        out = {"kind": "agent", "name": self.name}
        for key in ("model", "session_id", "dispatch_id", "agent_id"):
            value = getattr(self, key)
            if value:
                out[key] = value
        return out


@dataclass(frozen=True)
class JudgementRecord:
    """A judgement as stored. Build one with :func:`parse_judgement` (checked) or :func:`load_judgement` (read)."""

    id: str
    step: str
    subject: str
    choice: str
    rationale: str
    alternatives: tuple[dict[str, str], ...]
    wrong_if: str
    actor: JudgementActor
    trace: dict[str, Any]
    precedent: dict[str, Any]
    supersedes: str
    created_at: str
    amend: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "step": self.step,
            "subject": self.subject,
            "choice": self.choice,
            "rationale": self.rationale,
            "alternatives": [dict(a) for a in self.alternatives],
            "wrong_if": self.wrong_if,
            "actor": self.actor.to_dict(),
            "trace": dict(self.trace),
            "precedent": dict(self.precedent),
            "supersedes": self.supersedes,
            "created_at": self.created_at,
        }
        out.update(self.amend)
        return out


# ---------------------------------------------------------------------------
# Text and identity helpers
# ---------------------------------------------------------------------------


def _canon(text: str) -> str:
    """The one normalisation used for every comparison and scan: Unicode NFKC, format characters
    (category Cf, which covers zero-width and bidi marks) removed, whitespace collapsed."""
    kept = "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf")
    return " ".join(kept.split())


def _norm_text(text: str) -> str:
    """Canonical, case-folded, trailing-punctuation-stripped form (scaffold comparison)."""
    return _canon(text).casefold().rstrip(_TRAILING_PUNCT).rstrip()


def _norm_name(text: str) -> str:
    """Canonical, case-folded form of a person name."""
    return _canon(text).casefold()


def _clean(value: Any, where: str, *, allow_format: bool = False) -> str:
    """A stripped identity or name. Refuses non-strings, blanks, control characters and placeholders.

    Format characters (Cf) are refused unless *allow_format* is set (names: they are removed by
    :func:`_canon` before any comparison, so a name with a zero-width space still matches its plain form).
    """
    if not isinstance(value, str):
        raise JudgementInvalidError(f"{where} must be a string")
    text = value.strip()
    if not text:
        raise JudgementInvalidError(f"{where} must not be empty or whitespace")
    if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in text) or _CONTROL_RE.search(text):
        raise JudgementInvalidError(f"{where} contains a control character")
    if not allow_format and any(unicodedata.category(ch) == "Cf" for ch in text):
        raise JudgementInvalidError(f"{where} contains a format character (zero-width or bidi mark)")
    canon = _canon(text)
    if not canon:
        raise JudgementInvalidError(f"{where} must not be empty or whitespace")
    if _PLACEHOLDER_RE.search(canon) or canon.startswith("REQUIRED:"):
        raise JudgementInvalidError(f"{where} is an unedited placeholder")
    return text


def _key_labels(keys: Iterable[Any]) -> str:
    """Key names for an error message. A key that matches the secret pattern is printed as ``<redacted key>``."""
    labels: list[str] = []
    for key in keys:
        text = str(key)
        if _env._SECRET_VALUE_RE.search(text) or _env._SECRET_VALUE_RE.search(_canon(text)):
            labels.append("<redacted key>")
        else:
            labels.append(text)
    return ", ".join(sorted(labels))


def _s(body: Mapping[str, Any], key: str) -> str:
    """Structural read of an optional string field (type only, no content rules)."""
    value = body.get(key, "")
    if not isinstance(value, str):
        raise JudgementInvalidError(f"{key} must be a string")
    return value


# ---------------------------------------------------------------------------
# Actors
# ---------------------------------------------------------------------------


def parse_actor(raw: Any) -> JudgementActor:
    """Validate an actor table (content rules). An agent must carry ``dispatch_id`` or ``session_id``.

    Ids and names are stored stripped. A ``dispatch_id`` must match ``dsp_`` plus 16 hex characters.
    """
    if not isinstance(raw, Mapping):
        raise JudgementInvalidError("actor must be a table with kind and name")
    kind = raw.get("kind")
    if kind == "agent":
        allowed = _AGENT_KEYS
    elif kind == "person":
        allowed = _PERSON_KEYS
    else:
        raise JudgementInvalidError("actor.kind must be 'agent' or 'person'")
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise JudgementInvalidError(f"actor: unknown field(s): {_key_labels(unknown)}")
    name = _clean(raw.get("name"), "actor.name", allow_format=True)
    if kind == "person":
        return JudgementActor(kind="person", name=name)
    model = _clean(raw["model"], "actor.model") if "model" in raw else ""
    session_id = _clean(raw["session_id"], "actor.session_id") if "session_id" in raw else ""
    agent_id = _clean(raw["agent_id"], "actor.agent_id") if "agent_id" in raw else ""
    dispatch_id = ""
    if "dispatch_id" in raw:
        dispatch_id = _clean(raw["dispatch_id"], "actor.dispatch_id")
        if not _DISPATCH_RE.match(dispatch_id):
            raise JudgementInvalidError("actor.dispatch_id must be 'dsp_' followed by 16 lowercase hex digits")
    if not (session_id or dispatch_id):
        raise JudgementInvalidError(
            "an agent actor needs dispatch_id or session_id; without either it cannot be told apart"
        )
    return JudgementActor(
        kind="agent",
        name=name,
        model=model,
        session_id=session_id,
        dispatch_id=dispatch_id,
        agent_id=agent_id,
    )


def _validated_actor(actor: Any) -> JudgementActor:
    """Re-validate an actor given as a :class:`JudgementActor` or a mapping. Raises if it cannot be identified."""
    if isinstance(actor, JudgementActor):
        return parse_actor(actor.to_dict())
    if isinstance(actor, Mapping):
        return parse_actor(actor)
    raise JudgementInvalidError("the actor to compare with is required (not_actor)")


#: ``.bth.toml [parity] same_agent_rule`` values (owner decision 2026-12-23). ``session`` is the default.
SAME_AGENT_RULE_SESSION = "session"
SAME_AGENT_RULE_REQUIRE_DISPATCH = "require_dispatch_id"
SAME_AGENT_RULE_DISPATCH_ONLY = "dispatch_only"
SAME_AGENT_RULES = (
    SAME_AGENT_RULE_SESSION,
    SAME_AGENT_RULE_REQUIRE_DISPATCH,
    SAME_AGENT_RULE_DISPATCH_ONLY,
)
#: Values that accept as independent some pair the default does not.
LOOSER_SAME_AGENT_RULES = frozenset({SAME_AGENT_RULE_DISPATCH_ONLY})

_SAME_AGENT_RULE: ContextVar[str | None] = ContextVar("bathos_same_agent_rule", default=None)


@contextmanager
def same_agent_rule_scope(rule: str) -> Iterator[None]:
    """Use *rule* for every independence check made inside the block."""
    token = _SAME_AGENT_RULE.set(rule)
    try:
        yield
    finally:
        _SAME_AGENT_RULE.reset(token)


def unrecorded_rule(start_dir: Path) -> str:
    """The rule for a check whose outcome records no rule: the configured one, never a looser one.

    Only a grade records and shows the rule, so only a grade may apply one looser than the default.
    """
    from bathos.parity.record_config import load_same_agent_rule

    try:
        rule = load_same_agent_rule(start_dir)[0]
    except ParityRecordConfigError as exc:
        raise JudgementInvalidError(str(exc)) from exc
    return SAME_AGENT_RULE_SESSION if rule in LOOSER_SAME_AGENT_RULES else rule


def active_same_agent_rule() -> str:
    """The rule in force: the enclosing scope's, else :func:`unrecorded_rule` of the working directory."""
    scoped = _SAME_AGENT_RULE.get()
    return scoped if scoped is not None else unrecorded_rule(Path.cwd())


def independence_problem(a: JudgementActor, b: JudgementActor, rule: str | None = None) -> str | None:
    """Why *a* is not shown to be an actor other than *b*, or ``None`` when it is (debt 4441).

    Persons, two agents that both have a ``dispatch_id``, and two agents that both lack one keep
    :func:`same_actor`. When only one agent has a ``dispatch_id``, ``session`` (default) compares the
    sessions and needs both of them, ``dispatch_only`` counts the two as different, and
    ``require_dispatch_id`` refuses any agent pair with a missing ``dispatch_id``.
    """
    rule = rule or active_same_agent_rule()
    if a.kind != b.kind:
        return None
    if a.kind == "person":
        return f"both are the person {a.name!r}" if same_actor(a, b) else None
    a_dispatch, b_dispatch = a.dispatch_id.strip(), b.dispatch_id.strip()
    if a_dispatch and b_dispatch:
        return f"both have dispatch_id {a_dispatch!r}" if a_dispatch == b_dispatch else None
    if rule == SAME_AGENT_RULE_REQUIRE_DISPATCH:
        missing = " and ".join(repr(x.name) for x in (a, b) if not x.dispatch_id.strip())
        return f"same_agent_rule={rule!r} needs a dispatch_id and {missing} has none"
    a_session, b_session = a.session_id.strip(), b.session_id.strip()
    if not a_dispatch and not b_dispatch:
        return f"both have session_id {a_session!r}" if same_actor(a, b) else None
    if rule == SAME_AGENT_RULE_DISPATCH_ONLY:
        return None
    lacking = a if not a_dispatch else b
    if a_session and b_session:
        if a_session != b_session:
            return None
        return f"{lacking.name!r} has no dispatch_id and both have session_id {a_session!r}"
    unsessioned = " and ".join(repr(x.name) for x in (a, b) if not x.session_id.strip())
    return (
        f"the records cannot show that they differ: {lacking.name!r} has no dispatch_id and "
        f"{unsessioned} has no session_id"
    )


def same_actor(a: JudgementActor, b: JudgementActor) -> bool:
    """Whether the records name one actor (spec §10.2, owner decision 2026-11-30).

    "An actor other than" rules use :func:`independence_problem`, which is stricter.

    Two agents are the same when they share a non-empty ``dispatch_id`` (compared exactly, after
    stripping), or when neither has a ``dispatch_id`` and they share a ``session_id``. Two persons
    are the same when their names match after case folding and whitespace collapsing. An agent and
    a person are never the same. Call :func:`parse_actor` first when the actors come from outside.
    """
    if a.kind != b.kind:
        return False
    if a.kind == "person":
        return _norm_name(a.name) == _norm_name(b.name)
    a_dispatch, b_dispatch = a.dispatch_id.strip(), b.dispatch_id.strip()
    if a_dispatch and b_dispatch:
        return a_dispatch == b_dispatch
    if not a_dispatch and not b_dispatch:
        a_session, b_session = a.session_id.strip(), b.session_id.strip()
        return bool(a_session) and a_session == b_session
    return False


# ---------------------------------------------------------------------------
# Structure (read path) and content (append path)
# ---------------------------------------------------------------------------


def _unwrap(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if set(data) == {"judgement"} and isinstance(data["judgement"], Mapping):
        return data["judgement"]
    return data


def _structure(body: Mapping[str, Any]) -> JudgementRecord:
    """Build a record from a mapping, checking types only. No content rule runs here."""
    step = _s(body, "step")
    alts_raw = body.get("alternatives", [])
    if not isinstance(alts_raw, list) or not all(isinstance(a, Mapping) for a in alts_raw):
        raise JudgementInvalidError("alternatives must be a list of {option, why_set_aside} tables")
    alternatives = tuple(
        {"option": _s(a, "option"), "why_set_aside": _s(a, "why_set_aside")} for a in alts_raw
    )
    actor_raw = body.get("actor")
    if not isinstance(actor_raw, Mapping):
        raise JudgementInvalidError("actor must be a table with kind and name")
    actor = JudgementActor(
        kind=_s(actor_raw, "kind"),
        name=_s(actor_raw, "name"),
        model=_s(actor_raw, "model"),
        session_id=_s(actor_raw, "session_id"),
        dispatch_id=_s(actor_raw, "dispatch_id"),
        agent_id=_s(actor_raw, "agent_id"),
    )
    trace_raw = body.get("trace", {})
    if trace_raw is None:
        trace_raw = {}
    if not isinstance(trace_raw, Mapping):
        raise JudgementInvalidError("trace must be a table")
    pre_raw = body.get("precedent")
    if pre_raw is None:
        precedent: dict[str, Any] = {"followed": [], "departure_reason": ""}
    elif isinstance(pre_raw, Mapping):
        precedent = dict(pre_raw)
    else:
        raise JudgementInvalidError("precedent must be a table")
    amend = {k: body[k] for k in _AMEND_KEYS if k in body} if step == AMEND_STEP else {}
    return JudgementRecord(
        id=_s(body, "id"),
        step=step,
        subject=_s(body, "subject"),
        choice=_s(body, "choice"),
        rationale=_s(body, "rationale"),
        alternatives=alternatives,
        wrong_if=_s(body, "wrong_if"),
        actor=actor,
        trace=dict(trace_raw),
        precedent=precedent,
        supersedes=_s(body, "supersedes"),
        created_at=_s(body, "created_at"),
        amend=amend,
    )


def _check_trace(trace: Mapping[str, Any]) -> None:
    unknown = sorted(set(trace) - _TRACE_KEYS)
    if unknown:
        raise JudgementInvalidError(f"trace: unknown field(s): {_key_labels(unknown)}")
    if "transcript_archive_sha256" in trace:
        value = trace["transcript_archive_sha256"]
        if not isinstance(value, str) or not _SHA_RE.match(value):
            raise JudgementInvalidError("trace.transcript_archive_sha256 must be a lowercase sha256 hex digest")
        if not trace.get("transcript_source_path"):
            raise JudgementInvalidError(
                "trace.transcript_archive_sha256 names a transcript, but no transcript file was given; "
                "a transcript hash can only come from hashing its file (use --transcript or with_transcript)"
            )
    if "excerpt_sha256" in trace:
        value = trace["excerpt_sha256"]
        if not isinstance(value, str) or not _SHA_RE.match(value):
            raise JudgementInvalidError("trace.excerpt_sha256 must be a lowercase sha256 hex digest")
    if "event_range" in trace:
        rng = trace["event_range"]
        if (
            not isinstance(rng, list)
            or len(rng) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in rng)
        ):
            raise JudgementInvalidError("trace.event_range must be [start, end] non-negative integers")
    if "transcript_source_path" in trace:
        path = trace["transcript_source_path"]
        if not isinstance(path, str) or not path.strip():
            raise JudgementInvalidError("trace.transcript_source_path must be a non-empty string")
        if _display_path(path) != path:
            raise JudgementInvalidError(
                "trace.transcript_source_path is not in its collapsed form: the home directory must be ~, "
                "with no '.', '..' or doubled separators"
            )


def _check_precedent(precedent: Mapping[str, Any]) -> None:
    unknown = sorted(set(precedent) - _PRECEDENT_KEYS)
    if unknown:
        raise JudgementInvalidError(f"precedent: unknown field(s): {_key_labels(unknown)}")
    followed = precedent.get("followed", [])
    if not isinstance(followed, list) or not all(isinstance(x, str) for x in followed):
        raise JudgementInvalidError("precedent.followed must be a list of strings")
    if not isinstance(precedent.get("departure_reason", ""), str):
        raise JudgementInvalidError("precedent.departure_reason must be a string")


def _check_amend(rec: JudgementRecord) -> None:
    """Spec §3.17.4: observed and evidence[] are observation ids; evidence items name bears_on; why_original_wrong.

    The passage makes these confirmatory-mode requirements. §10.2 carries no mode field, so every
    amend record must carry them here; an exploratory amend is stricter than the spec requires.
    """
    a = rec.amend
    observed = a.get("observed")
    if not isinstance(observed, list) or not observed or not all(isinstance(x, str) and x.strip() for x in observed):
        raise JudgementInvalidError("amend requires observed: a non-empty list of bathos observation ids")
    evidence = a.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise JudgementInvalidError("amend requires evidence: a non-empty list of {observation_id, bears_on} items")
    for i, item in enumerate(evidence):
        if not isinstance(item, Mapping) or set(item) != {"observation_id", "bears_on"}:
            raise JudgementInvalidError(f"evidence[{i}] must be a table with exactly observation_id and bears_on")
        oid = item["observation_id"]
        if not isinstance(oid, str) or not oid.strip():
            raise JudgementInvalidError(f"evidence[{i}].observation_id must be a non-empty string")
        bears = item["bears_on"]
        if not isinstance(bears, list) or not bears or not all(isinstance(x, str) and x.strip() for x in bears):
            raise JudgementInvalidError(f"evidence[{i}].bears_on must name at least one entry it justifies")
    why = a.get("why_original_wrong")
    if not isinstance(why, str) or not why.strip():
        raise JudgementInvalidError("amend requires why_original_wrong")
    if not rec.alternatives:
        raise JudgementInvalidError("amend requires at least one alternative")


def _check_required_on_read(rec: JudgementRecord) -> None:
    """The structural requirements of the record's step, re-applied to a stored record before it is used.

    These are required fields and a usable actor, not the content rules: no scaffold, placeholder or
    secret check runs here, so tightening those rules later cannot make an old record unusable. A stored
    entry written without a field its step needs is refused, naming the field.
    """
    if rec.step not in JUDGEMENT_STEPS:
        raise JudgementInvalidError(f"stored judgement {rec.id} has an unknown step")
    for name, value in (("subject", rec.subject), ("choice", rec.choice), ("rationale", rec.rationale)):
        if not value.strip():
            raise JudgementInvalidError(f"stored judgement {rec.id} is missing required field {name}")
    if not rec.created_at.strip():
        raise JudgementInvalidError(f"stored judgement {rec.id} is missing required field created_at")
    if rec.step in WRONG_IF_STEPS and not rec.wrong_if.strip():
        raise JudgementInvalidError(f"stored judgement {rec.id} is missing required field wrong_if for step {rec.step}")
    if rec.step in ALTERNATIVES_REQUIRED_STEPS and not rec.alternatives:
        raise JudgementInvalidError(f"stored judgement {rec.id} is missing required field alternatives for step {rec.step}")
    for i, alt in enumerate(rec.alternatives):
        for key in ("option", "why_set_aside"):
            if not alt[key].strip():
                raise JudgementInvalidError(f"stored judgement {rec.id} is missing alternatives[{i}].{key}")
    if rec.step == AMEND_STEP:
        _check_amend(rec)
    if rec.actor.kind not in ("agent", "person"):
        raise JudgementInvalidError(f"stored judgement {rec.id} has an actor kind that is neither agent nor person")
    if not rec.actor.name.strip():
        raise JudgementInvalidError(f"stored judgement {rec.id} is missing required field actor.name")
    if rec.actor.kind == "agent" and not (rec.actor.session_id.strip() or rec.actor.dispatch_id.strip()):
        raise JudgementInvalidError(
            f"stored judgement {rec.id} has an agent actor with neither dispatch_id nor session_id"
        )


def _walk_strings(obj: Any, path: str = "") -> Iterator[tuple[str, str, bool]]:
    """Every string in the record as ``(where, text, is_key)``: values and mapping keys."""
    if isinstance(obj, str):
        yield path, obj, False
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            label = f"{path}.{key}" if path else str(key)
            yield f"{path or 'record'} key", str(key), True
            yield from _walk_strings(value, label)
    elif isinstance(obj, list | tuple):
        for i, value in enumerate(obj):
            yield from _walk_strings(value, f"{path}[{i}]")


def _secret_in(text: str) -> bool:
    """The shared secret pattern on the raw text and on its canonical form (format characters removed)."""
    return bool(_env._SECRET_VALUE_RE.search(text) or _env._SECRET_VALUE_RE.search(_canon(text)))


def _check_leaves(payload: Mapping[str, Any]) -> None:
    """Every string of the record: placeholders, scaffold markers and the shared secret scan.

    Keys are scanned as well as values. A key that matches is reported as ``<redacted key>``. The
    canonical JSON text is scanned last, so nothing that will be stored escapes the scan.
    """
    for where, text, is_key in _walk_strings(payload):
        if _secret_in(text):
            if is_key:
                raise JudgementSecretError("a record key matches a secret pattern (<redacted key>); the record is refused")
            raise JudgementSecretError(
                f"judgement field {where} matches a secret pattern; the record is refused, "
                "not redacted. Remove the credential and re-run"
            )
        if is_key:
            continue
        canon = _canon(text)
        if _PLACEHOLDER_RE.search(canon):
            raise JudgementInvalidError(f"{where} still holds an unedited placeholder")
        if canon.startswith("REQUIRED:"):
            raise JudgementInvalidError(f"{where} still holds scaffold text")
    stored = canonical_json(payload)
    readable = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if _secret_in(stored) or _secret_in(readable):
        raise JudgementSecretError("the canonical record text matches a secret pattern; the record is refused")


def _check_record(body: Mapping[str, Any], rec: JudgementRecord) -> None:
    """All content rules for an append. Never called on the read path."""
    allowed = _TOP_KEYS | (_AMEND_KEYS if rec.step == AMEND_STEP else frozenset())
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise JudgementInvalidError(f"unknown field(s): {_key_labels(unknown)}")
    if rec.step not in JUDGEMENT_STEPS:
        raise JudgementInvalidError(f"step must be one of {', '.join(JUDGEMENT_STEPS)}; got {rec.step!r}")
    if not _ID_RE.match(rec.id):
        raise JudgementInvalidError("id must be 'jdg_' followed by 16 lowercase hex digits")
    for name, value in (("subject", rec.subject), ("choice", rec.choice), ("rationale", rec.rationale)):
        if not value.strip():
            raise JudgementInvalidError(f"{name} is required and must be a non-empty string")
    if _norm_text(rec.rationale) == _norm_text(SCAFFOLD_RATIONALE):
        raise JudgementInvalidError("rationale is still the scaffold text; state the reason for this choice")
    if rec.step in WRONG_IF_STEPS and not rec.wrong_if.strip():
        raise JudgementInvalidError(f"step {rec.step} requires wrong_if (an observation that would show the choice wrong)")
    if rec.wrong_if.strip() and _norm_text(rec.wrong_if) == _norm_text(SCAFFOLD_WRONG_IF):
        raise JudgementInvalidError("wrong_if is still the scaffold text; name an observation that would show this wrong")
    raw_alts = body.get("alternatives", [])
    for i, alt in enumerate(raw_alts):
        extra = sorted(set(alt) - {"option", "why_set_aside"})
        if extra:
            raise JudgementInvalidError(f"alternatives[{i}]: unknown field(s): {_key_labels(extra)}")
    for i, alt in enumerate(rec.alternatives):
        for key in ("option", "why_set_aside"):
            if not alt[key].strip():
                raise JudgementInvalidError(f"alternatives[{i}].{key} is required")
    if rec.step in ALTERNATIVES_REQUIRED_STEPS and not rec.alternatives:
        raise JudgementInvalidError(f"step {rec.step} needs at least one alternative in alternatives")
    if not rec.created_at.strip():
        raise JudgementInvalidError("created_at is required and must be an ISO-8601 timestamp")
    try:
        datetime.fromisoformat(rec.created_at)
    except ValueError as exc:
        raise JudgementInvalidError("created_at must be an ISO-8601 timestamp") from exc
    if rec.supersedes and not _ID_RE.match(rec.supersedes):
        raise JudgementInvalidError("supersedes must be empty or a judgement id")
    parse_actor(body.get("actor"))
    _check_trace(rec.trace)
    _check_precedent(rec.precedent)
    if rec.step == AMEND_STEP:
        _check_amend(rec)
    _check_leaves(rec.to_dict())


def parse_judgement(data: Mapping[str, Any]) -> JudgementRecord:
    """Validate a judgement mapping (flat, or wrapped in a ``[judgement]`` table) with every content rule.

    Raises :class:`JudgementInvalidError` naming the first failing field, or
    :class:`JudgementSecretError` when a string field matches a secret pattern. Use this for input
    that is about to be recorded. Stored records are read with :func:`load_judgement`, which does not
    re-apply content rules.
    """
    body = _unwrap(data)
    rec = _structure(body)
    _check_record(body, rec)
    # Store the validated actor (ids and names stripped), not the raw table.
    return replace(rec, actor=parse_actor(body.get("actor")))


def validate_judgement_for_step(
    record: JudgementRecord | Mapping[str, Any],
    step: str,
    *,
    not_actor: JudgementActor | Mapping[str, Any],
) -> JudgementRecord:
    """Return *record* if it is a judgement for *step* by an actor other than *not_actor*.

    *not_actor* is required. Both actors are re-validated, so an actor that cannot be identified
    (no dispatch_id and no session_id, a placeholder, a blank) raises :class:`JudgementInvalidError`
    rather than comparing as "different". Raises when the step differs or the actors are the same
    (:func:`same_actor`). This does not check whether the record was superseded or is in the chain;
    use :func:`validate_recorded_judgement` for that.
    """
    rec = record if isinstance(record, JudgementRecord) else parse_judgement(record)
    _check_step(rec, step)
    mine = _validated_actor(rec.actor)
    other = _validated_actor(not_actor)
    why = independence_problem(mine, other)
    if why:
        raise JudgementInvalidError(
            f"judgement {rec.id} is by the same actor as the one it must differ from ({why})"
        )
    return rec


def validate_judgement_without_actor_check(
    record: JudgementRecord | Mapping[str, Any],
    step: str,
) -> JudgementRecord:
    """Return *record* if it is a judgement for *step*, with no independence check.

    Only for callers that have no other actor to compare with (for example listing records).
    Independence rules must use :func:`validate_judgement_for_step`.
    """
    rec = record if isinstance(record, JudgementRecord) else parse_judgement(record)
    _check_step(rec, step)
    return rec


def _check_step(rec: JudgementRecord, step: str) -> None:
    if step not in JUDGEMENT_STEPS:
        raise JudgementInvalidError(f"unknown step {step!r}")
    if rec.step != step:
        raise JudgementInvalidError(f"judgement {rec.id} is for step {rec.step}, not {step}")


# ---------------------------------------------------------------------------
# Transcripts: hash and source path only; nothing is copied
# ---------------------------------------------------------------------------


_SLASHES = re.compile(r"/{2,}")


def _lexical_abs(raw: str) -> str:
    """Absolute, lexically normalised path (``~`` expanded, ``.``/``..`` and doubled separators folded).

    Symlinks are NOT resolved: this is string arithmetic on the path the caller gave.
    """
    return _SLASHES.sub("/", os.path.normpath(os.path.abspath(os.path.expanduser(raw))))


def _home_root() -> str | None:
    """The lexically normalised home directory, or ``None`` when there is no usable home."""
    home = os.path.expanduser("~")
    if not home or home == "~":
        return None
    root = _SLASHES.sub("/", os.path.normpath(os.path.abspath(home))).rstrip("/")
    return root or None


def _under_home(raw: str) -> bool:
    root = _home_root()
    if root is None:
        return False
    absolute = _lexical_abs(raw)
    return absolute == root or absolute.startswith(root + "/")


def _display_path(path: str | os.PathLike[str]) -> str:
    """The path collapsed for storage: under the home directory it becomes ``~/...``.

    The test is lexical (see :func:`_lexical_abs`), so ``~/x/../y``, doubled separators and a relative
    path that points into home all collapse. A path outside home is returned as given. Symlinks are not
    resolved, and an expanded home path is never returned.
    """
    raw = os.fspath(path)
    if _under_home(raw):
        root = _home_root() or ""
        return "~" + _lexical_abs(raw)[len(root) :]
    return raw


def hash_transcript(path: Path | str) -> tuple[str, str]:
    """Return ``(sha256, display path)`` of a transcript file, streaming it in chunks.

    The display path is the path as given, with the home directory as ``~``; it is never resolved.
    Raises :class:`JudgementTranscriptError` when the path is missing, unreadable or not a regular file
    (a directory, a device or a FIFO). Nothing is copied or stored: the transcript stays in the
    owner's session logs (spec §10.2, owner decision 2026-11-30).
    """
    display = _display_path(os.fspath(path))
    target = os.path.expanduser(os.fspath(path))
    try:
        if not stat.S_ISREG(os.stat(target).st_mode):
            raise JudgementTranscriptError(f"transcript {display} is not a regular file")
        digest = hashlib.sha256()
        with open(target, "rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                digest.update(chunk)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__  # never str(exc): it can carry the expanded path
        raise JudgementTranscriptError(f"transcript {display} cannot be read: {reason}") from exc
    return digest.hexdigest(), display


def with_transcript(data: Mapping[str, Any], path: Path | str) -> dict[str, Any]:
    """Return a copy of a judgement mapping whose ``trace`` names the transcript by hash and path."""
    sha, display = hash_transcript(path)
    out = dict(data)
    body = dict(out["judgement"]) if set(out) == {"judgement"} else out
    trace = dict(body.get("trace") or {})
    trace["transcript_archive_sha256"] = sha
    trace["transcript_source_path"] = display
    body["trace"] = trace
    return {"judgement": body} if set(out) == {"judgement"} else body


def verify_transcript(record: JudgementRecord, path: Path | str) -> bool:
    """True when the transcript file at *path* has the sha256 the record names. Needs the file."""
    expected = record.trace.get("transcript_archive_sha256")
    if not expected:
        raise JudgementInvalidError(f"judgement {record.id} names no transcript")
    try:
        sha, _ = hash_transcript(path)
    except JudgementTranscriptError:
        return False
    return sha == expected


def judgement_template_text() -> str:
    """The template ``bth judgement add`` prints. Filling every placeholder yields a valid record.

    The scaffold ``rationale`` and ``wrong_if`` lines are refused until replaced, and the placeholders
    (``<...>``) are refused by the content rules, so an unedited template cannot be recorded.
    """
    return f'''# Judgement record (spec 261123 §10.2). Replace every placeholder; the scaffold text is refused.
[judgement]
id = "jdg_<16 hex digits>"
step = "choose_metric"   # {", ".join(JUDGEMENT_STEPS)}
subject = "record:<record id>/use:<use id>"
choice = "<the choice made>"
rationale = "{SCAFFOLD_RATIONALE}"
wrong_if = "{SCAFFOLD_WRONG_IF}"
created_at = "<ISO-8601 timestamp>"

# choose_metric and choose_rng need at least one alternative set aside.
[[judgement.alternatives]]
option = "<option not taken>"
why_set_aside = "<why it was not taken>"

[judgement.actor]
kind = "agent"            # or "person" (then only name)
name = "<actor name>"
model = "<model id>"
session_id = "<session id>"
dispatch_id = "<dispatch id>"   # an agent needs dispatch_id or session_id
'''


# ---------------------------------------------------------------------------
# The judgement chain
# ---------------------------------------------------------------------------


def judgement_root(store_root: Path | str) -> Path:
    """The judgement chain's root: ``<store>/judgements``. Its ledger is ``<root>/ledger``."""
    return Path(store_root) / JUDGEMENT_DIRNAME


@contextmanager
def _judgement_lock(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _record_from_entry(entry: ParityLedgerEntry) -> JudgementRecord:
    """Read one stored entry: its kind, its entry hash and its structure. No content rule runs here."""
    if entry.kind != KIND_JUDGEMENT:
        raise JudgementInvalidError(f"judgement chain entry {entry.entry_id} has kind {entry.kind!r}")
    if entry_hash_of(asdict(entry)) != entry.entry_hash:
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} does not match its entry hash")
    try:
        body = json.loads(entry.payload)
    except ValueError as exc:
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} payload is not JSON") from exc
    if not isinstance(body, Mapping):
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} payload is not an object")
    rec = _structure(body)
    if rec.id != entry.record_id:
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} holds id {rec.id}, not {entry.record_id}")
    return rec


def read_judgements(store_root: Path | str, *, up_to: str | None = None) -> list[JudgementRecord]:
    """Every judgement in the chain (up to *up_to* if given), in append order. Checks structure and entry hashes only."""
    return [_record_from_entry(e) for e in read_entries(judgement_root(store_root), up_to=up_to)]


def load_judgement(
    store_root: Path | str,
    judgement_id: str,
    *,
    up_to: str | None = None,
) -> JudgementRecord:
    """Return the judgement *judgement_id* from the store's judgement chain (structure and entry hash checked)."""
    if not _ID_RE.match(judgement_id):
        raise JudgementNotFoundError(f"{judgement_id!r} is not a judgement id")
    for entry in read_entries(judgement_root(store_root), up_to=up_to):
        if entry.record_id == judgement_id:
            return _record_from_entry(entry)
    raise JudgementNotFoundError(f"no judgement {judgement_id} in {judgement_root(store_root)}")


def verify_judgement_chain(store_root: Path | str, *, up_to: str | None = None) -> ChainVerdict:
    """Hash-chain check of the judgement chain (the same check as the parity ledger)."""
    return verify_chain(judgement_root(store_root), up_to=up_to)


def superseded_by(
    store_root: Path | str,
    judgement_id: str,
    *,
    up_to: str | None = None,
) -> str | None:
    """The id of the judgement that supersedes *judgement_id* (up to *up_to* if given), or ``None``."""
    for rec in read_judgements(store_root, up_to=up_to):
        if rec.supersedes == judgement_id:
            return rec.id
    return None


def validate_recorded_judgement(
    store_root: Path | str,
    judgement_id: str,
    step: str,
    *,
    not_actor: JudgementActor | Mapping[str, Any],
    allow_superseded: bool = False,
    up_to: str | None = None,
) -> JudgementRecord:
    """Load a recorded judgement and check it for *step* by an actor other than *not_actor*.

    Verifies the judgement chain (up to *up_to* when given) first and refuses a broken one. Refuses a
    judgement that a later record (up to *up_to*) supersedes unless *allow_superseded* is true (for reading
    history). This is the entry point other packages and the amend consumer should use;
    :func:`validate_judgement_for_step` is the pure check.
    """
    verdict = verify_judgement_chain(store_root, up_to=up_to)
    if not verdict.ok:
        raise JudgementInvalidError(f"judgement chain is broken at {verdict.first_broken}: {verdict.reason}")
    rec = load_judgement(store_root, judgement_id, up_to=up_to)
    _check_required_on_read(rec)
    newer = superseded_by(store_root, judgement_id, up_to=up_to)
    if newer is not None and not allow_superseded:
        raise JudgementInvalidError(
            f"judgement {judgement_id} is superseded by {newer}; pass allow_superseded=True to read history"
        )
    _check_step(rec, step)
    other = _validated_actor(not_actor)
    why = independence_problem(rec.actor, other)
    if why:
        raise JudgementInvalidError(
            f"judgement {rec.id} is by the same actor as the one it must differ from ({why})"
        )
    return rec


def validate_recorded_judgement_without_actor_check(
    store_root: Path | str,
    judgement_id: str,
    step: str,
    *,
    allow_superseded: bool = False,
    up_to: str | None = None,
) -> JudgementRecord:
    """Load a recorded judgement and check it for *step* without an actor-independence check.

    Used for steps such as ``select_authoritative_source`` that carry no ``not_actor`` constraint.
    """
    verdict = verify_judgement_chain(store_root, up_to=up_to)
    if not verdict.ok:
        raise JudgementInvalidError(f"judgement chain is broken at {verdict.first_broken}: {verdict.reason}")
    rec = load_judgement(store_root, judgement_id, up_to=up_to)
    _check_required_on_read(rec)
    newer = superseded_by(store_root, judgement_id, up_to=up_to)
    if newer is not None and not allow_superseded:
        raise JudgementInvalidError(
            f"judgement {judgement_id} is superseded by {newer}; pass allow_superseded=True to read history"
        )
    _check_step(rec, step)
    return rec


MirrorFn = Callable[[Mapping[str, Any]], None]
_log = get_logger("parity.judgement")


def mirror_fields(rec: JudgementRecord, entry_hash: str) -> dict[str, Any]:
    """What the telemetry mirror carries: ids, actor kind, model, session and the entry hash.

    Every value here already passed the content checks (the scan covers all string leaves). Free text
    (rationale, choice, wrong_if, alternatives) is never mirrored.
    """
    actor = rec.actor
    return {
        "judgement_id": rec.id,
        "step": rec.step,
        "actor_kind": actor.kind,
        "model": actor.model,
        "session_id": actor.session_id,
        "record_sha256": entry_hash,
    }


def telemetry_mirror(fields: Mapping[str, Any]) -> None:
    """Default mirror: bathos telemetry, which forwards to cisternal when the bridge is installed."""
    from bathos.telemetry import event

    event("judgement.recorded", **fields)


def _check_append(rec: JudgementRecord, existing: list[JudgementRecord]) -> None:
    if any(r.id == rec.id for r in existing):
        raise JudgementConflictError(f"judgement {rec.id} is already recorded; judgements are append-only")
    if not rec.supersedes:
        return
    target = next((r for r in existing if r.id == rec.supersedes), None)
    if target is None:
        raise JudgementInvalidError(f"supersedes names {rec.supersedes}, which is not recorded")
    if (target.step, target.subject) != (rec.step, rec.subject):
        raise JudgementInvalidError(
            f"supersedes must name a record with the same step and subject; {rec.supersedes} has "
            f"step {target.step} and subject {target.subject!r}"
        )
    prior = next((r.id for r in existing if r.supersedes == rec.supersedes), None)
    if prior is not None:
        raise JudgementConflictError(f"{rec.supersedes} is already superseded by {prior}; one record cannot be superseded twice")


def _recorded_after_failure(root: Path, rec: JudgementRecord, exc: Exception) -> ParityLedgerEntry:
    """``append_entry`` raised. If the entry is durably in the chain with the expected payload, the append
    succeeded and the exception came after the link (for example a telemetry event inside the ledger).
    Return that entry and log the failure. Otherwise raise :class:`JudgementAppendError`.

    The chain is re-read under the caller's lock. The payload comparison is against the canonical JSON of
    the record, the same bytes the ledger stores.
    """
    expected = canonical_json(rec.to_dict())
    try:
        found = [e for e in read_entries(root) if e.record_id == rec.id]
    except Exception as read_exc:  # noqa: BLE001 - reported as an append failure below
        raise JudgementAppendError(
            f"durable append of judgement {rec.id} failed and the chain cannot be re-read: {read_exc}"
        ) from exc
    if found and found[0].payload == expected and entry_hash_of(asdict(found[0])) == found[0].entry_hash:
        _log.warning(
            "judgement %s is durably recorded; the ledger raised after the write (%s)",
            rec.id,
            type(exc).__name__,
        )
        return found[0]
    raise JudgementAppendError(f"durable append of judgement {rec.id} failed: {exc}") from exc


def append_judgement(
    store_root: Path | str,
    record: JudgementRecord | Mapping[str, Any],
    *,
    mirror: MirrorFn | None = telemetry_mirror,
) -> JudgementRecord:
    """Durably record a judgement in the store's judgement chain and return it.

    The record passes every content rule first (:func:`parse_judgement`). Under the chain lock the
    chain is verified (a broken chain is refused, nothing is written), the id must be new, a
    ``supersedes`` id must name a recorded judgement with the same step and subject, and no record may
    be superseded twice. The append goes through the WP02 API (:func:`bathos.parity.ledger.append_entry`)
    with ``declaration_sha256`` set to ``""``: the entry's ``entry_hash`` is the integrity field here.

    Any failure to read the chain, take the lock or append (ledger, OS, value or Arrow errors) raises
    :class:`JudgementAppendError`; a judgement error (conflict, invalid record) raises as itself. The
    durable append is the record. *mirror* (telemetry by default; ``None`` disables it) runs only after
    a successful append, and a mirror that raises is logged without failing the call.
    """
    # A JudgementRecord built directly skips parsing, so it is re-checked here like any other input.
    rec = parse_judgement(record.to_dict() if isinstance(record, JudgementRecord) else record)
    root = judgement_root(store_root)
    try:
        with _judgement_lock(root):
            verdict = verify_chain(root)
            if not verdict.ok:
                raise JudgementAppendError(
                    f"refusing to append to a broken judgement chain at {verdict.first_broken}: {verdict.reason}"
                )
            try:
                existing = read_judgements(store_root)
            except (JudgementError, ParityLedgerError, OSError, ValueError, pa.ArrowException) as exc:
                raise JudgementAppendError(f"cannot read the judgement chain: {exc}") from exc
            _check_append(rec, existing)
            try:
                entry = append_entry(
                    root,
                    kind=KIND_JUDGEMENT,
                    record_id=rec.id,
                    declaration_sha256="",
                    pair_key="",
                    payload=rec.to_dict(),
                    supersedes="",
                )
            except Exception as exc:  # noqa: BLE001 - the ledger may have linked the entry before raising
                entry = _recorded_after_failure(root, rec, exc)
    except JudgementError:
        raise
    except (ParityLedgerError, OSError, ValueError, pa.ArrowException) as exc:
        raise JudgementAppendError(f"durable append of judgement {rec.id} failed: {exc}") from exc
    if mirror is not None:
        try:
            mirror(mirror_fields(rec, entry.entry_hash))
        except Exception:  # noqa: BLE001 - a mirror failure must never fail a durable record
            _log.warning("judgement %s is recorded; the telemetry mirror failed", rec.id, exc_info=True)
    return rec
