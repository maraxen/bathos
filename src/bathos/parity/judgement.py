"""Judgement records (spec 261123 §10.2, WP14).

A judgement holds the reason behind a parity choice: the choice, its rationale, the alternatives set
aside, the actor and ``wrong_if``. Records live in their own hash chain under ``<store>/judgements``,
written through the WP02 append API (:func:`bathos.parity.ledger.append_entry`). They do not go in the
declaration chain: a judgement entry there has no declaration sha256 and would be read as a declaration
version by the declaration index (spec §10.2, revision 11).

A record is append-only. Re-recording an id is refused, and an edit to a stored entry breaks the chain
(see :func:`bathos.parity.ledger.verify_chain`). A superseding judgement names the one it replaces in
``supersedes``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bathos.env_capture import _SECRET_VALUE_RE
from bathos.parity.ledger import (
    ChainVerdict,
    ParityLedgerError,
    append_entry,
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
)
#: Steps that must name at least one alternative set aside.
CHOOSE_STEPS = frozenset({"choose_metric", "choose_rng"})
#: Steps whose record must carry a non-scaffold ``wrong_if``.
WRONG_IF_STEPS = frozenset({"choose_metric", "set_tolerance"})
AMEND_STEP = "amend"

#: Scaffold text that ``rationale`` and ``wrong_if`` may not equal (spec §10.2, revision 11).
#: ``bth judgement add`` prints these as the template. Compared after stripping whitespace.
SCAFFOLD_RATIONALE = "REQUIRED: say why this choice was made, in your own words."
SCAFFOLD_WRONG_IF = "REQUIRED: name an observation that would show this choice wrong."

_ID_RE = re.compile(r"^jdg_[0-9a-f]{16}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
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
_AMEND_KEYS = frozenset({"derived_from_observation", "why_original_wrong", "observed", "evidence"})
_AGENT_KEYS = frozenset({"kind", "name", "model", "session_id", "dispatch_id", "agent_id"})
_PERSON_KEYS = frozenset({"kind", "name"})
_TRACE_KEYS = frozenset({"transcript_archive_sha256", "transcript_source_path", "event_range", "excerpt_sha256"})
_PRECEDENT_KEYS = frozenset({"followed", "departure_reason"})


class JudgementError(RuntimeError):
    """Base class for judgement record failures."""


class JudgementInvalidError(JudgementError):
    """A judgement fails validation: missing or malformed field, unknown step, scaffold text, same actor."""


class JudgementSecretError(JudgementInvalidError):
    """A free-text field of a judgement matches a secret pattern; the record is refused, not redacted."""


class JudgementTranscriptError(JudgementError):
    """A transcript named for a judgement is missing or unreadable; nothing is recorded."""


class JudgementNotFoundError(JudgementError):
    """No judgement with the requested id is in the store's judgement chain."""


class JudgementConflictError(JudgementError):
    """A judgement id is already recorded; judgements are append-only."""


class JudgementAppendError(JudgementError):
    """The durable append to the judgement chain failed; nothing was recorded."""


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
    """A validated judgement (spec §10.2). Construct through :func:`parse_judgement`."""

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
# Validation
# ---------------------------------------------------------------------------


_invalid = JudgementInvalidError  # local alias; the error-registry test reads a bound name as a local


def _nonempty_str(body: Mapping[str, Any], key: str, where: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{where}{key} is required and must be a non-empty string")
    return value


def _optional_str(body: Mapping[str, Any], key: str, where: str) -> str:
    value = body.get(key, "")
    if not isinstance(value, str):
        raise _invalid(f"{where}{key} must be a string")
    return value


def _check_keys(body: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise _invalid(f"{where}unknown field(s): {', '.join(unknown)}")


def _scan_free_text(fields: Iterable[tuple[str, str]]) -> None:
    """Refuse a record whose free text matches a secret pattern. Names the field, never the value."""
    for name, text in fields:
        if _SECRET_VALUE_RE.search(text):
            raise JudgementSecretError(
                f"judgement field {name} matches a secret pattern; the record is refused, "
                "not redacted. Remove the credential and re-run"
            )


def parse_actor(raw: Any) -> JudgementActor:
    """Validate an actor table. An agent must carry ``dispatch_id`` or ``session_id``."""
    if not isinstance(raw, Mapping):
        raise _invalid("actor must be a table with kind and name")
    kind = raw.get("kind")
    if kind == "agent":
        _check_keys(raw, _AGENT_KEYS, "actor: ")
    elif kind == "person":
        _check_keys(raw, _PERSON_KEYS, "actor: ")
    else:
        raise _invalid("actor.kind must be 'agent' or 'person'")
    name = _nonempty_str(raw, "name", "actor.")
    if kind == "person":
        return JudgementActor(kind="person", name=name)
    model = _optional_str(raw, "model", "actor.")
    session_id = _optional_str(raw, "session_id", "actor.")
    dispatch_id = _optional_str(raw, "dispatch_id", "actor.")
    agent_id = _optional_str(raw, "agent_id", "actor.")
    if not (session_id.strip() or dispatch_id.strip()):
        raise _invalid("an agent actor needs dispatch_id or session_id; without either it cannot be told apart")
    return JudgementActor(
        kind="agent",
        name=name,
        model=model,
        session_id=session_id,
        dispatch_id=dispatch_id,
        agent_id=agent_id,
    )


def same_actor(a: JudgementActor, b: JudgementActor) -> bool:
    """Actor identity for every "an actor other than" rule (spec §10.2, owner decision 2026-11-30).

    Two agents are the same when they share a non-empty ``dispatch_id``, or when neither has a
    ``dispatch_id`` and they share a ``session_id``. Two persons are the same when their names are
    equal. An agent and a person are never the same.
    """
    if a.kind != b.kind:
        return False
    if a.kind == "person":
        return a.name == b.name
    if a.dispatch_id and b.dispatch_id:
        return a.dispatch_id == b.dispatch_id
    if not a.dispatch_id and not b.dispatch_id:
        return bool(a.session_id) and a.session_id == b.session_id
    return False


def _parse_alternatives(raw: Any, step: str) -> tuple[dict[str, str], ...]:
    if not isinstance(raw, list):
        raise _invalid("alternatives must be a list of {option, why_set_aside} tables")
    out: list[dict[str, str]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise _invalid(f"alternatives[{i}] must be a table")
        _check_keys(item, frozenset({"option", "why_set_aside"}), f"alternatives[{i}]: ")
        option = _nonempty_str(item, "option", f"alternatives[{i}].")
        why = _nonempty_str(item, "why_set_aside", f"alternatives[{i}].")
        out.append({"option": option, "why_set_aside": why})
    if step in CHOOSE_STEPS and not out:
        raise _invalid(f"step {step} needs at least one alternative in alternatives")
    return tuple(out)


def _parse_trace(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _invalid("trace must be a table")
    _check_keys(raw, _TRACE_KEYS, "trace: ")
    out: dict[str, Any] = {}
    for key in ("transcript_archive_sha256", "excerpt_sha256"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, str) or not _SHA_RE.match(value):
                raise _invalid(f"trace.{key} must be a lowercase sha256 hex digest")
            out[key] = value
    if "transcript_source_path" in raw:
        out["transcript_source_path"] = _nonempty_str(raw, "transcript_source_path", "trace.")
    if "event_range" in raw:
        rng = raw["event_range"]
        if (
            not isinstance(rng, list)
            or len(rng) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in rng)
        ):
            raise _invalid("trace.event_range must be [start, end] non-negative integers")
        out["event_range"] = [rng[0], rng[1]]
    return out


def _parse_precedent(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"followed": [], "departure_reason": ""}
    if not isinstance(raw, Mapping):
        raise _invalid("precedent must be a table")
    _check_keys(raw, _PRECEDENT_KEYS, "precedent: ")
    followed = raw.get("followed", [])
    if not isinstance(followed, list) or not all(isinstance(x, str) for x in followed):
        raise _invalid("precedent.followed must be a list of strings")
    departure = _optional_str(raw, "departure_reason", "precedent.")
    return {"followed": list(followed), "departure_reason": departure}


def parse_judgement(data: Mapping[str, Any]) -> JudgementRecord:
    """Validate a judgement mapping (flat, or wrapped in a ``[judgement]`` table) and return it.

    Raises :class:`JudgementInvalidError` naming the first failing field, or
    :class:`JudgementSecretError` when a free-text field matches a secret pattern.
    """
    body: Mapping[str, Any] = data
    if set(data) == {"judgement"} and isinstance(data["judgement"], Mapping):
        body = data["judgement"]
    step = body.get("step")
    if not isinstance(step, str) or step not in JUDGEMENT_STEPS:
        raise _invalid(f"step must be one of {', '.join(JUDGEMENT_STEPS)}; got {step!r}")
    allowed = _TOP_KEYS | (_AMEND_KEYS if step == AMEND_STEP else frozenset())
    _check_keys(body, allowed, "")
    jid = _nonempty_str(body, "id", "")
    if not _ID_RE.match(jid):
        raise _invalid("id must be 'jdg_' followed by 16 lowercase hex digits")
    subject = _nonempty_str(body, "subject", "")
    choice = _nonempty_str(body, "choice", "")
    rationale = _nonempty_str(body, "rationale", "")
    if rationale.strip() == SCAFFOLD_RATIONALE:
        raise _invalid("rationale is still the scaffold text; state the reason for this choice")
    alternatives = _parse_alternatives(body.get("alternatives", []), step)
    wrong_if = _optional_str(body, "wrong_if", "")
    if step in WRONG_IF_STEPS and not wrong_if.strip():
        raise _invalid(f"step {step} requires wrong_if (an observation that would show the choice wrong)")
    if wrong_if.strip() == SCAFFOLD_WRONG_IF:
        raise _invalid("wrong_if is still the scaffold text; name an observation that would show this wrong")
    actor = parse_actor(body.get("actor"))
    trace = _parse_trace(body.get("trace"))
    precedent = _parse_precedent(body.get("precedent"))
    supersedes = _optional_str(body, "supersedes", "")
    if supersedes and not _ID_RE.match(supersedes):
        raise _invalid("supersedes must be empty or a judgement id")
    created_at = _nonempty_str(body, "created_at", "")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise _invalid("created_at must be an ISO-8601 timestamp") from exc

    amend: dict[str, Any] = {}
    if step == AMEND_STEP:
        obs = body.get("derived_from_observation")
        if not isinstance(obs, list) or not obs or not all(isinstance(x, str) and x.strip() for x in obs):
            raise _invalid("amend requires derived_from_observation: a non-empty list of observation ids")
        amend["derived_from_observation"] = list(obs)
        amend["why_original_wrong"] = _nonempty_str(body, "why_original_wrong", "")
        if "observed" in body:
            amend["observed"] = _optional_str(body, "observed", "")
        if "evidence" in body:
            ev = body["evidence"]
            if not isinstance(ev, list) or not all(isinstance(x, str) for x in ev):
                raise _invalid("evidence must be a list of strings")
            amend["evidence"] = list(ev)

    free_text: list[tuple[str, str]] = [
        ("subject", subject),
        ("choice", choice),
        ("rationale", rationale),
        ("wrong_if", wrong_if),
    ]
    for i, alt in enumerate(alternatives):
        free_text.append((f"alternatives[{i}].option", alt["option"]))
        free_text.append((f"alternatives[{i}].why_set_aside", alt["why_set_aside"]))
    for key, value in amend.items():
        if isinstance(value, str):
            free_text.append((key, value))
        elif isinstance(value, list):
            free_text.extend((key, x) for x in value)
    if "transcript_source_path" in trace:
        free_text.append(("trace.transcript_source_path", trace["transcript_source_path"]))
    _scan_free_text(free_text)

    return JudgementRecord(
        id=jid,
        step=step,
        subject=subject,
        choice=choice,
        rationale=rationale,
        alternatives=alternatives,
        wrong_if=wrong_if,
        actor=actor,
        trace=trace,
        precedent=precedent,
        supersedes=supersedes,
        created_at=created_at,
        amend=amend,
    )


def validate_judgement_for_step(
    record: JudgementRecord | Mapping[str, Any],
    step: str,
    *,
    not_actor: JudgementActor | Mapping[str, Any] | None = None,
) -> JudgementRecord:
    """Return *record* if it is a valid judgement for *step*, and by an actor other than *not_actor*.

    This is the check the amend consumer and G16/G23 use. Raises :class:`JudgementInvalidError` when
    the step differs or when the record's actor is the same actor as *not_actor* (see :func:`same_actor`).
    """
    rec = record if isinstance(record, JudgementRecord) else parse_judgement(record)
    if step not in JUDGEMENT_STEPS:
        raise _invalid(f"unknown step {step!r}")
    if rec.step != step:
        raise _invalid(f"judgement {rec.id} is for step {rec.step}, not {step}")
    if not_actor is not None:
        other = not_actor if isinstance(not_actor, JudgementActor) else parse_actor(not_actor)
        if same_actor(rec.actor, other):
            raise _invalid(f"judgement {rec.id} is by the same actor as the one it must differ from")
    return rec


# ---------------------------------------------------------------------------
# The judgement chain
# ---------------------------------------------------------------------------


def judgement_root(store_root: Path | str) -> Path:
    """The judgement chain's root: ``<store>/judgements``. Its ledger is ``<root>/ledger``."""
    return Path(store_root) / JUDGEMENT_DIRNAME


def _payload_sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def judgement_template_text() -> str:
    """The template ``bth judgement add`` prints. Filling every placeholder yields a valid record.

    The scaffold ``rationale`` and ``wrong_if`` lines are refused until replaced; the placeholder id
    fails the id pattern on purpose, so an unedited template cannot be recorded.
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


def hash_transcript(path: Path | str) -> tuple[str, str]:
    """Return ``(sha256, absolute source path)`` of a transcript file. Nothing is copied or stored.

    Raises :class:`JudgementTranscriptError` when the path is missing or cannot be read. The
    transcript stays in the owner's session logs (spec §10.2, owner decision 2026-11-30).
    """
    src = Path(path)
    try:
        data = src.read_bytes()
    except OSError as exc:
        raise JudgementTranscriptError(f"transcript {src} cannot be read: {exc}") from exc
    return hashlib.sha256(data).hexdigest(), str(src.resolve())


def with_transcript(data: Mapping[str, Any], path: Path | str) -> dict[str, Any]:
    """Return a copy of a judgement mapping whose ``trace`` names the transcript by hash and path."""
    sha, source = hash_transcript(path)
    out = dict(data)
    body = dict(out["judgement"]) if set(out) == {"judgement"} else out
    trace = dict(body.get("trace") or {})
    trace["transcript_archive_sha256"] = sha
    trace["transcript_source_path"] = source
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


def _record_from_entry(entry: Any) -> JudgementRecord:
    """Parse one stored entry and check it against its own digest and id. Validates on read."""
    if entry.kind != KIND_JUDGEMENT:
        raise JudgementInvalidError(f"judgement chain entry {entry.entry_id} has kind {entry.kind!r}")
    if _payload_sha256(entry.payload) != entry.declaration_sha256:
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} payload does not match its digest")
    rec = parse_judgement(json.loads(entry.payload))
    if rec.id != entry.record_id:
        raise JudgementInvalidError(f"judgement entry {entry.entry_id} holds id {rec.id}, not {entry.record_id}")
    return rec


def read_judgements(store_root: Path | str) -> list[JudgementRecord]:
    """Every judgement in the chain, in append order. Raises on any entry that fails validation."""
    return [_record_from_entry(e) for e in read_entries(judgement_root(store_root))]


def load_judgement(store_root: Path | str, judgement_id: str) -> JudgementRecord:
    """Return the judgement *judgement_id* from the store's judgement chain."""
    if not _ID_RE.match(judgement_id):
        raise JudgementNotFoundError(f"{judgement_id!r} is not a judgement id")
    for entry in read_entries(judgement_root(store_root)):
        if entry.record_id == judgement_id:
            return _record_from_entry(entry)
    raise JudgementNotFoundError(f"no judgement {judgement_id} in {judgement_root(store_root)}")


def verify_judgement_chain(store_root: Path | str) -> ChainVerdict:
    """Hash-chain check of the judgement chain (the same check as the parity ledger)."""
    return verify_chain(judgement_root(store_root))


@contextmanager
def _judgement_lock(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


MirrorFn = Callable[[Mapping[str, Any]], None]
_log = get_logger("parity.judgement")


def mirror_fields(rec: JudgementRecord, record_sha256: str) -> dict[str, Any]:
    """What the telemetry mirror carries: ids, actor kind, model, session and the record digest.

    Free text (rationale, choice, wrong_if, alternatives) is never mirrored.
    """
    actor = rec.actor
    return {
        "judgement_id": rec.id,
        "step": rec.step,
        "actor_kind": actor.kind,
        "model": actor.model,
        "session_id": actor.session_id,
        "record_sha256": record_sha256,
    }


def telemetry_mirror(fields: Mapping[str, Any]) -> None:
    """Default mirror: bathos telemetry, which forwards to cisternal when the bridge is installed."""
    from bathos.telemetry import event

    event("judgement.recorded", **fields)


def append_judgement(
    store_root: Path | str,
    record: JudgementRecord | Mapping[str, Any],
    *,
    mirror: MirrorFn | None = telemetry_mirror,
) -> JudgementRecord:
    """Durably record a judgement in the store's judgement chain and return it.

    The record is validated first. Its id must be new (judgements are append-only), and a
    ``supersedes`` id must already be recorded. The append goes through the WP02 API
    (:func:`bathos.parity.ledger.append_entry`); a failure there raises :class:`JudgementAppendError`
    and nothing is mirrored.

    The durable append comes first and is the record. *mirror* (telemetry by default; ``None``
    disables it) runs only after a successful append. A mirror that raises is logged and never
    fails the call, and never stands in for the ledger.
    """
    rec = record if isinstance(record, JudgementRecord) else parse_judgement(record)
    root = judgement_root(store_root)
    payload = canonical_json(rec.to_dict())
    digest = _payload_sha256(payload)
    with _judgement_lock(root):
        existing = read_entries(root)
        if any(e.record_id == rec.id for e in existing):
            raise JudgementConflictError(f"judgement {rec.id} is already recorded; judgements are append-only")
        if rec.supersedes and not any(e.record_id == rec.supersedes for e in existing):
            raise JudgementInvalidError(f"supersedes names {rec.supersedes}, which is not recorded")
        try:
            append_entry(
                root,
                kind=KIND_JUDGEMENT,
                record_id=rec.id,
                declaration_sha256=digest,
                pair_key="",
                payload=rec.to_dict(),
            )
        except (ParityLedgerError, OSError) as exc:
            raise JudgementAppendError(f"durable append of judgement {rec.id} failed: {exc}") from exc
    if mirror is not None:
        try:
            mirror(mirror_fields(rec, digest))
        except Exception:  # noqa: BLE001 - a mirror failure must never fail a durable record
            _log.warning("judgement %s is recorded; the telemetry mirror failed", rec.id, exc_info=True)
    return rec
