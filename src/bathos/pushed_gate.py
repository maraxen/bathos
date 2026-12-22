"""Pushed-branch provenance gate (debt #4272, backlog #7331, Phase 1).

A run that produces a finding is refused when the code behind it is not on a pushed branch.
This module holds the gate's core: configuration, the entry-file scan, `bth submit` segment
parsing, the one decision table (`classify`), the git check (`check`), the attestation that
lets a compute node skip the check, the metadata record and the refusal payload.

Nothing here connects to `bth run` or `bth submit`; the wiring is a later track. The module
imports no `duckdb`, `bathos.parity` or `bathos.runner`, so it stays light on a compute node.
Git runs only for a finding or advisory run (`check` is never called for `level = none`).
No git command contacts a remote: the check reads local remote-tracking refs only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from bathos.cluster import _find_bth_run_idx
from bathos.code_closure import compute_closure
from bathos.dependency_provenance import _strip_wrapper_prefix
from bathos.errors import PushedGateConfigError
from bathos.git import _GIT_REPO_LOCATION_ENV_VARS
from bathos.pristine import _discover_python_source_roots

if TYPE_CHECKING:  # sidecar.py imports duckdb; the gate only reads attributes of a Sidecar.
    from bathos.sidecar import Sidecar

__all__ = [
    "Attested",
    "CheckResult",
    "Classification",
    "Entry",
    "PushedGateConfig",
    "Problem",
    "Segment",
    "adjacent_sidecar",
    "check",
    "classify",
    "decode_attestation",
    "encode_attestation",
    "entry_digest",
    "entry_files",
    "gate_record",
    "load_config",
    "match_attestation",
    "parse_submit_command",
    "refusal_payload",
]

# ── Configuration (FR-9) ─────────────────────────────────────────────────────

_POLICIES = ("off", "warn", "refuse")
_CONFIG_KEYS = ("policy", "no_remote", "remote", "finding_dirs", "check_imports")
_ENV_POLICY = "BTH_PUSHED_POLICY"
_GIT_TIMEOUT_S = 30
_SCRIPT_SUFFIXES = (".py", ".sh", ".bash", ".slurm", ".R", ".jl")
_INTERPRETER_RE = re.compile(r"python(?:3(?:\.\d+)?)?|uv")
_INTERPRETER_PASSTHROUGH = {"run", "python", "python3"}
# Value-taking options of `bth run` (plus the value forms of its gate flags). Used only to find
# where the inner argv of a `bth run` segment starts.
_BTH_RUN_VALUE_OPTS = frozenset(
    {
        "--sidecar",
        "--campaign",
        "--campaign-id",
        "--deciding-check-for",
        "--bth-allow-unpushed-reason",
        "--bth-attest",
        "--bth-pristine-share",
        "--bth-pristine-root",
    }
)
_PY_VALUE_FLAGS = frozenset(
    {
        "-c",
        "-m",
        "-W",
        "-X",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--python",
        "-p",
        "--extra",
        "--group",
        "--only-group",
        "--no-group",
        "--package",
        "--from",
        "--index",
        "--default-index",
        "--index-url",
        "--extra-index-url",
        "--env-file",
        "--config-file",
        "--cache-dir",
        "--prerelease",
        "--resolution",
    }
)


@dataclass(frozen=True)
class PushedGateConfig:
    """The resolved `[run.pushed]` table and `BTH_PUSHED_POLICY` (FR-9)."""

    policy: str = "refuse"
    no_remote: str = "warn"
    remote: str = ""
    finding_dirs: tuple[str, ...] = ()
    check_imports: bool = True
    policy_source: str = "default"
    project_dir: Path | None = None
    advisories: tuple[str, ...] = ()


def _find_config_file(start: Path) -> Path | None:
    here = start if start.is_dir() else start.parent
    for d in (here, *here.parents):
        cand = d / ".bth.toml"
        if cand.is_file():
            return cand
    return None


def _normalise_finding_dir(value: str, cfg: Path) -> str:
    text = value.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text or text.startswith("/") or ".." in text.split("/"):
        raise PushedGateConfigError(
            f"{cfg}: [run.pushed].finding_dirs entry {value!r} must be a relative directory "
            "prefix with no '..' part"
        )
    return text


def load_config(start: Path) -> PushedGateConfig:
    """Read `[run.pushed]` from the nearest `.bth.toml` at or above `start`.

    `start` is the first entry file, or the cwd when there is none. An unknown key, a wrong
    type or an invalid `BTH_PUSHED_POLICY` raises `PushedGateConfigError`; a `.bth.toml` that
    is not valid TOML is skipped with an advisory, as the runner already tolerates one.
    """
    cfg_path = _find_config_file(Path(start))
    advisories: list[str] = []
    data: dict = {}
    project_dir: Path | None = None
    if cfg_path is not None:
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            project_dir = cfg_path.parent
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            advisories.append(f"{cfg_path}: skipped, not readable as TOML ({exc})")
            data = {}
            project_dir = None

    run = data.get("run", {})
    if not isinstance(run, dict):
        raise PushedGateConfigError(f"{cfg_path}: [run] must be a table")
    pushed = run.get("pushed", {})
    if not isinstance(pushed, dict):
        raise PushedGateConfigError(f"{cfg_path}: [run.pushed] must be a table")
    where = f"{cfg_path}: [run.pushed]" if cfg_path else "[run.pushed]"
    for key in pushed:
        if key not in _CONFIG_KEYS:
            raise PushedGateConfigError(
                f"{where} unknown key {key!r}; allowed keys: {', '.join(_CONFIG_KEYS)}"
            )

    policy = "refuse"
    policy_source = "default"
    if "policy" in pushed:
        policy = pushed["policy"]
        if not isinstance(policy, str) or policy not in _POLICIES:
            raise PushedGateConfigError(f"{where}.policy must be one of {_POLICIES}")
        policy_source = "config"

    no_remote = "warn"
    if "no_remote" in pushed:
        no_remote = pushed["no_remote"]
        if not isinstance(no_remote, str) or no_remote not in _POLICIES:
            raise PushedGateConfigError(f"{where}.no_remote must be one of {_POLICIES}")

    remote = ""
    if "remote" in pushed:
        remote = pushed["remote"]
        if not isinstance(remote, str):
            raise PushedGateConfigError(f"{where}.remote must be a string")

    finding_dirs: tuple[str, ...] = ()
    if "finding_dirs" in pushed:
        raw = pushed["finding_dirs"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise PushedGateConfigError(f"{where}.finding_dirs must be a list of strings")
        finding_dirs = tuple(_normalise_finding_dir(x, cfg_path or Path(".")) for x in raw)

    check_imports = True
    if "check_imports" in pushed:
        check_imports = pushed["check_imports"]
        if not isinstance(check_imports, bool):
            raise PushedGateConfigError(f"{where}.check_imports must be true or false")

    if _ENV_POLICY in os.environ:
        env_value = os.environ[_ENV_POLICY]
        if env_value not in _POLICIES:
            raise PushedGateConfigError(
                f"{_ENV_POLICY}={env_value!r} is invalid; must be one of {_POLICIES}"
            )
        policy = env_value
        policy_source = "env"

    return PushedGateConfig(
        policy=policy,
        no_remote=no_remote,
        remote=remote,
        finding_dirs=finding_dirs,
        check_imports=check_imports,
        policy_source=policy_source,
        project_dir=project_dir,
        advisories=tuple(advisories),
    )


# ── Entry files (FR-3 input, BLOCKER 2 rules 1-3) ───────────────────────────


@dataclass(frozen=True)
class Entry:
    """One entry file of an invocation and the sidecar its run will use.

    ``via_module`` marks a file found through `-m`: its closure roots start at the cwd.
    """

    path: Path
    sidecar: Path | None = None
    via_module: bool = False


def adjacent_sidecar(script: Path) -> Path | None:
    """The `<stem>.bth.toml` next to ``script`` when it exists, else None."""
    cand = script.with_name(script.stem + ".bth.toml")
    return cand if cand.is_file() else None


def _is_harness_adapter(path: Path) -> bool:
    adapters = Path(__file__).resolve().parent / "harness_adapters"
    try:
        path.resolve().relative_to(adapters)
    except ValueError:
        return False
    return True


def _module_file(name: str, cwd: Path) -> Path | None:
    """The local file a `-m` module resolves to under ``cwd``; a package gives its __main__."""
    if not name or name.split(".")[0] == "bathos":
        return None
    base = cwd.joinpath(*name.split("."))
    main = base / "__main__.py"
    if main.is_file():
        return main.resolve()
    py = base.with_suffix(".py")
    if py.is_file():
        return py.resolve()
    return None


def _scan_script(argv: list[str], cwd: Path) -> tuple[Path | None, Path | None]:
    """The script `_find_script_path` would return, and the `-m` module file met before it.

    Mirrors `runner._find_script_path` without importing `runner` (which imports duckdb).
    Two additions: `python3.<n>` counts as `python3`, also after `uv run`, and a `-m` module
    met before the script is reported.
    """
    if not argv:
        return None, None
    wrapped = _strip_wrapper_prefix(argv)
    if wrapped is not None:
        return _scan_script(wrapped, cwd)

    first = Path(argv[0]).name.lower()
    if not _INTERPRETER_RE.fullmatch(first):
        candidate = cwd / argv[0] if not Path(argv[0]).is_absolute() else Path(argv[0])
        if candidate.exists() and candidate.suffix == ".py":
            return candidate.resolve(), None
        return None, None

    module: Path | None = None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg.lower() in _INTERPRETER_PASSTHROUGH or _INTERPRETER_RE.fullmatch(arg.lower()):
            i += 1
            continue
        if arg in _PY_VALUE_FLAGS:
            if arg == "-m" and i + 1 < len(argv) and module is None:
                module = _module_file(argv[i + 1], cwd)
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        candidate = cwd / arg if not Path(arg).is_absolute() else Path(arg)
        if candidate.exists() and candidate.suffix == ".py":
            return candidate.resolve(), module
        return None, module
    return None, module


def entry_files(argv: Sequence[str], cwd: Path) -> list[Path]:
    """The entry files of one invocation, in order, without duplicates (BLOCKER 2 rules 1-3).

    1. The script `_find_script_path` would return.
    2. A `-m` module met before any script, when it resolves to a local file.
    3. With neither, every argv token that names an existing file with a script suffix.

    Files under the running package's `harness_adapters/` are never entry files; the rest of
    argv is then scanned by rule 3, so a harness run checks the harness file it is given.
    """
    cwd = Path(cwd)
    tokens = [str(a) for a in argv]
    script, module = _scan_script(tokens, cwd)
    found: list[Path] = []
    if script is not None and _is_harness_adapter(script):
        script = None
        # Rule 3 over the rest of argv: the adapter itself is not an entry file.
        rest = [t for t in tokens if not _names_adapter(t, cwd)]
        for tok in rest:
            p = cwd / tok if not Path(tok).is_absolute() else Path(tok)
            if p.is_file() and p.suffix in _SCRIPT_SUFFIXES:
                found.append(p.resolve())
        return _dedupe(found)
    if script is not None:
        found.append(script)
    if module is not None:
        found.append(module)
    if found:
        return _dedupe(found)
    for tok in tokens:
        p = cwd / tok if not Path(tok).is_absolute() else Path(tok)
        if p.is_file() and p.suffix in _SCRIPT_SUFFIXES:
            found.append(p.resolve())
    return _dedupe(found)


def _names_adapter(token: str, cwd: Path) -> bool:
    p = cwd / token if not Path(token).is_absolute() else Path(token)
    try:
        return p.exists() and _is_harness_adapter(p)
    except OSError:
        return False


def _dedupe(paths: Sequence[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p not in out:
            out.append(p)
    return out


# ── `bth submit` segments (BLOCKER 2) ───────────────────────────────────────


@dataclass(frozen=True)
class Segment:
    """One command of a `bth submit` line.

    For a `bth run` segment ``argv`` is the inner argv (what `bth run` receives as script path
    plus arguments); otherwise it is the segment's own tokens. ``sidecar`` and ``no_sidecar``
    are read from a `bth run` segment's options before its first `--`.
    """

    argv: tuple[str, ...]
    is_bth_run: bool
    sidecar: str = ""
    no_sidecar: bool = False


def _is_single_string(command: Sequence[str]) -> bool:
    return len(command) == 1 and any(ch in command[0] for ch in (" ", "\t", "\n", ";", "&", "|"))


def _split_raw(text: str) -> list[str]:
    """Split a shell line at unquoted newlines, `;`, `&&`, `||`, `|` and `&`.

    Backslash-newline continuations and unquoted `#` comments are removed first. The `&` of a
    redirection (`2>&1`, `>&`, `&>`) is not an operator. Quotes are kept for `shlex`.
    """
    segments: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(text)
    quote = ""
    word_start = True
    while i < n:
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(text[i + 1])
                i += 1
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            word_start = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            cur.append(ch)
            cur.append(text[i + 1])
            word_start = False
            i += 2
            continue
        if ch == "#" and word_start:
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "\n" or ch == ";":
            segments.append("".join(cur))
            cur = []
            word_start = True
            i += 1
            continue
        if ch == "&":
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < n else ""
            if prev in "<>" or nxt == ">":
                cur.append(ch)
                word_start = False
                i += 1
                continue
            segments.append("".join(cur))
            cur = []
            word_start = True
            i += 2 if nxt == "&" else 1
            continue
        if ch == "|":
            segments.append("".join(cur))
            cur = []
            word_start = True
            i += 2 if i + 1 < n and text[i + 1] == "|" else 1
            continue
        cur.append(ch)
        word_start = ch in " \t"
        i += 1
    segments.append("".join(cur))
    return [s for s in (seg.strip() for seg in segments) if s]


def _tokens_of(text: str) -> list[str]:
    try:
        return shlex.split(text, comments=False)
    except ValueError:
        # Unbalanced quotes: keep the raw segment as one token, so nothing is dropped silently.
        return [text]


def _bth_run_segment(tokens: list[str]) -> Segment:
    run_idx = _find_bth_run_idx(tokens)
    assert run_idx is not None
    sidecar = ""
    no_sidecar = False
    inner: list[str] = []
    i = run_idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            inner = tokens[i + 1 :]
            break
        if tok.startswith("--script-path"):
            if tok == "--script-path":
                inner = tokens[i + 1 :]
            else:
                inner = [tok.split("=", 1)[1], *tokens[i + 1 :]]
            break
        if tok == "--no-sidecar":
            no_sidecar = True
            i += 1
            continue
        if tok == "--sidecar":
            sidecar = tokens[i + 1] if i + 1 < len(tokens) else ""
            i += 2
            continue
        if tok.startswith("--sidecar="):
            sidecar = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in _BTH_RUN_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        inner = tokens[i:]
        break
    return Segment(
        argv=tuple(inner),
        is_bth_run=True,
        sidecar=sidecar,
        no_sidecar=no_sidecar,
    )


def parse_submit_command(command: Sequence[str]) -> list[Segment]:
    """Split a `bth submit` command into segments.

    A token-list command is one segment. A single-string command is split on its raw text (see
    `_split_raw`). A segment whose tokens hold a `bth run` becomes a `bth run` segment whose
    argv is the inner argv.
    """
    if _is_single_string(command):
        token_lists = [_tokens_of(seg) for seg in _split_raw(command[0])]
    else:
        token_lists = [list(command)] if command else []
    out: list[Segment] = []
    for toks in token_lists:
        if not toks:
            continue
        if _find_bth_run_idx(toks) is not None:
            out.append(_bth_run_segment(toks))
        else:
            out.append(Segment(argv=tuple(toks), is_bth_run=False))
    return out


# ── The decision table (FR-1, BLOCKER 3) ────────────────────────────────────


@dataclass(frozen=True)
class Classification:
    """`level` from the first matching row of the decision table; ``exempt_reason`` "" = none."""

    level: Literal["finding", "advisory", "none"]
    triggers: tuple[str, ...]
    exempt_reason: str


_FINDING_STAGES = frozenset({"validation", "ablation", "production"})


def _kind(sidecar: Sidecar) -> str:
    return str(getattr(sidecar.kind, "value", sidecar.kind))


def _stage_trigger(sc: Sidecar) -> bool:
    return bool(sc.stage_name_declared) and sc.gate_stage in _FINDING_STAGES


def _spike(sc: Sidecar) -> bool:
    return bool(sc.stage_name_declared) and sc.stage_name_raw == "spike"


def _in_finding_dir(entries: Sequence[Path], config: PushedGateConfig) -> bool:
    if not config.finding_dirs or config.project_dir is None:
        return False
    root = config.project_dir.resolve()
    for entry in entries:
        try:
            rel = Path(entry).resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        for prefix in config.finding_dirs:
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
    return False


def classify(
    *,
    sidecars: Sequence[Sidecar],
    entries: Sequence[Path],
    config: PushedGateConfig,
    campaign: str = "",
    deciding_check_for: str = "",
    override_reason: str = "",
) -> Classification:
    """Classify one invocation as `finding`, `advisory` or `none` (FR-1). Pure: no git, no catalog."""
    triggers: list[str] = []
    if any(_stage_trigger(sc) for sc in sidecars):
        triggers.append("stage")
    if campaign:
        triggers.append("campaign")
    if any(sc.parity_record for sc in sidecars):
        triggers.append("parity_record")
    if deciding_check_for:
        triggers.append("deciding_check")
    if _in_finding_dir(entries, config):
        triggers.append("finding_dir")
    if triggers:
        level: Literal["finding", "advisory", "none"] = "finding"
    else:
        advisory: list[str] = []
        for sc in sidecars:
            kind = _kind(sc)
            if kind == "benchmark":
                advisory.append("benchmark_sidecar")
            elif kind == "validation":
                advisory.append("validation_sidecar")
            elif kind == "experiment" and not sc.stage_name_declared and sc.outcomes:
                advisory.append("unstaged_outcomes")
        if advisory:
            triggers = advisory
            level = "advisory"
        elif any(_spike(sc) for sc in sidecars):
            triggers = ["spike_stage"]
            level = "advisory"
        else:
            return Classification(level="none", triggers=(), exempt_reason="")

    exempt = ""
    if override_reason.strip():
        exempt = f"cli:{override_reason.strip()}"
    elif any(_kind(sc) == "experiment" and _spike(sc) for sc in sidecars):
        exempt = "stage:spike"
    return Classification(level=level, triggers=tuple(triggers), exempt_reason=exempt)


# ── The git check (FR-2, FR-4, FR-12, FR-13; "A file is pushed only if ...") ─

_NO_REMOTE_NOTICE = (
    'note: pushed-gate: no remote-tracking ref confirms this code is pushed (no_remote = "warn"); '
    "running anyway"
)
_notice_printed = False


def emit_no_remote_notice() -> bool:
    """Print the one `no_remote` stderr line, at most once per process (FR-10). True if printed."""
    global _notice_printed
    if _notice_printed:
        return False
    _notice_printed = True
    print(_NO_REMOTE_NOTICE, file=sys.stderr)
    return True


@dataclass(frozen=True)
class Problem:
    """One reason the check does not pass. ``hint`` holds the commands that fix it."""

    kind: str
    path: str = ""
    repo: str = ""
    detail: str = ""
    hint: str = ""


@dataclass(frozen=True)
class CheckResult:
    status: Literal["passed", "warned", "refused", "no_remote", "off"]
    head_sha: str = ""
    branch: str = ""
    remote_ref: str = ""
    problems: tuple[Problem, ...] = ()
    untracked_unchecked: bool = False
    external_files: tuple[str, ...] = ()
    dynamic_sites: tuple[str, ...] = ()
    parse_errors: tuple[str, ...] = ()


class _GitError(Exception):
    """A git command failed or timed out. Never read as "pushed"."""


def _git(cwd: Path, args: Sequence[str], *, stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_LOCATION_ENV_VARS}
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            input=stdin,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            env=env,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise _GitError(f"git {args[0]} did not finish: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _toplevel(directory: Path) -> tuple[str, str]:
    """("ok", repo root) or ("outside", "") for a directory outside every repository."""
    rc, out, err = _git(directory, ["rev-parse", "--show-toplevel"])
    if rc == 0:
        return "ok", os.fsdecode(out).strip()
    if b"not a git repository" in err.lower():
        return "outside", ""
    raise _GitError((err or out).decode(errors="replace").strip() or f"git rc={rc}")


def _remote_refs(root: Path, remote: str) -> list[tuple[str, bool]]:
    pattern = "refs/remotes/" + (f"{remote}/" if remote else "")
    rc, out, err = _git(root, ["for-each-ref", "--format=%(refname)%00%(symref)", pattern])
    if rc != 0:
        raise _GitError(err.decode(errors="replace").strip() or f"for-each-ref rc={rc}")
    return _parse_refs(out)


def _parse_refs(out: bytes) -> list[tuple[str, bool]]:
    refs: list[tuple[str, bool]] = []
    for line in os.fsdecode(out).splitlines():
        if not line:
            continue
        name, _, symref = line.partition("\0")
        refs.append((name, bool(symref)))
    return refs


def _remote_name(config: PushedGateConfig, remote_ref: str) -> str:
    if config.remote:
        return config.remote
    if remote_ref.startswith("refs/remotes/"):
        return remote_ref[len("refs/remotes/") :].split("/", 1)[0]
    return "origin"


def _push_hint(remote: str, branch: str, head: str) -> str:
    if branch:
        return f"git commit\ngit push -u {remote} {branch}"
    return f"git branch <new-branch> {head}\ngit push -u {remote} <new-branch>"


def _gitlink_walk(root: Path, head: str) -> list[Problem]:
    """Each superproject HEAD gitlink must equal the child's HEAD, up to the top (FR-12)."""
    problems: list[Problem] = []
    child, child_head = root, head
    for _ in range(64):
        rc, out, _err = _git(child, ["rev-parse", "--show-superproject-working-tree"])
        if rc != 0:
            raise _GitError("rev-parse --show-superproject-working-tree failed")
        sup = os.fsdecode(out).strip()
        if not sup:
            break
        sup_path = Path(sup)
        rel = os.path.relpath(child, sup_path).replace(os.sep, "/")
        rc, lout, lerr = _git(sup_path, ["ls-tree", "-z", "HEAD", "--", rel])
        if rc != 0:
            raise _GitError(lerr.decode(errors="replace").strip() or f"ls-tree rc={rc}")
        gitlink = ""
        for entry in os.fsdecode(lout).split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[0] == "160000" and path == rel:
                gitlink = parts[2]
        if gitlink != child_head:
            problems.append(
                Problem(
                    kind="gitlink_mismatch",
                    path=rel,
                    repo=str(child),
                    detail=f"superproject {sup} records {gitlink or 'no gitlink'}, "
                    f"submodule HEAD is {child_head}",
                    hint=(
                        f"commit and push {rel} (in {child}), then commit the updated gitlink "
                        f"in {sup} and push it"
                    ),
                )
            )
            break
        rc, sup_head_out, _ = _git(sup_path, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
        if rc != 0:
            problems.append(
                Problem(
                    kind="gitlink_mismatch",
                    path=rel,
                    repo=str(child),
                    detail=f"superproject {sup} has no HEAD commit",
                    hint=f"commit and push {sup} so its gitlink can be checked",
                )
            )
            break
        child, child_head = sup_path, os.fsdecode(sup_head_out).strip()
    return problems


@dataclass
class _GroupOutcome:
    top: str
    head: str = ""
    branch: str = ""
    remote_ref: str = ""
    no_remote: bool = False
    problems: list[Problem] | None = None


def _check_group(
    top: str,
    files: Mapping[Path, str],
    *,
    config: PushedGateConfig,
    on_host: bool,
    cwd_only: bool,
) -> tuple[_GroupOutcome, bool]:
    """Steps 3 to 7 for one repository. Returns the outcome and whether step 7 ran."""
    root = Path(top)
    out = _GroupOutcome(top=top, problems=[])
    problems = out.problems
    assert problems is not None
    rc, head_out, _ = _git(root, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
    head = os.fsdecode(head_out).strip() if rc == 0 else ""
    rc, br_out, _ = _git(root, ["symbolic-ref", "-q", "--short", "HEAD"])
    branch = os.fsdecode(br_out).strip() if rc == 0 else ""
    refs = _remote_refs(root, config.remote)
    shared = [name for name, sym in refs if not sym]
    out.head, out.branch = head, branch
    remote = _remote_name(config, shared[0] if shared else "")
    no_remote = (not head) or (not shared)
    out.no_remote = no_remote

    if no_remote:
        if on_host:
            problems.append(
                Problem(
                    kind="unverifiable",
                    repo=top,
                    detail="no_remote",
                    hint=(
                        "this host cannot confirm the push (no commit or no remote-tracking ref "
                        "here); submit the run with bth submit so its attestation carries the check"
                    ),
                )
            )
    else:
        # Step 4: compare each file's bytes with HEAD's blob.
        if files:
            rels = [os.path.relpath(f, root).replace(os.sep, "/") for f in files]
            rc, lout, lerr = _git(root, ["ls-tree", "-z", head, "--", *rels])
            if rc != 0:
                raise _GitError(lerr.decode(errors="replace").strip() or f"ls-tree rc={rc}")
            tracked: dict[str, str] = {}
            for entry in os.fsdecode(lout).split("\0"):
                if not entry:
                    continue
                meta, _, path = entry.partition("\t")
                parts = meta.split()
                if len(parts) == 3:
                    tracked[path] = parts[2]
            paths = [str(f) for f in files]
            rc, hout, herr = _git(
                root,
                ["hash-object", "--stdin-paths"],
                stdin=("\n".join(paths) + "\n").encode(),
            )
            digests = os.fsdecode(hout).split()
            if rc != 0 or len(digests) != len(paths):
                raise _GitError(herr.decode(errors="replace").strip() or "hash-object failed")
            for f, rel, digest in zip(files, rels, digests, strict=True):
                if rel not in tracked:
                    rc_i, _, _ = _git(root, ["check-ignore", "-q", "--", rel])
                    if rc_i == 0:
                        hint = (
                            f"{rel} is git-ignored. Add it with `git add -f -- {rel}` only if it is "
                            "source; otherwise pass --bth-allow-unpushed-reason '<why>' or set "
                            "check_imports = false under [run.pushed] (a generated module such as "
                            "_version.py should not be force-added)"
                        )
                    else:
                        hint = f"git add -- {rel}\n" + _push_hint(remote, branch, head)
                    problems.append(
                        Problem(kind="untracked", path=str(f), repo=top, detail=rel, hint=hint)
                    )
                elif tracked[rel] != digest:
                    problems.append(
                        Problem(
                            kind="modified",
                            path=str(f),
                            repo=top,
                            detail=rel,
                            hint=f"git add -- {rel}\n" + _push_hint(remote, branch, head),
                        )
                    )
        # Step 5: HEAD itself must be contained in a pushed remote-tracking ref.
        rc, cout, cerr = _git(
            root,
            [
                "for-each-ref",
                "--contains",
                head,
                "--format=%(refname)%00%(symref)",
                "refs/remotes/" + (f"{config.remote}/" if config.remote else ""),
            ],
        )
        if rc != 0:
            raise _GitError(cerr.decode(errors="replace").strip() or f"for-each-ref rc={rc}")
        containing = [name for name, sym in _parse_refs(cout) if not sym]
        if not containing:
            hint = _push_hint(remote, branch, head)
            if branch:
                hint += f"\ngit fetch {remote}"
            rc_s, sh_out, _ = _git(root, ["rev-parse", "--is-shallow-repository"])
            if rc_s == 0 and os.fsdecode(sh_out).strip() == "true":
                hint += (
                    "\ngit fetch --unshallow  # shallow clone: HEAD may be pushed but not fetched"
                )
            problems.append(
                Problem(
                    kind="head_not_pushed",
                    repo=top,
                    detail=branch or f"detached at {head}",
                    hint=hint,
                )
            )
        else:
            out.remote_ref = containing[0]

    # Step 6: a submodule's HEAD must match each superproject's gitlink.
    if head:
        problems.extend(_gitlink_walk(root, head))

    # Step 7: a run with no entry file must have no tracked changes.
    ran_step7 = False
    if cwd_only and not no_remote:
        ran_step7 = True
        # --no-optional-locks: a read-only status that never refreshes the index.
        rc, sout, serr = _git(
            root, ["--no-optional-locks", "status", "--porcelain", "--untracked-files=no"]
        )
        if rc != 0:
            raise _GitError(serr.decode(errors="replace").strip() or f"status rc={rc}")
        dirty = os.fsdecode(sout).strip()
        if dirty:
            problems.append(
                Problem(
                    kind="dirty_tree",
                    repo=top,
                    detail=dirty,
                    hint="commit the tracked changes shown by `git status --short`, then push\n"
                    + _push_hint(remote, branch, head),
                )
            )
    return out, ran_step7


def _outside_problem(path: Path, on_host: bool) -> Problem:
    if on_host:
        return Problem(
            kind="unverifiable",
            path=str(path),
            detail="outside_repo",
            hint="this host has no git repository for the script; submit it with bth submit "
            "so its attestation carries the check",
        )
    return Problem(
        kind="outside_repo",
        path=str(path),
        hint="move the script into a git repository, commit it and push it",
    )


def _closure_roots(entry: Entry, cwd: Path, base: Path, repo_top: str | None) -> list[Path]:
    roots: list[Path] = []
    if entry.via_module:
        roots.append(cwd)
    roots.append(entry.path.parent)
    try:
        discovered, _names = _discover_python_source_roots(base)
    except OSError:
        discovered = []
    roots.extend(discovered)
    roots.extend([base, base / "src", base / "scripts"])
    if repo_top:
        top = Path(repo_top)
        roots.extend([top, top / "src", top / "scripts"])
    seen: set[Path] = set()
    out: list[Path] = []
    for r in roots:
        try:
            key = r.resolve()
        except OSError:
            continue
        if key in seen or not key.is_dir():
            continue
        seen.add(key)
        out.append(key)
    return out


def check(
    entries: Sequence[Entry],
    *,
    cwd: Path,
    config: PushedGateConfig,
    level: str,
    on_host: bool,
) -> CheckResult:
    """Run the pushed check for one invocation (FR-2, FR-4, FR-13).

    Call it only for a finding or advisory run that is not exempt. ``policy = off`` and
    ``level = none`` make no git call. ``on_host`` is true on a compute or remote host, where
    ``no_remote`` and outside-repo cases become ``unverifiable`` problems instead.
    """
    if level == "none":
        return CheckResult(status="passed")
    if config.policy == "off":
        return CheckResult(status="off")
    cwd = Path(cwd)
    problems: list[Problem] = []
    roles: dict[Path, str] = {}
    dynamic: set[str] = set()
    parse_errors: set[str] = set()
    dir_cache: dict[str, tuple[str, str]] = {}

    def toplevel_of(directory: Path) -> tuple[str, str]:
        key = str(directory)
        if key not in dir_cache:
            dir_cache[key] = _toplevel(directory)
        return dir_cache[key]

    # 1. Files: each entry, its sidecar, and (when check_imports) its import closure.
    for entry in entries:
        ep = entry.path.resolve()
        roles[ep] = "entry"
        if entry.sidecar is not None and entry.sidecar.is_file():
            roles.setdefault(entry.sidecar.resolve(), "sidecar")
        if not config.check_imports:
            continue
        repo_top = None
        try:
            status, top = toplevel_of(ep.parent)
            repo_top = top if status == "ok" else None
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(ep), detail=str(exc)))
        base = _base_dir(ep)
        closure = compute_closure(
            [ep], roots=_closure_roots(entry, cwd, base, repo_top), follow_imports=True
        )
        for f in closure.files:
            roles.setdefault(f, "import")
        dynamic.update(closure.dynamic_sites)
        parse_errors.update(closure.parse_errors)

    # 2. Group by repository of each file's own directory.
    groups: dict[str, dict[Path, str]] = {}
    external: list[str] = []
    for f, role in roles.items():
        try:
            status, top = toplevel_of(f.parent)
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(f), detail=str(exc)))
            continue
        if status == "outside":
            if role == "import":
                external.append(str(f))
            else:
                problems.append(_outside_problem(f, on_host))
            continue
        groups.setdefault(top, {})[f] = role

    # 3. No entry file: the only group is the cwd's repository.
    cwd_only = not entries
    cwd_outside = False
    if cwd_only:
        try:
            status, top = toplevel_of(cwd)
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(cwd), detail=str(exc)))
            status, top = "error", ""
        if status == "ok":
            groups.setdefault(top, {})
        elif status == "outside":
            cwd_outside = True

    # 4. Per-repository checks.
    outcomes: list[_GroupOutcome] = []
    untracked_unchecked = False
    no_remote_seen = cwd_outside and on_host is False
    if cwd_outside and on_host:
        problems.append(
            Problem(
                kind="unverifiable",
                path=str(cwd),
                detail="outside_repo",
                hint="this host has no git repository for the run; submit it with bth submit "
                "so its attestation carries the check",
            )
        )
    for top, files in groups.items():
        try:
            outcome, ran7 = _check_group(
                top, files, config=config, on_host=on_host, cwd_only=cwd_only and not files
            )
        except _GitError as exc:
            problems.append(Problem(kind="git_error", repo=top, detail=str(exc)))
            continue
        outcomes.append(outcome)
        problems.extend(outcome.problems or [])
        untracked_unchecked = untracked_unchecked or ran7
        if outcome.no_remote and not on_host:
            no_remote_seen = True

    primary = next((o for o in outcomes if o.head), outcomes[0] if outcomes else None)

    # 5. The outcome table (FR-1 level, policy, no_remote).
    if problems:
        status = "refused" if (config.policy == "refuse" and level == "finding") else "warned"
        if config.policy == "warn":
            status = "warned"
    elif no_remote_seen:
        if config.no_remote == "refuse":
            status = (
                ("refused" if config.policy == "refuse" else "warned")
                if level == "finding"
                else "warned"
            )
        else:
            status = "no_remote"
    else:
        status = "passed"

    return CheckResult(
        status=status,  # type: ignore[arg-type]
        head_sha=primary.head if primary else "",
        branch=primary.branch if primary else "",
        remote_ref=primary.remote_ref if primary else "",
        problems=tuple(problems),
        untracked_unchecked=untracked_unchecked,
        external_files=tuple(sorted(external)),
        dynamic_sites=tuple(sorted(dynamic)),
        parse_errors=tuple(sorted(parse_errors)),
    )


def _base_dir(script: Path) -> Path:
    """The base of a script: nearest `.bth.toml`, else nearest `.git` or `.myxcel_provenance.json`,
    else the script's own directory."""
    here = script.resolve().parent
    chain = (here, *here.parents)
    for d in chain:
        if (d / ".bth.toml").is_file():
            return d
    for d in chain:
        if (d / ".git").exists() or (d / ".myxcel_provenance.json").is_file():
            return d
    return here


# ── Attestation (FR-7; the digest is computed without git) ──────────────────


def _digest_roots(entry: Entry, cwd: Path, base: Path) -> list[Path]:
    return _closure_roots(entry, cwd, base, None)


def entry_digest(entry: Entry, *, cwd: Path, config: PushedGateConfig) -> tuple[str, str]:
    """(entry relpath, SHA-256) over the entry, its effective sidecar and its closure under the base.

    The digest is SHA-256 over, for each digest file in sorted relpath order,
    ``relpath + "\\0" + sha256(bytes) + "\\n"``. Relpaths are relative to the base. The closure
    is included only when ``config.check_imports`` is true, so both sides must share the config.
    """
    ep = entry.path.resolve()
    base = _base_dir(ep)
    files: dict[Path, None] = {ep: None}
    if entry.sidecar is not None and entry.sidecar.is_file():
        files[entry.sidecar.resolve()] = None
    if config.check_imports:
        closure = compute_closure([ep], roots=_digest_roots(entry, cwd, base))
        for f in closure.files:
            if f.is_relative_to(base):
                files[f] = None
    items = sorted((os.path.relpath(f, base).replace(os.sep, "/"), f) for f in files)
    body = "".join(f"{rel}\0{hashlib.sha256(f.read_bytes()).hexdigest()}\n" for rel, f in items)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return os.path.relpath(ep, base).replace(os.sep, "/"), digest


@dataclass(frozen=True)
class Attested:
    digest: str
    level: str
    status: str
    reason: str
    head_sha: str


_ATT_LEVELS = frozenset({"finding", "advisory"})
_ATT_STATUSES = frozenset({"passed", "warned", "exempt", "no_remote", "off"})
_STATUS_WEAKNESS = ("warned", "no_remote", "off", "exempt", "passed")


def encode_attestation(entries: Mapping[str, Attested]) -> str:
    """``v1:`` + base64url (no padding) of zlib-compressed JSON (FR-7 transport)."""
    payload = {
        "v": 1,
        "entries": {
            rel: {
                "digest": a.digest,
                "level": a.level,
                "status": a.status,
                "reason": a.reason,
                "head_sha": a.head_sha,
            }
            for rel, a in sorted(entries.items())
        },
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii").rstrip("=")
    return "v1:" + body


def decode_attestation(value: str) -> dict[str, Attested] | None:
    """The attested entries, or None when the value is malformed or not version 1."""
    if not isinstance(value, str) or not value.startswith("v1:"):
        return None
    body = value[3:]
    try:
        raw = zlib.decompress(base64.urlsafe_b64decode((body + "=" * (-len(body) % 4)).encode()))
        data = json.loads(raw)
    except (ValueError, zlib.error, TypeError):
        return None
    if not isinstance(data, dict) or type(data.get("v")) is not int or data.get("v") != 1:
        return None
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, dict):
        return None
    out: dict[str, Attested] = {}
    for rel, item in raw_entries.items():
        if not isinstance(rel, str) or not isinstance(item, dict):
            return None
        fields = [item.get(k) for k in ("digest", "level", "status", "reason", "head_sha")]
        if not all(isinstance(x, str) for x in fields):
            return None
        digest, level, status, reason, head_sha = fields
        if level not in _ATT_LEVELS or status not in _ATT_STATUSES:
            return None
        out[rel] = Attested(
            digest=digest, level=level, status=status, reason=reason, head_sha=head_sha
        )
    return out


def _status_accepted_for_finding(status: str, config: PushedGateConfig) -> bool:
    if status in ("passed", "exempt"):
        return True
    if status == "no_remote":
        return config.no_remote != "refuse"
    if status in ("warned", "off"):
        return config.policy != "refuse"
    return False


def match_attestation(
    value: str,
    entries: Sequence[Entry],
    *,
    cwd: Path,
    level: str,
    config: PushedGateConfig,
) -> dict[str, Attested] | None:
    """The matching attested entries, or None: every entry must match on digest and level.

    A finding run needs an attested `finding` entry whose status the consumer's own settings
    accept; an advisory run accepts any attested entry. Any mismatch, error or missing entry
    returns None, so an error never turns into a skip.
    """
    if level not in ("finding", "advisory"):
        return None
    decoded = decode_attestation(value)
    if decoded is None or not entries:
        return None
    matched: dict[str, Attested] = {}
    for entry in entries:
        try:
            rel, digest = entry_digest(entry, cwd=cwd, config=config)
        except OSError:
            return None
        att = decoded.get(rel)
        if att is None or att.digest != digest:
            return None
        if level == "finding" and (
            att.level != "finding" or not _status_accepted_for_finding(att.status, config)
        ):
            return None
        matched[rel] = att
    return matched


# ── Record and refusal (FR-10, FR-11) ───────────────────────────────────────


def _head_match(head_sha: str, node_sha: str, node_sha_source: str) -> str:
    if head_sha and node_sha:
        if head_sha == node_sha:
            return "verified" if node_sha_source == "git" else "claimed"
        return "differs"
    return "none"


def _problem_dict(p: Problem) -> dict:
    return {"kind": p.kind, "path": p.path, "repo": p.repo, "detail": p.detail, "hint": p.hint}


def gate_record(
    classification: Classification,
    config: PushedGateConfig,
    *,
    result: CheckResult | None = None,
    attested: Mapping[str, Attested] | None = None,
    node_sha: str = "",
    node_sha_source: str = "",
) -> dict:
    """The `metadata["pushed_gate"]` fields for one decision (FR-10).

    Pass ``result`` for a local check, ``attested`` for a skip, or neither for an exempt run
    or `policy = off` (the record then says ``exempt`` or ``off``).
    """
    if result is not None and attested is not None:
        raise ValueError("gate_record takes a local result or an attestation, not both")
    problems: list[dict] = []
    external: list[str] = []
    dynamic: list[str] = []
    parse: list[str] = []
    untracked_unchecked = False
    branch = remote_ref = ""
    if result is not None:
        status = result.status
        head_sha = result.head_sha
        branch = result.branch
        remote_ref = result.remote_ref
        checked_by = "local"
        problems = [_problem_dict(p) for p in result.problems]
        untracked_unchecked = result.untracked_unchecked
        external = list(result.external_files)
        dynamic = list(result.dynamic_sites)
        parse = list(result.parse_errors)
    elif attested:
        chosen = None
        for want in _STATUS_WEAKNESS:
            for att in attested.values():
                if att.status == want:
                    chosen = att
                    break
            if chosen is not None:
                break
        assert chosen is not None
        status = chosen.status
        head_sha = chosen.head_sha
        checked_by = "attestation"
    else:
        status = "exempt" if classification.exempt_reason else "off"
        head_sha = ""
        checked_by = "local"
    return {
        "v": 1,
        "level": classification.level,
        "status": status,
        "triggers": list(classification.triggers),
        "exempt_reason": classification.exempt_reason,
        "policy": config.policy,
        "policy_source": config.policy_source,
        "head_sha": head_sha,
        "node_sha": node_sha,
        "branch": branch,
        "remote_ref": remote_ref,
        "checked_by": checked_by,
        "head_match": _head_match(head_sha, node_sha, node_sha_source),
        "problems": problems,
        "untracked_unchecked": untracked_unchecked,
        "external_files": external,
        "dynamic_sites": dynamic,
        "parse_errors": parse,
    }


_OVERRIDE_LINE = "To run once with a recorded reason, pass --bth-allow-unpushed-reason '<why>'."


def refusal_payload(record: dict) -> dict:
    """The JSON-ready refusal: ``error_code``, ``error``, ``resolution_hint``, ``pushed_gate``."""
    problems = list(record.get("problems") or [])
    kinds = sorted({str(p.get("kind", "")) for p in problems})
    hints: list[str] = []
    for p in problems:
        for line in str(p.get("hint", "")).splitlines():
            if line and line not in hints:
                hints.append(line)
    if any(k != "attestation_conflict" for k in kinds):
        hints.append(_OVERRIDE_LINE)
    return {
        "error_code": "unpushed_run_code",
        "error": "run refused by the pushed-branch gate: "
        + (", ".join(kinds) or "no problem recorded"),
        "resolution_hint": "\n".join(hints),
        "pushed_gate": record,
    }
