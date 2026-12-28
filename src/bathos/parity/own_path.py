"""Whether the call recorded as the port's ran the port's own code (G24).

Judged only from stored evidence: the origin of the recorded function and the code that ran inside
the call, both measured by ``compared_call`` (:mod:`bathos.parity.code_origin`), and the
``g24_dispatch`` witness. Code counts as the reference's by commit, repository or installed package,
never by a similar name. What cannot be told is "not shown", which is disclosed and not a failure
except where :func:`not_shown_blocks` says so.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bathos.parity.code_origin import normalised_dist, repo_sha256

#: Stored in ``grade_inputs``. A result without it was graded before the port's calls were judged.
OWN_PATH_RULE = "own_path/1"

SHOWN = "shown"
DECLARED = "declared"
NOT_SHOWN = "not_shown"
REFERENCE = "reference"
#: The reference compared with itself on purpose, ``[parity] control = true``.
CONTROL = "control"
NOT_APPLICABLE = "not_applicable"

#: Kinds whose reference is code that the port could have called.
_CODE_KINDS = frozenset(
    {
        "upstream_live",
        "sealed_dump",
        "own_prior_version",
        "reference_implementation",
        "chained_record",
    }
)
PARITY_RUN_ADAPTER = "bathos-parity-runner"
#: What ``parity ingest`` wrote up to 0.24.1rc1 for every parity-run cell, measured by nobody.
_UNMEASURED_INGEST_WITNESS = {
    "dispatch_count": 1,
    "delegated_to_reference": False,
    "reference_calls_during_ours": 0,
    "passed": True,
}
_MEASURE = (
    'Record the port\'s call with compared_call(side="ours") of this version, as '
    "cc.call(<port function>, ...), and run the cell again: it measures which code ran."
)
_MAX_NAMED = 3


def not_shown_blocks(ref_kind: str, manifest: Mapping[str, Any]) -> bool:
    """Whether a cell fails when nothing shows that the port ran its own code.

    The one place that decides this. Return ``ref_kind in _CODE_KINDS`` to block for every kind, or
    ``False`` to only disclose. parity-run cannot look inside the programs it starts, so its cells
    are disclosed and not blocked. Once released, a change here needs a new OWN_PATH_RULE, and a
    named refusal for results graded under the old one.
    """
    return ref_kind == "reference_implementation" and not _from_parity_run(manifest)


@dataclass(frozen=True)
class OwnPath:
    status: str
    detail: str = ""


def _from_parity_run(manifest: Mapping[str, Any]) -> bool:
    adapter = manifest.get("adapter")
    return isinstance(adapter, Mapping) and adapter.get("name") == PARITY_RUN_ADAPTER


def g24_witness(manifest: Mapping[str, Any]) -> Any:
    """The stored ``g24_dispatch`` witness, or None when there is none that states anything."""
    witnesses = manifest.get("witnesses")
    witness = witnesses.get("g24_dispatch") if isinstance(witnesses, Mapping) else None
    if _from_parity_run(manifest) and witness == _UNMEASURED_INGEST_WITNESS:
        return None
    return witness


def _is_counter(witness: Any) -> bool:
    """Whether an adapter's dispatch counter wrote *witness* (``torch_adapter``)."""
    return (
        isinstance(witness, Mapping)
        and witness.get("schema_version") == "g24_dispatch.v1"
        and witness.get("kind") == "dispatch_counter"
    )


class _Sides:
    """What the declaration and the run say about the two sides' code."""

    def __init__(
        self,
        declaration: Mapping[str, Any],
        reference: Mapping[str, Any],
        ref_repo: str,
        run_commit: str,
    ) -> None:
        identity = reference.get("identity")
        ident: Mapping[str, Any] = identity if isinstance(identity, Mapping) else {}
        self.commits = {
            str(ident[k]).strip().lower() for k in ("commit", "upstream_commit") if ident.get(k)
        }
        self.repo = repo_sha256(ident.get("repo")) or repo_sha256(ref_repo)
        self.package = normalised_dist(ident.get("package"))
        self.version = str(ident.get("version") or "").strip()
        self.entrypoint = str(ident.get("entrypoint") or "").strip().replace(":", ".")
        self.entry_sha = str(ident.get("executable_sha256") or "").strip().lower()
        impl = declaration.get("implementation")
        impl = impl if isinstance(impl, Mapping) else {}
        self.impl_repo = repo_sha256(impl.get("repo"))
        self.impl_paths = tuple(str(p).strip("/") for p in impl.get("paths") or ())
        self.run_commit = run_commit.strip().lower()

    def place(self, origin: Mapping[str, Any], name: str, path: str) -> tuple[str, str]:
        """``(whose, what)``: ``reference``, ``port``, ``other`` or ``unclear``, and the origin in words."""
        name = name.replace(":", ".")
        kind = origin.get("kind")
        commit = str(origin.get("commit") or "").lower()
        if kind == "package":
            what = f"package {origin.get('name')} {origin.get('version')}"
            urls = set(origin.get("repo_sha256s") or ())
            same_name = bool(self.package) and normalised_dist(origin.get("name")) == self.package
            if commit and commit in self.commits:
                return REFERENCE, what
            if same_name and self.version == origin.get("version"):
                return REFERENCE, what
            if same_name:
                return "unclear", f"{what}, another version of the reference package"
            if self.impl_repo in urls:
                return "port", what
            if self.repo in urls:
                return "unclear", f"{what}, which names the reference's repository"
            if self.package or (self.repo and urls):
                return "other", what
            return "unclear", f"{what}, which cannot be compared with the declared reference"
        if kind != "repository":
            return "unclear", "from no repository or installed package"
        what = f"commit {commit[:12]}"
        remote = origin.get("remote_sha256")
        at_reference = commit in self.commits
        ours = commit == self.run_commit or (remote is not None and remote == self.impl_repo)
        if not at_reference and (self.repo is None or remote != self.repo):
            if ours:
                return "port", what
            if remote and self.repo:
                return "other", what
            return "unclear", f"{what}, neither the run's commit nor the reference's"
        if not ours and (self.repo is None or self.repo != self.impl_repo):
            return REFERENCE, f"{what} of the reference's repository"
        # The port and the reference share a repository.
        if not at_reference:
            return "port", what
        if self.entrypoint and name == self.entrypoint:
            return REFERENCE, f"the declared reference entrypoint, {what}"
        if any(path == p or path.startswith(p + "/") for p in self.impl_paths):
            return "port", what
        return "unclear", (
            f"{what}, which holds both the port and the reference; [implementation] paths does not "
            "name this file"
        )


def _functions(call: Mapping[str, Any]) -> Iterator[tuple[Mapping[str, Any], str, str]]:
    """``(origin, function, path)`` of all code that *call* is recorded to have run."""
    run = call.get("code_run")
    for source in (run.get("sources") if isinstance(run, Mapping) else None) or ():
        if isinstance(source, Mapping):
            for fn in source.get("functions") or ():
                if isinstance(fn, Mapping):
                    yield source, str(fn.get("name") or ""), str(fn.get("path") or "")


def _named(items: Iterable[str]) -> str:
    unique = list(dict.fromkeys(items))
    more = f" and {len(unique) - _MAX_NAMED} more" if len(unique) > _MAX_NAMED else ""
    return "; ".join(unique[:_MAX_NAMED]) + more


def judge_own_path(
    manifest: Mapping[str, Any],
    *,
    declaration: Mapping[str, Any],
    reference: Mapping[str, Any],
    ref_repo: str = "",
    run_commit: str = "",
) -> OwnPath:
    """Judge one evidence manifest. *ref_repo* is the repository a sealed dump names."""
    ref_kind = str(reference.get("kind") or "")
    if ref_kind not in _CODE_KINDS:
        return OwnPath(NOT_APPLICABLE)
    sides = _Sides(declaration, reference, ref_repo, run_commit)
    calls = [c for c in manifest.get("compared_calls") or () if isinstance(c, Mapping)]
    ours = [c for c in calls if c.get("side") == "ours"]

    taken: list[str] = []
    unclear: list[str] = []
    for call in ours:
        entry = call.get("entry")
        entry = entry if isinstance(entry, Mapping) else {}
        name, file = str(entry.get("qualname") or ""), str(entry.get("file") or "")
        origin = entry.get("origin")
        if isinstance(origin, Mapping):
            whose, what = sides.place(origin, name, str(origin.get("path") or ""))
        elif (
            sides.entrypoint
            and name.replace(":", ".") == sides.entrypoint
            and sides.entry_sha
            and entry.get("file_sha256") == sides.entry_sha
        ):
            whose, what = REFERENCE, "the declared reference entrypoint, with the declared sha256"
        else:
            whose, what = "", ""
        if whose == REFERENCE:
            file = str((origin or {}).get("path") or file)
            taken.append(f"the call recorded as the port's is {name} in {file} ({what})")
            continue
        for source, fn, path in _functions(call):
            whose, what = sides.place(source, fn, path)
            where = f" in {path}" if path else ""
            if whose == REFERENCE:
                taken.append(f"the port's call {name} ran {fn}{where} ({what})")
            elif whose == "unclear":
                unclear.append(f"it ran {fn}{where} ({what})")
            elif source.get("truncated") and source.get("commit") in sides.commits:
                unclear.append(f"it ran more functions of {what} than were listed")
    if taken and (declaration.get("parity") or {}).get("control") is True:
        return OwnPath(
            CONTROL,
            f"{_named(taken)}: that is the reference's own code. The record is declared a control, "
            "so this does not fail it.",
        )
    if taken:
        return OwnPath(
            REFERENCE,
            f"{_named(taken)}: that is the reference's own code. Record a call of the port's own "
            "function with nothing of the reference inside it, and run the cell again.",
        )

    reasons = _why_not_shown(sides, ref_kind, calls, ours) + unclear
    witness = g24_witness(manifest)
    if not reasons or _is_counter(witness):
        return OwnPath(SHOWN)
    if witness is not None:
        return OwnPath(
            DECLARED,
            "the g24_dispatch witness was declared by the user, not measured by bathos "
            f"({_named(reasons)}).",
        )
    if _from_parity_run(manifest):
        return OwnPath(
            NOT_SHOWN,
            "parity-run starts the port as a separate program and does not see what it calls.",
        )
    return OwnPath(NOT_SHOWN, f"{_named(reasons)}. {_MEASURE}")


def _why_not_shown(
    sides: _Sides,
    ref_kind: str,
    calls: Sequence[Mapping[str, Any]],
    ours: Sequence[Mapping[str, Any]],
) -> list[str]:
    if not ours:
        return ["no call of the port is recorded"]
    reasons: list[str] = []
    for call in ours:
        run = call.get("code_run")
        if not isinstance(run, Mapping):
            reasons.append("the recorded call does not say which code it ran")
        elif run.get("status") == "partial":
            reasons.extend(str(line) for line in run.get("limits") or ())
        elif run.get("status") != "measured":
            reasons.append(f"which code ran could not be measured ({run.get('reason')})")
        elif not run.get("sources"):
            reasons.append("no function of a repository or package was seen to run")
    if ref_kind != "sealed_dump" and not reasons:
        # The reference must be recognised where it does run, or its absence would mean nothing.
        reference = [c for c in calls if c.get("side") == "reference"]
        at_reference = any(
            sides.place(source, fn, path)[0] == REFERENCE
            or str(source.get("commit") or "").lower() in sides.commits
            for call in reference
            for source, fn, path in _functions(call)
        )
        if not at_reference:
            reasons.append(
                "the recorded call of the reference did not run code of the declared reference "
                "commit or package either, so the two cannot be told apart"
            )
    return reasons


_LINE_START = "That the port ran its own code in "


def own_path_lines(items: Sequence[tuple[str, OwnPath]]) -> list[str]:
    """One "cannot establish" line per distinct finding, naming its cells."""
    cells: dict[str, dict[str, None]] = {}
    for cell_id, own in items:
        if own.detail:
            cells.setdefault(own.detail, {})[cell_id[:12]] = None
    return [
        f"{_LINE_START}{'cell' if len(ids) == 1 else 'cells'} "
        f"{', '.join(sorted(ids))}: {detail}"
        for detail, ids in sorted(cells.items())
    ]


def stored_cell_notes(
    result: Mapping[str, Any], cell_id: str
) -> tuple[list[tuple[str, OwnPath]], list[str]]:
    """What a stored result says of one cell: its own-path findings and production-shape lines.

    A replay without that cell's evidence (withheld from the bundle) keeps them, as it keeps the
    stored verdict.
    """
    own: list[tuple[str, OwnPath]] = []
    for line in stored_own_path_lines(result):
        cells, _, detail = line.removeprefix(_LINE_START).partition(": ")
        if cell_id[:12] in cells.split(" ", 1)[-1].split(", "):
            own.append((cell_id, OwnPath(NOT_SHOWN, detail)))
    short = cell_id[:12]
    tier = (f"That cell {short} ran at ", f"That the input axes of cell {short} are ")
    return own, [line for line in _stored_lines(result) if line.startswith(tier)]


def _stored_lines(result: Mapping[str, Any]) -> list[str]:
    block = result.get("what_this_run_can_and_cannot_establish")
    lines = block.get("cannot_establish") if isinstance(block, Mapping) else None
    return [str(line) for line in lines or ()]


def stored_own_path_lines(result: Mapping[str, Any]) -> list[str]:
    """The lines of :func:`own_path_lines` that a stored result or report holds."""
    return [line for line in _stored_lines(result) if line.startswith(_LINE_START)]
