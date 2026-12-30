"""Calls that raised, as ``compared_call`` recorded them.

With ``rejects_with`` declared, only a listed exception or exit status is a rejection. In cell
evidence a call that raised never disappears: unless it is an agreed rejection, the cell fails and
the result names the exception and the input.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.schema import is_sha256_hex

_NAMES = {"ours": "port", "reference": "reference"}
_OTHER = {"ours": "reference", "reference": "ours"}


def listed_rejections(use: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(str(e) for e in (use.get("rejects_with") or ()))


def is_listed_rejection(call: Mapping[str, Any], listed: frozenset[str]) -> bool:
    """Whether *listed* names the call's exception (in full or by class name) or its exit status."""
    name = str(call.get("exception") or call.get("exception_type") or "")
    exit_raw = call.get("exit_status")
    exit_str = "" if exit_raw is None else str(exit_raw)
    return (
        name in listed
        or name.split(".")[-1] in listed
        or bool(exit_str)
        and (exit_str in listed or f"exit_status={exit_str}" in listed)
    )


def exception_label(call: Mapping[str, Any]) -> str:
    name = str(call.get("exception") or call.get("exception_type") or "").split(".")[-1]
    return name or f"exit status {call.get('exit_status')}"


def _raised(manifest: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], set[tuple[str, str]]]:
    """The raised calls of *manifest*, and the (side, input) pairs that have a returned call."""
    calls = [c for c in (manifest.get("compared_calls") or []) if isinstance(c, Mapping)]
    returned = {
        (str(c.get("side", "")), str(c.get("input_sha256", "")))
        for c in calls
        if c.get("outcome") == "returned"
    }
    raised = [c for c in calls if c.get("outcome") == "raised" and c.get("side") in _NAMES]
    return raised, returned


def unagreed_raises(
    manifest: Mapping[str, Any], use: Mapping[str, Any], *, sealed: bool
) -> list[dict[str, str]]:
    """One item per recorded raise that no rejection accounts for.

    A manifest with a ``per_input`` table states each input's rejection there. Any other agrees on one
    only when both sides raised a listed exception on the same input and neither returned on it.
    """
    listed = listed_rejections(use)
    raised, returned = _raised(manifest)
    listed_at = {
        (str(c.get("side")), str(c.get("input_sha256", "")))
        for c in raised
        if is_listed_rejection(c, listed)
    }
    entries = manifest.get("per_input")
    out: list[dict[str, str]] = []
    for c in raised:
        side, sha = str(c.get("side")), str(c.get("input_sha256", ""))
        other = _OTHER[side]
        if isinstance(entries, Mapping):
            entry = entries.get(sha)
            status = entry.get(side) if isinstance(entry, Mapping) else None
            if (
                isinstance(status, Mapping)
                and status.get("status") == "rejected"
                and is_listed_rejection(c, listed)
            ):
                continue
        elif (
            not sealed
            and is_sha256_hex(sha)
            and {(side, sha), (other, sha)} <= listed_at
            and not {(side, sha), (other, sha)} & returned
        ):
            continue
        stated = entries.get(sha) if isinstance(entries, Mapping) else None
        own = stated.get(side) if isinstance(stated, Mapping) else None
        if not listed and isinstance(own, Mapping) and own.get("status") == "rejected":
            answer = _declare_how(exception_label(c))
        elif not is_sha256_hex(sha):
            answer = "its input has no digest, so it cannot be matched to a call on the other side"
        elif (other, sha) in returned:
            answer = f"the {_NAMES[other]} returned a result"
        elif (side, sha) in returned:
            answer = f"the {_NAMES[side]} also returned a result on it"
        elif sealed:
            answer = "a sealed reference cannot show a refusal, so this is not an agreed rejection"
        elif any(str(d.get("side")) == other and d.get("input_sha256") == sha for d in raised):
            answer = (
                f"the {_NAMES[other]} raised too, and that is not a listed rejection on both sides"
            )
        else:
            answer = f"no {_NAMES[other]} call is recorded for this input"
        out.append(
            {
                "side": side,
                "exception": exception_label(c),
                "input": sha[:12] if is_sha256_hex(sha) else "an unrecorded input",
                "answer": answer,
            }
        )
    return out


def _declare_how(exception: str) -> str:
    return (
        "no `rejects_with` is declared for this use, so it counts as a crash, not a refusal; if "
        f"the refusal is intended, list {exception} in the use's `rejects_with` in a declaration "
        "made before any result is recorded, then record the results"
    )


def unlisted_status_details(
    manifests: Sequence[Mapping[str, Any]], use: Mapping[str, Any]
) -> list[str]:
    """For a use without ``rejects_with``: inputs stored as rejected with no recorded raise
    (:func:`unagreed_raises` names the ones that have one)."""
    if listed_rejections(use):
        return []
    found: dict[tuple[str, str], list[str]] = {}
    for m in manifests:
        entries = m.get("per_input")
        if not isinstance(entries, Mapping):
            continue
        raised, _ = _raised(m)
        seen = {(str(c.get("side")), str(c.get("input_sha256", ""))) for c in raised}
        for sha, entry in entries.items():
            for side in _NAMES:
                own = entry.get(side) if isinstance(entry, Mapping) else None
                if not isinstance(own, Mapping) or own.get("status") != "rejected":
                    continue
                if (side, str(sha)) in seen:
                    continue
                said = str(own.get("refusal_code") or own.get("reason") or "").strip()
                name = said.split(":", 1)[0].split("(", 1)[0].strip()
                found.setdefault((side, name), []).append(str(sha)[:12])
    out = []
    for (side, name), inputs in sorted(found.items()):
        named = name or "the exception (the record names none)"
        more = f" (and {len(inputs) - 1} more)" if len(inputs) > 1 else ""
        out.append(
            f"the {_NAMES[side]} is stored as rejected on input {inputs[0]}{more}; "
            f"{_declare_how(named)}"
        )
    return out


def agreed_only_details(manifest: Mapping[str, Any]) -> list[str]:
    """For a manifest whose only calls are rejections both sides agree on: it cannot pass.

    Call this only when :func:`unagreed_raises` found nothing.
    """
    raised, returned = _raised(manifest)
    if returned or not raised or isinstance(manifest.get("per_input"), Mapping):
        return []
    sha = str(raised[0].get("input_sha256", ""))
    names = ", ".join(sorted({exception_label(c) for c in raised}))
    return [
        f"both sides refused input {sha[:12]} with {names}; no output was compared in this cell"
    ]


def shown_detail(detail: object) -> str:
    """A stored detail as it is printed. The stored text is compared on verify and stays."""
    return str(detail).replace(
        "on input an unrecorded input", "on an input that was not recorded"
    )


def raise_details(items: Sequence[Mapping[str, str]]) -> list[str]:
    """One sentence per side, exception and answer, naming the first input."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for item in items:
        key = (item["side"], item["exception"], item["answer"])
        groups.setdefault(key, []).append(item["input"])
    out = []
    for (side, exc, answer), inputs in sorted(groups.items()):
        more = f" (and {len(inputs) - 1} more)" if len(inputs) > 1 else ""
        out.append(f"the {_NAMES[side]} raised {exc} on input {inputs[0]}{more}; {answer}")
    return out


def refusal_details(
    manifests: Sequence[Mapping[str, Any]], per_input_results: Mapping[str, Any]
) -> list[str]:
    """For a per-input cell: how many inputs one side refused that the other answered."""
    out = []
    for side, other in _OTHER.items():
        refused: dict[str, set[str]] = {}
        in_scope = 0
        for sha, row in per_input_results.items():
            status = row.get("status") if isinstance(row, Mapping) else None
            if status not in ("rejection_mismatch", "in_scope_refused"):
                continue
            for m in manifests:
                entry = (m.get("per_input") or {}).get(sha)
                if not isinstance(entry, Mapping):
                    continue
                states = {s: (entry.get(s) or {}).get("status") for s in _OTHER}
                if states[side] != "rejected" or states[other] != "accepted":
                    continue
                names = refused.setdefault(sha, set())
                raised, _ = _raised(m)
                names.update(
                    exception_label(c)
                    for c in raised
                    if c.get("side") == side and c.get("input_sha256") == sha
                )
            in_scope += sha in refused and status == "in_scope_refused"
        if not refused:
            continue
        names = sorted({n for found in refused.values() for n in found})
        text = (
            f"the {_NAMES[side]} refused {len(refused)} of {len(per_input_results)} inputs "
            f"that the {_NAMES[other]} answered: {', '.join(names) or 'no exception recorded'}"
        )
        if in_scope:
            text += f" ({in_scope} reported as in-scope refusals, not counted as failing)"
        out.append(text)
    return out


def port_refused_inputs(
    manifests: Sequence[Mapping[str, Any]], per_input_results: Mapping[str, Any]
) -> list[str] | None:
    """Inputs the port refused and the reference answered; ``None`` when no input was mismatched."""
    mismatched = [
        str(sha)
        for sha, row in per_input_results.items()
        if isinstance(row, Mapping)
        and row.get("status") in ("rejection_mismatch", "in_scope_refused")
    ]
    if not mismatched:
        return None
    refused = []
    for sha in mismatched:
        for m in manifests:
            entry = (m.get("per_input") or {}).get(sha)
            if not isinstance(entry, Mapping):
                continue
            if (entry.get("ours") or {}).get("status") == "rejected" and (
                entry.get("reference") or {}
            ).get("status") == "accepted":
                refused.append(sha)
                break
    return sorted(refused)
