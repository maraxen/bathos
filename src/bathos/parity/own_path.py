"""Whether the call recorded as the port's ran the port's own code (G24), with the declared weights.

Judged only from stored evidence: the origin of the recorded function, the code that ran inside the
call and the files it read, all measured by ``compared_call`` (:mod:`bathos.parity.code_origin`), and
the ``g24_dispatch`` witness. Code counts as the reference's by commit, repository, installed package or
the sha256 of its file, never by a similar name. "Shown" is earned: the function that the call enters
must be from the port's repository. What cannot be told is "not shown", which is disclosed and not a
failure (:func:`not_shown_blocks`). Other code that ran beside the port's own, such
as a library, is disclosed by name and never a failure.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bathos.parity.code_origin import REFERENCE_CODE_SCHEMA, normalised_dist, repo_sha256

#: Stored in ``grade_inputs``. A result without it was graded before the port's calls were judged.
OWN_PATH_RULE = "own_path/1"

SHOWN = "shown"
DECLARED = "declared"
NOT_SHOWN = "not_shown"
REFERENCE = "reference"
#: The reference compared with itself on purpose, ``[parity] control = true``.
CONTROL = "control"
NOT_APPLICABLE = "not_applicable"
#: The port ran with other weights than ``[implementation.weights]`` declares.
OTHER_WEIGHTS = "other_weights"
OTHER_WEIGHTS_FLAG = "declared_weights_not_used"
#: The port read a file of the sealed dump that holds reference values and other arrays too.
MIXED_READ = "mixed_read"
MIXED_READ_FLAG = "dump_read_unclear"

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


def not_shown_blocks(_ref_kind: str, _manifest: Mapping[str, Any]) -> bool:
    """Whether a cell fails when nothing shows that the port ran its own code.

    Never, for any kind of reference: it is disclosed. Only what is shown to be the reference fails.
    The one place that decides this. Once released, a change here needs a new OWN_PATH_RULE, and a
    named refusal for results graded under the old one.
    """
    return False


#: What to do about a reason, by a part of its text. The first match counts.
_STEPS = (
    ("does not say which code", _MEASURE),
    ("no call of the port is recorded", _MEASURE),
    ("from no repository or installed package", "Commit that file and run the cell again."),
    ("could not be read", "Keep the source file in place and run the cell again."),
    ("could not be hashed", "Pass large or temporary inputs to the port as arguments."),
    (
        "could not be measured",
        "Run the cell again without a debugger or profiler that uses sys.monitoring.",
    ),
    ("a generator", "Pass a function that returns the finished values."),
    (
        "other threads",
        "Run the port in one thread during the recorded call; if it cannot, this stays unknown.",
    ),
    (
        "another process",
        "Call the port's function directly during the recorded call; if that cannot be, this stays "
        "unknown.",
    ),
    ("no function of a", "Call the port through a function of a module in its repository."),
    ("cannot be told apart", "Check that identity commit is the commit that the reference ran from."),
    (
        "is also the file with the declared",
        "If the port may use that file, declare the reference's entrypoint and record its call; if "
        "not, take the file out of [implementation] paths or out of the port's call.",
    ),
    (
        "[implementation] paths",
        "If that file is the port's, add it to [implementation] paths; if not, pass the port's own "
        "function to cc.call.",
    ),
    (
        "holds both sides",
        "Run the port from its checkout, and list its files in [implementation] paths.",
    ),
    ("and not the run's", "Run the port from the checkout that the run starts in."),
    ("source file of the reference", "Let the port run without the reference's source."),
    ("names the reference's repository", "Run the port from its own checkout."),
    ("another version of the reference", "Run the port without the reference's package."),
    ("a module named like", "Run the port without that module, or rename it if it is the port's."),
    (
        "is not the port's",
        "Pass a function of the port's repository to cc.call, defined in a module that the script "
        "imports. If this is the port's, [implementation] repo must name its repository.",
    ),
)


def _steps(reasons: Iterable[str]) -> str:
    """The next steps for *reasons*, each once. Only steps that can help in that case."""
    found = (next((step for part, step in _STEPS if part in reason), "") for reason in reasons)
    steps = " ".join(dict.fromkeys(step for step in found if step))
    # Each step changes the script, its environment or the declaration, so it needs a new run.
    # ``rerun_advice`` finds these words and adds how to replace the old evidence.
    if steps and "run the cell again" not in steps.lower():
        steps += " Then run the cell again."
    return steps


_LINE_START = "That the port ran its own code in "
_WEIGHTS_LINE_START = "That the port ran with the declared weights in "
_OTHER_LINE_START = "That no code of the reference ran in the port's call of "
_LINE_STARTS = (_LINE_START, _WEIGHTS_LINE_START, _OTHER_LINE_START)


@dataclass(frozen=True)
class OwnPath:
    status: str
    detail: str = ""
    line_start: str = _LINE_START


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
        entrypoint = str(ident.get("entrypoint") or "").strip()
        self.entrypoint = entrypoint.replace(":", ".")
        self.entry_module = (
            entrypoint.partition(":")[0] if ":" in entrypoint else entrypoint.rpartition(".")[0]
        )
        self.entry_sha = str(ident.get("executable_sha256") or "").strip().lower()
        impl = declaration.get("implementation")
        impl = impl if isinstance(impl, Mapping) else {}
        self.impl_repo = repo_sha256(impl.get("repo"))
        self.impl_paths = tuple(str(p).strip("/") for p in impl.get("paths") or ())
        self.run_commit = run_commit.strip().lower()
        #: The port and the reference live in one repository.
        self.shared = (self.repo is not None and self.repo == self.impl_repo) or (
            self.run_commit in self.commits
        )

    def join(
        self, ours: Iterable[Mapping[str, Any]], theirs: Iterable[Mapping[str, Any]]
    ) -> None:
        """Note that the two sides' code came from one repository, whatever the declaration says."""

        def places(source: Mapping[str, Any]) -> set[Any]:
            return {source.get("remote_sha256"), source.get("checkout_sha256")} - {None}

        of_port: set[Any] = set()
        for source in (s for call in ours for s in _sources(call)):
            commit = str(source.get("commit") or "").lower()
            if source.get("kind") == "repository" and (
                commit == self.run_commit or self.impl_repo in places(source)
            ):
                of_port |= places(source)
        if any(s.get("kind") == "repository" and places(s) & of_port for s in theirs):
            self.shared = True

    def is_entrypoint(self, name: str) -> bool:
        return bool(self.entrypoint) and name.replace(":", ".") == self.entrypoint

    def is_port_path(self, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in self.impl_paths)

    def place(self, origin: Mapping[str, Any], name: str, path: str) -> tuple[str, str]:
        """``(whose, what)``: ``reference``, ``port``, ``outside`` the declared paths of the port's
        repository, ``other`` or ``unclear``, and the origin in words."""
        name = name.replace(":", ".")
        kind = origin.get("kind")
        places = {origin.get("remote_sha256"), origin.get("checkout_sha256")} - {None}
        commit = str(origin.get("commit") or "").lower()
        if kind == "package":
            what = _package(origin)
            urls = set(origin.get("repo_sha256s") or ())
            same_name = bool(self.package) and normalised_dist(origin.get("name")) == self.package
            at_run = bool(commit) and commit == self.run_commit
            if commit and commit in self.commits:
                if at_run:
                    return "unclear", f"{what}, from the commit that holds both sides"
                return REFERENCE, what
            if same_name and self.version == origin.get("version"):
                return REFERENCE, what
            if at_run:
                return "port", what
            if same_name:
                return "unclear", f"{what}, another version of the reference package"
            if self.impl_repo in urls and self.impl_repo != self.repo:
                return "port", what
            if self.repo in urls:
                return "unclear", f"{what}, which names the reference's repository"
            return "other", what
        if kind == "stdlib":
            return "other", "Python's standard library"
        if kind != "repository":
            return "unclear", "from no repository or installed package"
        what = f"commit {commit[:12]}"
        at_reference = commit in self.commits
        ours = commit == self.run_commit or self.impl_repo in places
        theirs = at_reference or self.repo in places
        if not ours and not theirs:
            return "other", f"{what}, neither the run's commit nor the reference's"
        if not ours and not self.shared:
            return REFERENCE, f"{what} of the reference's repository"
        if at_reference and self.is_entrypoint(name):
            return REFERENCE, f"the declared reference entrypoint, {what}"
        if self.shared and self.impl_paths and not self.is_port_path(path):
            return "outside", f"{path} is outside [implementation] paths, {what}"
        if not at_reference:
            return "port", what
        # The port and the reference share a repository, and this is the reference's commit.
        if self.run_commit and self.run_commit not in self.commits:
            return "unclear", f"{what}, the reference's and not the run's"
        if self.impl_paths:
            return "port", what
        return "unclear", (
            f"{what}, which holds both the port and the reference; [implementation] paths does not "
            "name this file"
        )


def _package(origin: Mapping[str, Any]) -> str:
    return f"package {origin.get('name')} {origin.get('version')}"


def _sources(call: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    run = call.get("code_run")
    sources = run.get("sources") if isinstance(run, Mapping) else None
    return [s for s in sources or () if isinstance(s, Mapping)]


def _files(source: Mapping[str, Any]) -> dict[str, str]:
    """``{sha256: path}`` of the files of *source* that ran. Empty in evidence of older versions."""
    files = source.get("files")
    return {str(k): str(v) for k, v in files.items()} if isinstance(files, Mapping) else {}


def _entry(call: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str, str, str]:
    """``(origin, function, path, sha256)`` of the function or program that *call* enters."""
    entry = call.get("entry")
    entry = entry if isinstance(entry, Mapping) else {}
    origin = entry.get("origin")
    origin = origin if isinstance(origin, Mapping) else None
    path = str((origin or {}).get("path") or entry.get("file") or "")
    # parity-run's own file_sha256 may be that of the interpreter; its origin has the program's.
    key = call.get("code_key")
    by_runner = isinstance(key, Mapping) and key.get("provider") == "standalone_runner"
    sha = (origin or {}).get("file_sha256") if by_runner else entry.get("file_sha256")
    return origin, str(entry.get("qualname") or ""), path, str(sha or "")


#: Folders in which a project keeps unmodified libraries of others.
_CARRIED = {"_vendor", "vendor", "vendored", "third_party", "thirdparty", "extern", "externals"}


class _Reference:
    """What the recorded call of the reference ran, and what its sealed dump says was loaded."""

    def __init__(
        self,
        sides: _Sides,
        kind: str,
        calls: Iterable[Mapping[str, Any]],
        loaded: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        self.sides, self.kind = sides, kind
        #: sha256 to path (None when only declared) of the files that hold the reference's code.
        self.files: dict[str, str | None] = {sides.entry_sha: None} if sides.entry_sha else {}
        self.libraries: set[tuple[str, ...]] = set()
        self.functions: set[tuple[str, str]] = set()
        self.all_files: set[str] = set()
        self.entry_files: set[str] = set()
        self.entries: set[tuple[str, str, str]] = set()
        self.tops = {sides.entrypoint.partition(".")[0]} - {""}
        self.recorded = self.found = False
        self.measured = True
        for call in calls:
            self.recorded = True
            run = call.get("code_run")
            if not isinstance(run, Mapping) or run.get("status") != "measured":
                self.measured = False
            origin, name, path, sha = _entry(call)
            if sha:
                self.entry_files.add(sha)
                self.entries.add((name, path, sha))
            if sha and (sha in self.files or (origin and self._is_mine(origin, name, path))):
                self.files[sha] = path
                self.found = True
            for source in _sources(call):
                self.libraries.add(_identity(source))
                names: dict[str, list[str]] = {}
                for _source, fn, where in _functions(call, source):
                    names.setdefault(where, []).append(fn)
                    self.functions.add((fn, where))
                    if self._is_mine(source, fn, where):
                        self.tops.add(fn.partition(".")[0])
                        self.found = True
                if str(source.get("commit") or "").lower() in sides.commits:
                    self.found = True
                for file_sha, where in _files(source).items():
                    self.all_files.add(file_sha)
                    if file_sha in self.files or self._holds_mine(source, names.get(where), where):
                        self.files[file_sha] = where
                        self.found = True
        self.tops -= {"__main__"}
        #: Files that the dump's producer had loaded from a repository that holds both sides.
        self.loaded: dict[str, str] = {}
        #: Files of the declared upstream that the dump lists as loaded.
        self.upstream: set[str] = set()
        #: Libraries that the reference's repository carries: named, but not taken for the reference.
        self.carried: dict[str, str] = {}
        for source in loaded:
            urls = set(source.get("repo_sha256s") or ())
            for file_sha, where in _files(source).items():
                if sides.shared:
                    self.loaded.setdefault(file_sha, where)
                    self.upstream.add(file_sha)
                elif self._is_mine(source, "", where) or (
                    sides.repo in urls and sides.impl_repo not in urls
                ):
                    self.files.setdefault(file_sha, where)
                    self.upstream.add(file_sha)
        if kind == "sealed_dump" and not sides.shared:
            for file_sha, carried in list(self.files.items()):
                parts = (carried or "").lower().split("/")[:-1]
                if file_sha not in self.entry_files and _CARRIED & set(parts):
                    self.carried[file_sha] = str(carried)
                    del self.files[file_sha]

    def ran_the_same(self, call: Mapping[str, Any]) -> bool:
        """Whether *call* and the reference's call, both fully measured, ran the same functions."""
        run = call.get("code_run")
        whole = isinstance(run, Mapping) and run.get("status") == "measured"
        if not (whole and self.measured) or self.kind == "own_prior_version":
            return False
        entry = str((call.get("entry") or {}).get("qualname") or "").replace(":", ".")
        if self.sides.entrypoint and entry != self.sides.entrypoint:
            return False  # such as one function of the script that starts either side
        return {(fn, path) for _source, fn, path in _functions(call)} == self.functions

    def _is_mine(self, origin: Mapping[str, Any], name: str, path: str) -> bool:
        return self.sides.place(origin, name, path)[0] == REFERENCE

    def _holds_mine(self, source: Mapping[str, Any], names: list[str] | None, path: str) -> bool:
        if any(self._is_mine(source, fn, path) for fn in names or [""]):
            return True
        # In a repository that holds both sides, [implementation] paths says which file is the port's.
        if not self.sides.shared or source.get("kind") != "repository":
            return False
        if self.sides.place(source, "", path)[0] == "other" or self.sides.is_port_path(path):
            return False
        at_reference = str(source.get("commit") or "").lower() in self.sides.commits
        return at_reference or bool(self.sides.impl_paths)

    def holds(self, sha: str, name: str, path: str, whose: str) -> bool:
        """Whether a file of the port's call has the content of one of the reference's files.

        In a repository that holds both sides, or an older version of the port, an unchanged file is
        no sign of anything: there the function and path decide (:meth:`_Sides.place`).
        """
        if sha not in self.files:
            return False
        if self.kind == "own_prior_version":
            return False
        if not self.sides.shared or whose == "other":
            return True
        theirs, sides = self.files[sha], self.sides
        if sha == sides.entry_sha and sides.is_entrypoint(name):
            return True
        if sha == sides.entry_sha and sides.impl_paths and not sides.is_port_path(path):
            return True  # the declared reference file, which the port does not claim
        if theirs is None:
            module = sides.entry_module
            return bool(module) and not name.replace(":", ".").startswith(module + ".")
        return theirs != path


def _identity(source: Mapping[str, Any]) -> tuple[str, ...]:
    """What names the exact code of a package or repository."""
    keys = ("kind", "name", "version", "commit", "remote_sha256")
    return tuple(str(source.get(k) or "") for k in keys)


def _functions(
    call: Mapping[str, Any], only: Mapping[str, Any] | None = None
) -> Iterator[tuple[Mapping[str, Any], str, str]]:
    """``(origin, function, path)`` of the code that *call* is recorded to have run."""
    for source in _sources(call) if only is None else [only]:
        for fn in source.get("functions") or ():
            if isinstance(fn, Mapping):
                yield source, str(fn.get("name") or ""), str(fn.get("path") or "")


def _named(items: Iterable[str]) -> str:
    unique = list(dict.fromkeys(items))
    more = f" and {len(unique) - _MAX_NAMED} more" if len(unique) > _MAX_NAMED else ""
    return "; ".join(unique[:_MAX_NAMED]) + more


def _files_read(calls: Iterable[Mapping[str, Any]]) -> Iterator[tuple[Mapping[str, Any], str, str]]:
    """``(call, sha256, path)`` of the data files that the port's *calls* are recorded to have read."""
    for call in calls:
        read = call.get("files_read")
        for item in (read.get("files") if isinstance(read, Mapping) else None) or ():
            if isinstance(item, Mapping):
                yield call, str(item.get("sha256") or ""), str(item.get("path") or "")


def _ours(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    calls = manifest.get("compared_calls") or ()
    return [c for c in calls if isinstance(c, Mapping) and c.get("side") == "ours"]


def _dump_reads(
    manifest: Mapping[str, Any],
    declaration: Mapping[str, Any],
    dump: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """What the port's calls read of the sealed dump: ``(only reference values, mixed files)``.

    A dump file may hold inputs beside the reference's outputs. What a port took from such a file
    cannot be told, not even when it returned a reference value: a correct bitwise port does too.
    """
    members: dict[str, set[str]] = {}
    for key, meta in (dump.get("members") or {}).items():
        file = str(meta.get("bundle_sha256") or dump.get("dump_sha256"))
        members.setdefault(file, set()).add(str(key))
    declared = {
        str(key)
        for cell in declaration.get("cell_plan") or ()
        for key in (cell.get("reference_members") or {}).values()
    } | {str(key) for key in (manifest.get("reference_dump_keys") or {}).values()}
    taken: list[str] = []
    mixed: list[str] = []
    for call, sha, path in _files_read(_ours(manifest)):
        held = members.get(sha)
        if not held or not held & declared:  # no value that this record compares with
            continue
        name = str((call.get("entry") or {}).get("qualname") or "")
        read = f"the port's call {name} read {path}, the file {sha[:12]} of the declared sealed dump"
        if held <= declared:
            taken.append(f"{read}, which holds only the reference's values")
        else:
            mixed.append(
                f"{read}, which holds both the reference's values and other arrays, such as inputs"
            )
    return taken, mixed


def _same_file(shown: str, declared: str) -> bool:
    """Whether the stored path *shown* is the declared artifact path, on whichever machine."""
    declared = declared.replace("\\", "/").removeprefix("./")
    if declared.startswith("/"):
        return shown == declared or (shown.startswith("~/") and declared.endswith(shown[1:]))
    return bool(declared) and (shown == declared or shown.endswith("/" + declared))


def judge_weights(manifest: Mapping[str, Any], declaration: Mapping[str, Any]) -> OwnPath | None:
    """Whether the port ran with the declared weights. None when it did or none are declared."""
    impl = declaration.get("implementation")
    weights = impl.get("weights") if isinstance(impl, Mapping) else None
    if not isinstance(weights, Mapping) or not weights.get("artifact_sha256"):
        return None
    want = str(weights["artifact_sha256"]).strip().lower()
    read = [(sha, path) for _call, sha, path in _files_read(_ours(manifest))]
    declared = str(weights.get("artifact_path") or "")
    others = [
        f"the port's call read {path} with sha256 {sha[:12]}"
        for sha, path in read
        if sha != want and _same_file(path, declared)
    ]
    reported = str(manifest.get("weights_sha256") or "").strip().lower()
    if others and "/" not in declared.removeprefix("./"):
        # Another file may well have the same bare name, so with the declared one seen it is no proof.
        if any(sha == want for sha, _path in read):
            others = []
        elif reported == want:
            return OwnPath(
                NOT_SHOWN,
                f"weights_path was the declared file ({want[:12]}), but {_named(others)}, a file of "
                "the same name. If those are the port's weights, declare them and run the cell again.",
                _WEIGHTS_LINE_START,
            )
    if reported and reported != want:
        others.append(f"the evidence reports weights with sha256 {reported[:12]}")
    if others:
        return OwnPath(
            OTHER_WEIGHTS,
            f"{_named(others)}, and [implementation.weights] declares {want[:12]}. Run the cell "
            "again with the declared weights, or declare the weights that the port uses.",
            _WEIGHTS_LINE_START,
        )
    if reported or any(sha == want for sha, _path in read):
        return None
    way_out = (
        "parity-run does not see which files the port reads."
        if _from_parity_run(manifest)
        else "Pass weights_path=<the file the port loaded> to write_cell_evidence and run the cell "
        "again. Or load the weights inside the recorded call, in a function of a module that the "
        "script imports; a function defined in the run script itself does not identify the port."
    )
    return OwnPath(
        NOT_SHOWN,
        f"the evidence does not say which weights the port loaded (declared: {want[:12]}). {way_out}",
        _WEIGHTS_LINE_START,
    )


def judge_own_path(
    manifest: Mapping[str, Any],
    *,
    declaration: Mapping[str, Any],
    reference: Mapping[str, Any],
    dump: Mapping[str, Any] | None = None,
    run_commit: str = "",
) -> OwnPath:
    """Judge one evidence manifest. *dump* is the manifest of the declared sealed dump."""
    own = _judge_code(manifest, declaration, reference, dump or {}, run_commit)
    weights = judge_weights(manifest, declaration)
    if own.status != REFERENCE and weights is not None and weights.status == OTHER_WEIGHTS:
        return weights
    return own


def _judge_code(
    manifest: Mapping[str, Any],
    declaration: Mapping[str, Any],
    reference: Mapping[str, Any],
    dump: Mapping[str, Any],
    run_commit: str,
) -> OwnPath:
    ref_kind = str(reference.get("kind") or "")
    if ref_kind not in _CODE_KINDS:
        return OwnPath(NOT_APPLICABLE)
    producer = dump.get("producer")
    ref_repo = str(producer.get("upstream_repo") or "") if isinstance(producer, Mapping) else ""
    sides = _Sides(declaration, reference, ref_repo, run_commit)
    calls = [c for c in manifest.get("compared_calls") or () if isinstance(c, Mapping)]
    ours = _ours(manifest)
    code = _dump_code(producer) if ref_kind == "sealed_dump" else None
    at_dump = _mappings(code.get("calls")) if code else []
    loaded = _mappings(code.get("loaded")) if code else []
    if code:
        # A recorded call may start in the port's script, so what was loaded from upstream decides.
        upstream = [s for s in loaded if s.get("kind") == "repository" or s.get("commit")]
        sides.join(ours, upstream or [s for c in at_dump for s in _sources(c)])
    ref = _Reference(
        sides, ref_kind, [*(c for c in calls if c.get("side") == "reference"), *at_dump], loaded
    )

    taken: list[str] = []
    entered: list[str] = []
    unclear: list[str] = []
    said: set[str] = set()
    others: dict[str, None] = {}
    for call in ours:
        origin, name, file, sha = _entry(call)
        whose, what = sides.place(origin, name, file) if origin else ("", "")
        if whose != REFERENCE and ref.holds(sha, name, file, whose):
            whose, what = REFERENCE, _same_content(sha)
        if whose == REFERENCE:
            taken.append(f"the call recorded as the port's is {name} in {file} ({what})")
            continue
        run = call.get("code_run")
        measured = isinstance(run, Mapping) and run.get("status") in ("measured", "partial")
        if whose == "outside" and any(
            sides.place(source, fn, path)[0] == "port" for source, fn, path in _functions(call)
        ):
            whose = "port"  # such as a function of the run's script that calls the port
        elif whose == "outside" and (name, file, sha) in ref.entries and ref.ran_the_same(call):
            taken.append(
                f"the call recorded as the port's is {name} in {file}, outside [implementation] "
                "paths: the reference's call enters it too, and both ran the same functions"
            )
            continue
        for theirs in at_dump:
            if held := _holds_the_call(call, theirs):
                (unclear if sides.is_port_path(_entry(theirs)[2]) else taken).append(held)
                break
        if whose != "port" and measured:
            of = what or "whose file is not known"
            said.add(f"it ran {name}, from no repository or installed package")
            entered.append(f"the function that it enters, {name}, is not the port's ({of})")
        for source in _sources(call):
            _judge_source(call, source, sides, ref, (name, file), taken, unclear, others, entered)
        if isinstance(run, Mapping) and run.get("no_file"):
            made = [str(n) for n in run["no_file"]]
            made = [n for n in made if n != "<module>"] or made
            others[f"code compiled from text ({', '.join(made[:_MAX_NAMED])})"] = None
        if isinstance(run, Mapping) and run.get("files_truncated"):
            others["more files than were compared"] = None
        unclear.extend(
            f"it read {path}, a source file of the reference"
            for _call, read, path in _files_read([call])
            if ref.holds(read, "", path, "other")
        )
        if _nothing_of_its_own(call, sides, ref):
            unclear.append(
                "every function and file of a repository that it ran also ran in the reference's call"
            )
    values, mixed = _dump_reads(manifest, declaration, dump)
    if (taken or values or mixed) and (declaration.get("parity") or {}).get("control") is True:
        return OwnPath(
            CONTROL,
            f"{_named(taken + values + mixed)}. The record is declared a control, so this does not fail it.",
        )
    if values and not taken:
        return OwnPath(
            REFERENCE,
            f"{_named(values)}. Record a call that computes the values in the port and opens no file "
            "of the dump: load every input before the call, pass it as an argument, and run the cell "
            "again.",
        )
    if taken:
        return OwnPath(
            REFERENCE,
            f"{_named(taken)}: that is the reference's own code. Record a call of the port's own "
            "function with nothing of the reference inside it, and run the cell again.",
        )

    if mixed:
        return OwnPath(
            MIXED_READ,
            f"{_named(mixed)}: whether it took its inputs or the reference's values from there cannot "
            "be told. Pass the inputs to the port as arguments, or store them in a file of their "
            "own, and run the cell again.",
        )

    reasons = entered + [
        line
        for line in _why_not_shown(ref, ref_kind, ours) + unclear
        if line not in said  # of the function that the call enters
    ]
    witness = g24_witness(manifest)
    note = _not_checked(code, ref) if ref_kind == "sealed_dump" else ""
    after = f" Also, {note}" if note else ""
    beside = ""
    if others:
        beside = f"it also ran {', '.join(others)}, " + (
            "which is not known to be the port's and did not run in the reference's call."
            if ref.recorded
            else "which is not known to be the port's, and no call of the reference is recorded to "
            "compare it with."
        )
    if not reasons or (_is_counter(witness) and not entered):
        started = "a function of the port's repository ran"
        in_both = [
            "{1} in {2}".format(*_entry(call))
            for call in ours
            if not any(sides.is_port_path(path) for _source, _fn, path in _functions(call))
        ]
        if sides.shared and in_both:  # it may be the reference's function
            started = f"the call entered {_named(in_both)}, in the repository that holds both sides"
        if not beside:
            return (
                OwnPath(SHOWN, f"{started}, but {note}", _OTHER_LINE_START)
                if note
                else OwnPath(SHOWN)
            )
        return OwnPath(
            SHOWN,
            f"{started}, and {beside} Nothing to do unless some of it is a copy "
            f"of the reference.{after}",
            _OTHER_LINE_START,
        )
    if witness is not None and not _is_counter(witness):
        return OwnPath(
            DECLARED,
            "the g24_dispatch witness was declared by the user, not measured by bathos "
            f"({_named(reasons)}).{after}",
        )
    if _from_parity_run(manifest):
        same = any(_entry(call)[3] in ref.entry_files for call in ours)
        return OwnPath(
            NOT_SHOWN,
            "parity-run starts the port as a separate program and does not see what it calls."
            + (" Both sides started the same file." if same else "")
            + after,
        )
    beside = f" {beside[0].upper()}{beside[1:]}" if beside else ""
    return OwnPath(NOT_SHOWN, f"{_named(reasons)}.{beside} {_steps(reasons)}".strip() + after)


def _mappings(items: Any) -> list[Mapping[str, Any]]:
    return [i for i in items if isinstance(i, Mapping)] if isinstance(items, (list, tuple)) else []


def _dump_code(producer: Any) -> Mapping[str, Any] | None:
    """What the sealed dump records of the reference's code; None for an older or foreign dump."""
    code = producer.get("reference_code") if isinstance(producer, Mapping) else None
    known = isinstance(code, Mapping) and code.get("schema") == REFERENCE_CODE_SCHEMA
    return code if known else None


def _covers(call: Mapping[str, Any], ref: _Reference) -> bool:
    """Whether a reference call that a sealed dump records shows which code is the reference's.

    It must be measured in full and have run files of the declared upstream. Where both sides share a
    repository it must enter one named function too, as only what it ran tells them apart.
    """
    run = call.get("code_run")
    if not isinstance(run, Mapping) or run.get("status") != "measured" or run.get("files_truncated"):
        return False
    return _ran_upstream(call, ref) and (not ref.sides.shared or _one_whole_function(call))


def _ran_upstream(call: Mapping[str, Any], ref: _Reference) -> bool:
    """Whether *call* ran a file of the declared upstream, by origin: a declared sha256 names no origin."""
    return any(
        sha in ref.upstream or (not ref.sides.shared and ref._is_mine(source, "", path))
        for source in _sources(call)
        for sha, path in _files(source).items()
        if sha not in ref.carried
    )


def _not_checked(code: Mapping[str, Any] | None, ref: _Reference) -> str:
    """What of a sealed dump's reference could not be looked for in the port's call, or ''.

    Silent only when every recorded call of the reference covers it. Files that were merely loaded, a
    wrapper that ran no file of the reference and a declared sha256 show a part at most.
    """
    calls = _mappings(code.get("calls")) if code else []
    partly = next((c for c in calls if not _covers(c, ref)), None)
    if calls and partly is None:
        return ""
    looked_for = [path for path in ref.files.values() if path]
    if ref.sides.entry_sha:
        looked_for.insert(0, "the file with the declared executable_sha256")
    if ref.loaded:
        looked_for.insert(0, "files loaded when the dump was written, at another path")
    if code is None:
        why = "the sealed dump does not record the sha256 of the reference's files, because it was "
        why += "written by an older bathos or another tool"
    elif partly is not None:
        run = partly.get("code_run")
        run = run if isinstance(run, Mapping) else {}
        why = f"the recorded call of the reference, {_entry(partly)[1] or 'without a name'}, "
        if run.get("status") != "measured" or run.get("files_truncated"):
            limits = [str(line) for line in run.get("limits") or ()] or [str(run.get("reason") or "")]
            why += "could not be measured in full"
            why += f" ({_named(limits)})" if any(limits) else ""
        elif not _ran_upstream(partly, ref):
            why += "ran no file of the declared upstream commit or repository"
            if _one_whole_function(partly):
                looked_for.append("all that this call ran, taken together")
        else:
            why += "is a lambda or nested function, or ran more than was listed, and the port and the "
            why += "reference share a repository"
    elif ref.loaded:
        why = "the port and the reference share a repository, and the sealed dump does not record "
        why += "which functions ran as the reference"
    elif any(ref.files.values()):
        why = "the sealed dump lists files of the reference that were loaded when it was written, and "
        why += "not which of them ran"
    else:
        why = "no file of the declared upstream commit or repository was loaded when the sealed dump "
        why += "was written"
    only = f" Only copies of {_named(looked_for)} were looked for." if looked_for else ""
    return (
        f"whether an unmodified copy of the reference ran could not be checked: {why}.{only} To have "
        "it checked, write the dump with compared_calls=<the records of a "
        'compared_call(side="reference") that calls a named function of the declared upstream '
        "directly, in that process and thread> and declare the new dump."
    )


def _tail(name: str, path: str) -> str:
    """*name* without its module, which differs between a file and a copy of it elsewhere."""
    parts = path.removesuffix(".py").removesuffix("/__init__").split("/")
    _module, found, tail = f".{name.replace(':', '.')}".partition(f".{parts[-1]}.")
    return tail if found else name


def _repository_functions(call: Mapping[str, Any]) -> set[tuple[str, str]]:
    """``(function, sha256 of its file)`` of all that *call* ran of repositories, wherever it lies."""
    return {
        (_tail(fn, path), sha)
        for s in _sources(call)
        if s.get("kind") == "repository"
        for shas in [{where: sha for sha, where in _files(s).items()}]
        for _s, fn, path in _functions(call, s)
        for sha in [shas.get(path, "")]
    }


def _one_whole_function(call: Mapping[str, Any]) -> bool:
    """Whether *call* was measured in full and entered one named function of a repository."""
    run = call.get("code_run")
    _origin, name, _path, sha = _entry(call)
    return (
        isinstance(run, Mapping)
        and run.get("status") == "measured"
        and "<" not in name  # "<lambda>" and "<locals>" do not name one function
        and bool(sha)
        and any(sha in _files(s) for s in _sources(call) if s.get("kind") == "repository")
        and not any(s.get("truncated") for s in _sources(call) if s.get("kind") == "repository")
    )


def _holds_the_call(ours: Mapping[str, Any], theirs: Mapping[str, Any]) -> str:
    """What to say when all that the reference's call ran, unchanged, also ran in the port's; or ''.

    One shared helper is no sign of the reference: its entry and every function and file must be there.
    """
    if not _one_whole_function(theirs):
        return ""
    _origin, name, path, sha = _entry(theirs)
    ran, held = _repository_functions(theirs), _repository_functions(ours)
    files = {f for s in _sources(theirs) if s.get("kind") == "repository" for f in _files(s)}
    libraries, linked = (
        {normalised_dist(s.get("name")) for s in _sources(c) if s.get("kind") == "package"}
        for c in (theirs, ours)
    )
    if (
        not ran
        or not ran <= held
        or not files <= {f for s in _sources(ours) for f in _files(s)}
        or not libraries <= linked  # one function may start either side's compiled code
    ):
        return ""
    _origin, our_name, our_path, our_sha = _entry(ours)
    if (_tail(our_name, our_path), our_sha) == (_tail(name, path), sha) and ran != held:
        return ""  # one function that starts either side
    return (
        f"the port's call {our_name} ran {name} in {path} and all that it calls, unchanged, "
        "or a copy of them: the sealed dump records that as the reference's call"
    )


def _same_content(sha: str) -> str:
    return f"the same file content, sha256 {sha[:12]}, as the reference's"


def _judge_source(
    call: Mapping[str, Any],
    source: Mapping[str, Any],
    sides: _Sides,
    ref: _Reference,
    entry: tuple[str, str],
    taken: list[str],
    unclear: list[str],
    others: dict[str, None],
    seen: list[str],
) -> None:
    """Sort what *call* ran of one repository or package into the lists.

    *seen* is for files that may be the reference's: no dispatch counter outweighs those.
    """
    names: dict[str, str] = {}
    ran: dict[str, set[tuple[str, str]]] = {}
    whose_path: dict[str, str] = {}
    foreign: list[str] = []
    shas = {path: sha for sha, path in _files(source).items()}
    for _source, fn, path in _functions(call, source):
        if path not in names or sides.is_entrypoint(fn):
            names[path] = fn
        ran.setdefault(path, set()).add((fn, path))
        whose, what = sides.place(source, fn, path)
        whose_path[path] = whose
        where = f" in {path}" if path else ""
        if whose == REFERENCE:
            taken.append(f"the port's call {entry[0]} ran {fn}{where} ({what})")
        elif whose == "other" and fn.partition(".")[0] in ref.tops:
            unclear.append(f"it ran {fn}{where} ({what}), a module named like the reference's")
        elif whose == "other":
            foreign.append(path)
        elif whose == "outside" and shas.get(path) in ref.all_files:
            if "<lambda>" not in fn:
                unclear.append(
                    f"it ran {fn}{where}, which ran in the reference's call too and is outside "
                    "[implementation] paths"
                )
        elif whose == "outside" and path != entry[1]:
            others[f"{path}, which is outside [implementation] paths"] = None
        elif whose == "unclear":
            unclear.append(f"it ran {fn}{where} ({what})")
        elif source.get("truncated") and source.get("commit") in sides.commits:
            unclear.append(f"it ran more functions of {what} than were listed")
    if foreign and _identity(source) not in ref.libraries:
        package = source.get("kind") == "package"
        others[_package(source) if package else _checkout(source, foreign[0])] = None
    for sha, path in _files(source).items():
        whose = whose_path.get(path) or sides.place(source, "", path)[0]
        fn = names.get(path, "")
        if sha in ref.carried:
            others[f"{path}, the same as {ref.carried[sha]} that the reference's repository carries"] = None
        elif sha in ref.loaded and ref.loaded[sha] != path:
            unclear.append(
                f"it ran {path}, a copy of {ref.loaded[sha]} that was loaded when the sealed dump was "
                "written"
            )
        if whose != REFERENCE and ref.holds(sha, fn, path, whose):
            taken.append(f"the port's call {entry[0]} ran {f'{fn} in ' if fn else ''}{path} ({_same_content(sha)})")
        elif why := _whose_is_unclear(sha, path, ran.get(path, set()), whose, sides, ref):
            seen.append(f"it ran {f'{fn} in ' if fn else ''}{path}, {why}")


def _whose_is_unclear(
    sha: str,
    path: str,
    ran: set[tuple[str, str]],
    whose: str,
    sides: _Sides,
    ref: _Reference,
) -> str:
    """Why a file of the repository that holds both sides may be the reference's, or ''."""
    if not sides.shared or whose == "other" or ref.kind == "own_prior_version":
        return ""
    both = {f for f in ran & ref.functions if "<" not in f[0] and not f[0].startswith("__main__.")}
    if sha == sides.entry_sha:
        if not sides.is_port_path(path):
            return (
                "the file with the declared executable_sha256 of the reference; without "
                "[implementation] paths it cannot be told whose it is"
            )
        # One file may hold both sides. Then the entrypoint and the reference's call tell which is which.
        if both or not (ref.recorded and sides.entrypoint):
            return (
                "which [implementation] paths names as the port's and which is also the file with the "
                "declared executable_sha256 of the reference"
            )
    if whose != "port" or sides.impl_paths:
        return ""
    if both or sha in ref.all_files:
        return (
            "a file that ran in the reference's call too; without [implementation] paths it cannot be "
            "told whose it is"
        )
    return ""


def _checkout(source: Mapping[str, Any], path: str) -> str:
    return f"{path} of another repository at commit {str(source.get('commit') or '')[:12]}"


def _nothing_of_its_own(call: Mapping[str, Any], sides: _Sides, ref: _Reference) -> bool:
    """Whether all that ran of repositories also ran, unchanged, in the reference's call."""
    if not (sides.shared or ref.kind == "own_prior_version"):
        return False
    sources = [s for s in _sources(call) if s.get("kind") == "repository"]
    files = {sha for s in sources for sha in _files(s)}
    functions = {(fn, path) for s in sources for _s, fn, path in _functions(call, s)}
    return (
        bool(files)
        and files <= ref.all_files
        and functions <= ref.functions
        and not any(s.get("truncated") for s in sources)
    )


def _why_not_shown(
    ref: _Reference,
    ref_kind: str,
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
        read = call.get("files_read")
        if ref_kind == "sealed_dump" and isinstance(read, Mapping):
            if read.get("status") == "partial":
                reasons.append(
                    f"it read {read.get('not_hashed')} file(s) that could not be hashed or were "
                    "over the size limit, so whether one is the sealed dump is not known"
                )
            elif read.get("status") != "measured":
                reasons.append(f"which files it read could not be measured ({read.get('reason')})")
    # The reference must be recognised where it does run, or its absence would mean nothing.
    if ref_kind != "sealed_dump" and not reasons and not ref.found:
        reasons.append(
            "the recorded call of the reference did not run code of the declared reference "
            "commit or package either, so the two cannot be told apart"
        )
    return reasons


def own_path_lines(items: Sequence[tuple[str, OwnPath]]) -> list[str]:
    """One "cannot establish" line per distinct finding, naming its cells."""
    cells: dict[tuple[str, str], dict[str, None]] = {}
    for cell_id, own in items:
        if own.detail:
            cells.setdefault((own.line_start, own.detail), {})[cell_id[:12]] = None
    return [
        f"{start}{'cell' if len(ids) == 1 else 'cells'} {', '.join(sorted(ids))}: {detail}"
        for (start, detail), ids in sorted(cells.items())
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
        start = next(s for s in _LINE_STARTS if line.startswith(s))
        cells, _, detail = line.removeprefix(start).partition(": ")
        if cell_id[:12] in cells.split(" ", 1)[-1].split(", "):
            own.append((cell_id, OwnPath(NOT_SHOWN, detail, start)))
    short = cell_id[:12]
    tier = (f"That cell {short} ran at ", f"That the input axes of cell {short} are ")
    return own, [line for line in _stored_lines(result) if line.startswith(tier)]


def _stored_lines(result: Mapping[str, Any]) -> list[str]:
    block = result.get("what_this_run_can_and_cannot_establish")
    lines = block.get("cannot_establish") if isinstance(block, Mapping) else None
    return [str(line) for line in lines or ()]


def stored_own_path_lines(result: Mapping[str, Any]) -> list[str]:
    """The lines of :func:`own_path_lines` that a stored result or report holds."""
    return [line for line in _stored_lines(result) if line.startswith(_LINE_STARTS)]
