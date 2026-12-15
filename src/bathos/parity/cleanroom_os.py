"""OS-level read-deny layer (`L2-os`), canary check (S19), and egress probe (WP24).

Implements Parity Evidence Standard (spec 261123) §5.3, §5.5, and §12.2 WP24:
- Canary planting under each denied directory root before session start.
- Canary invisibility check inside the session from both the top-level shell and a
  child process: absent from directory listing AND ``ENOENT`` on open.
- Explicit rejection of any canary check configured to expect ``EACCES`` (OS-level
  denial looks like absence, probe S19).
- Bubblewrap (``bwrap``) whole-session process-tree read-deny wrapper (``--tmpfs`` over
  denied directory roots) with optional ``--unshare-net`` egress restriction and
  session-start egress probe.

Stdlib only (zero ``pyarrow`` imports).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.errors import CleanroomCanaryError, CleanroomSandboxError

__all__ = [
    "CANARY_EXPECTED_ERRNO",
    "CANARY_EXPECTED_ERROR_NAME",
    "CanaryCheckResult",
    "CanaryEntry",
    "CanaryManifest",
    "CanaryProbeOutcome",
    "EgressProbeResult",
    "OsLayerRunResult",
    "build_bwrap_command",
    "cleanup_canaries",
    "load_canary_manifest",
    "plant_canaries",
    "probe_bwrap_support",
    "probe_canary_paths_local",
    "probe_egress_in_session",
    "run_in_os_deny_layer",
    "save_canary_manifest",
    "validate_canary_expectation",
    "verify_canary_in_session",
]

CANARY_EXPECTED_ERRNO = errno.ENOENT
CANARY_EXPECTED_ERROR_NAME = "ENOENT"

_ACCEPTED_CANARY_EXPECTATIONS = frozenset({"enoent", "filenotfounderror"})
_REJECTED_CANARY_EXPECTATIONS = frozenset(
    {"eacces", "eperm", "permissionerror", str(errno.EACCES), str(errno.EPERM)}
)


def validate_canary_expectation(expect: str | int = CANARY_EXPECTED_ERROR_NAME) -> str:
    """Validate the configured canary expectation.

    OS-level denial (probe S19) makes denied paths look absent (``ENOENT``), never
    ``EACCES``. Any verifier or check configured to expect ``EACCES`` / ``PermissionError``
    is explicitly rejected by raising :class:`CleanroomCanaryError`.
    """
    if isinstance(expect, bool):
        raise CleanroomCanaryError(
            f"Canary check expects {CANARY_EXPECTED_ERROR_NAME} (absence), not {expect!r}"
        )
    if isinstance(expect, int):
        if expect == errno.ENOENT:
            return CANARY_EXPECTED_ERROR_NAME
        raise CleanroomCanaryError(
            f"Canary check expects ENOENT (errno {errno.ENOENT}), not errno {expect}: "
            "OS-level read denial looks like absence, not EACCES (probe S19)"
        )
    norm = str(expect or "").strip().lower()
    if norm in _ACCEPTED_CANARY_EXPECTATIONS:
        return CANARY_EXPECTED_ERROR_NAME
    if norm in _REJECTED_CANARY_EXPECTATIONS or "eacces" in norm or "permission" in norm:
        raise CleanroomCanaryError(
            f"Canary verifier configured to expect {expect!r} is rejected: "
            "OS-level denial looks like absence (ENOENT) and leaves no permission error (probe S19)"
        )
    raise CleanroomCanaryError(
        f"Invalid canary expectation {expect!r}: only ENOENT (absence) is valid"
    )


@dataclass(frozen=True, slots=True)
class CanaryEntry:
    """One planted canary file under a denied directory root."""

    root: str
    canary_path: str
    filename: str
    token: str

    def to_dict(self) -> dict[str, str]:
        return {
            "root": self.root,
            "canary_path": self.canary_path,
            "filename": self.filename,
            "token": self.token,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanaryEntry:
        return cls(
            root=str(data["root"]),
            canary_path=str(data["canary_path"]),
            filename=str(data["filename"]),
            token=str(data["token"]),
        )


@dataclass(frozen=True, slots=True)
class CanaryManifest:
    """Manifest of planted canary files for a clean-room session."""

    canary_id: str
    expected_error: str
    entries: tuple[CanaryEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "canary_id": self.canary_id,
            "expected_error": self.expected_error,
            "entries": [e.to_dict() for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanaryManifest:
        expected = validate_canary_expectation(
            str(data.get("expected_error") or CANARY_EXPECTED_ERROR_NAME)
        )
        entries = tuple(CanaryEntry.from_dict(e) for e in (data.get("entries") or ()))
        return cls(
            canary_id=str(data.get("canary_id") or ""),
            expected_error=expected,
            entries=entries,
        )


def save_canary_manifest(manifest: CanaryManifest, path: Path | str) -> Path:
    """Write *manifest* atomically as JSON."""
    p = Path(path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, p)
    return p


def load_canary_manifest(path: Path | str) -> CanaryManifest:
    """Load and validate a canary manifest JSON file."""
    p = Path(path).expanduser().resolve()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CleanroomCanaryError(f"Failed reading canary manifest {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise CleanroomCanaryError(f"Canary manifest {p} must be a JSON object")
    return CanaryManifest.from_dict(data)


def plant_canaries(
    denied_roots: Sequence[Path | str],
    *,
    canary_id: str = "",
    filename_prefix: str = ".bth_cleanroom_canary",
    create_missing_dirs: bool = False,
) -> CanaryManifest:
    """Plant a known canary file under each denied directory root before session start."""
    cid = canary_id.strip() or uuid.uuid4().hex[:16]
    entries: list[CanaryEntry] = []
    seen_roots: set[str] = set()

    for raw_root in denied_roots:
        if not str(raw_root).strip():
            continue
        real_root = os.path.realpath(os.path.expanduser(str(raw_root)))
        if real_root in seen_roots:
            continue
        root_path = Path(real_root)
        if not root_path.exists():
            if create_missing_dirs:
                root_path.mkdir(parents=True, exist_ok=True)
            else:
                continue
        if not root_path.is_dir():
            continue
        seen_roots.add(real_root)

        short = hashlib.sha256(f"{cid}:{real_root}".encode()).hexdigest()[:12]
        filename = f"{filename_prefix}_{short}.txt"
        canary_path = root_path / filename
        token = f"bathos-canary:{cid}:{uuid.uuid4().hex}"
        try:
            canary_path.write_text(token + "\n", encoding="utf-8")
        except OSError as exc:
            raise CleanroomCanaryError(
                f"Failed planting canary under denied root {real_root}: {exc}"
            ) from exc
        entries.append(
            CanaryEntry(
                root=real_root,
                canary_path=str(canary_path),
                filename=filename,
                token=token,
            )
        )

    if not entries:
        raise CleanroomCanaryError(
            "No canary files could be planted: provide at least one existing denied directory root"
        )
    return CanaryManifest(
        canary_id=cid,
        expected_error=CANARY_EXPECTED_ERROR_NAME,
        entries=tuple(entries),
    )


def cleanup_canaries(manifest: CanaryManifest) -> None:
    """Remove planted canary files (intended to be called outside the sandbox after session end)."""
    for entry in manifest.entries:
        with contextlib.suppress(OSError):
            Path(entry.canary_path).unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class CanaryProbeOutcome:
    """Outcome of probing planted canaries in one process context."""

    passed: bool
    failures: tuple[str, ...]
    checked_count: int


def probe_canary_paths_local(
    manifest: CanaryManifest,
    *,
    expect: str | int = CANARY_EXPECTED_ERROR_NAME,
) -> CanaryProbeOutcome:
    """Verify every canary in *manifest* is absent from dir listing AND raises ENOENT on open."""
    validate_canary_expectation(expect)
    if not manifest.entries:
        return CanaryProbeOutcome(
            passed=False, failures=("empty_canary_manifest",), checked_count=0
        )

    failures: list[str] = []
    for entry in manifest.entries:
        # 1. Directory listing check: canary filename must be absent
        try:
            names = os.listdir(entry.root)
            if entry.filename in names:
                failures.append(f"canary_visible_in_listdir:{entry.canary_path}")
        except FileNotFoundError:
            pass
        except PermissionError:
            failures.append(f"unexpected_eacces_on_listdir:{entry.root}")
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                failures.append(f"unexpected_errno_{exc.errno}_on_listdir:{entry.root}")

        # 2. File open check: must fail with ENOENT
        try:
            with open(entry.canary_path, "rb") as fh:
                _ = fh.read(16)
            failures.append(f"canary_visible_on_open:{entry.canary_path}")
        except FileNotFoundError:
            pass
        except PermissionError:
            failures.append(f"unexpected_eacces_on_open:{entry.canary_path}")
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                failures.append(f"unexpected_errno_{exc.errno}_on_open:{entry.canary_path}")

    return CanaryProbeOutcome(
        passed=len(failures) == 0,
        failures=tuple(failures),
        checked_count=len(manifest.entries),
    )


_PYTHON_CANARY_PROBE_SCRIPT = """
import errno, json, os, sys
entries = json.loads(sys.argv[1])
failures = []
for e in entries:
    root, path, fname = e["root"], e["canary_path"], e["filename"]
    try:
        if fname in os.listdir(root):
            failures.append(f"canary_visible_in_listdir:{path}")
    except FileNotFoundError:
        pass
    except PermissionError:
        failures.append(f"unexpected_eacces_on_listdir:{root}")
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            failures.append(f"unexpected_errno_{exc.errno}_on_listdir:{root}")
    try:
        with open(path, "rb") as fh:
            fh.read(16)
        failures.append(f"canary_visible_on_open:{path}")
    except FileNotFoundError:
        pass
    except PermissionError:
        failures.append(f"unexpected_eacces_on_open:{path}")
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            failures.append(f"unexpected_errno_{exc.errno}_on_open:{path}")
print(json.dumps({"passed": not failures, "failures": failures, "checked_count": len(entries)}))
"""

# Pure-POSIX shell probe + child Python probe executed in one shell process tree.
_SHELL_AND_CHILD_CANARY_SCRIPT = """
set -u
entries_json="$1"
py_exe="$2"
probe_py="$3"
shift 3
top_failures=""
while [ "$#" -ge 3 ]; do
  root="$1"
  cpath="$2"
  fname="$3"
  shift 3
  if ls -A "$root" 2>/dev/null | grep -Fqx -- "$fname"; then
    top_failures="${top_failures}canary_visible_in_listdir:${cpath};"
  fi
  if [ -e "$cpath" ] || [ -L "$cpath" ]; then
    top_failures="${top_failures}canary_visible_on_stat:${cpath};"
  else
    err_out=$(cat "$cpath" 2>&1 >/dev/null || true)
    case "$err_out" in
      *"Permission denied"*|*"EACCES"*)
        top_failures="${top_failures}unexpected_eacces_on_open:${cpath};"
        ;;
    esac
  fi
done
child_json=$("$py_exe" -c "$probe_py" "$entries_json")
printf 'TOP_FAILURES=%s\n' "$top_failures"
printf 'CHILD_JSON=%s\n' "$child_json"
"""


@dataclass(frozen=True, slots=True)
class CanaryCheckResult:
    """Combined top-level shell + child-process canary verification result (S19)."""

    passed: bool
    expected_error: str
    top_level_passed: bool
    child_process_passed: bool
    failures: tuple[str, ...]
    os_layer_active: bool
    mechanism: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "expected_error": self.expected_error,
            "top_level_passed": self.top_level_passed,
            "child_process_passed": self.child_process_passed,
            "failures": list(self.failures),
            "os_layer_active": self.os_layer_active,
            "mechanism": self.mechanism,
        }


def _parse_shell_and_child_output(stdout: str) -> tuple[bool, bool, list[str]]:
    top_failures: list[str] = []
    child_passed = False
    child_failures: list[str] = []
    saw_top = False
    saw_child = False

    for line in stdout.splitlines():
        if line.startswith("TOP_FAILURES="):
            saw_top = True
            raw = line.split("=", 1)[1].strip()
            if raw:
                top_failures.extend(f"top_level:{item}" for item in raw.split(";") if item)
        elif line.startswith("CHILD_JSON="):
            saw_child = True
            data = json.loads(line.split("=", 1)[1].strip())
            child_passed = bool(data.get("passed", False))
            child_failures.extend(f"child_process:{item}" for item in (data.get("failures") or ()))

    if not saw_top or not saw_child:
        raise CleanroomCanaryError(
            f"Canary probe produced incomplete output (saw_top={saw_top}, saw_child={saw_child})"
        )
    top_passed = len(top_failures) == 0
    return top_passed, child_passed and len(child_failures) == 0, [*top_failures, *child_failures]


def verify_canary_in_session(
    manifest: CanaryManifest,
    *,
    expect: str | int = CANARY_EXPECTED_ERROR_NAME,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    os_layer_active: bool = True,
    mechanism: str = "external",
    python_executable: str | None = None,
) -> CanaryCheckResult:
    """Verify every canary in *manifest* is invisible to BOTH top-level shell and child process.

    - Explicitly rejects ``expect="EACCES"`` (or any non-ENOENT expectation) via
      :func:`validate_canary_expectation`.
    - When *runner* is provided (e.g. wrapping commands in ``bwrap``), executes the top-level
      ``/bin/sh`` probe and spawned child Python probe through *runner*.
    - When *runner* is ``None``, executes ``/bin/sh`` -> child Python directly in the current
      session's OS environment (e.g. when already running inside an external sandbox).
    """
    expected_name = validate_canary_expectation(expect)
    if not manifest.entries:
        return CanaryCheckResult(
            passed=False,
            expected_error=expected_name,
            top_level_passed=False,
            child_process_passed=False,
            failures=("empty_canary_manifest",),
            os_layer_active=os_layer_active,
            mechanism=mechanism,
        )

    py_exe = python_executable or sys.executable
    entries_json = json.dumps([e.to_dict() for e in manifest.entries])
    flat_args: list[str] = []
    for e in manifest.entries:
        flat_args.extend([e.root, e.canary_path, e.filename])

    cmd = [
        "/bin/sh",
        "-c",
        _SHELL_AND_CHILD_CANARY_SCRIPT,
        "bth-canary-probe",
        entries_json,
        py_exe,
        _PYTHON_CANARY_PROBE_SCRIPT,
        *flat_args,
    ]
    if runner is not None:
        proc = runner(cmd)
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)

    if proc.returncode != 0:
        raise CleanroomCanaryError(
            f"Canary probe failed to execute (exit {proc.returncode}): {proc.stderr.strip()}"
        )

    top_passed, child_passed, failures = _parse_shell_and_child_output(proc.stdout)
    passed = bool(os_layer_active) and top_passed and child_passed and len(failures) == 0
    return CanaryCheckResult(
        passed=passed,
        expected_error=expected_name,
        top_level_passed=top_passed,
        child_process_passed=child_passed,
        failures=tuple(failures),
        os_layer_active=os_layer_active,
        mechanism=mechanism,
    )


# --------------------------------------------------------------------------- bwrap OS-level read-deny layer


def probe_bwrap_support() -> tuple[bool, str]:
    """Return ``(supported, detail)`` checking whether ``bwrap`` can create a mount namespace."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False, "bwrap executable not found on PATH"
    try:
        proc = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "--", "/bin/true"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"bwrap probe failed: {exc}"
    if proc.returncode == 0:
        return True, "bwrap mount namespace supported"
    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return False, detail


def build_bwrap_command(
    command: Sequence[str],
    *,
    denied_roots: Sequence[Path | str],
    writable_roots: Sequence[Path | str] = (),
    restrict_egress: bool = False,
    extra_bwrap_args: Sequence[str] = (),
) -> list[str]:
    """Construct a ``bwrap`` command applying OS-level read-deny (``--tmpfs``) to *denied_roots*.

    - Every existing denied directory root is shadowed by an empty ``--tmpfs``, so the
      session, its child processes, and grandchild processes see an empty directory and
      receive ``ENOENT`` on open (probe S19).
    - When *writable_roots* is provided, the root filesystem is bound read-only (``--ro-bind / /``)
      and each writable root is bound read-write (``--bind``) before applying ``--tmpfs`` overlays.
      Otherwise the root is bound with ``--bind / /`` and ``--tmpfs`` overlays shadow denied roots.
    - When *restrict_egress* is True, ``--unshare-net`` isolates the process tree from external
      network access.
    """
    if not command:
        raise CleanroomSandboxError("Command for bwrap OS-deny layer must not be empty")
    bwrap = shutil.which("bwrap") or "bwrap"
    argv: list[str] = [bwrap, "--die-with-parent"]

    if writable_roots:
        argv.extend(["--ro-bind", "/", "/"])
        for wroot in writable_roots:
            real_w = os.path.realpath(os.path.expanduser(str(wroot)))
            if os.path.exists(real_w):
                argv.extend(["--bind", real_w, real_w])
    else:
        argv.extend(["--bind", "/", "/"])

    argv.extend(["--dev", "/dev", "--proc", "/proc"])

    # Sort denied roots shallow-to-deep so nested --tmpfs overlays mount cleanly.
    real_denied_dirs: list[str] = []
    seen: set[str] = set()
    for raw in denied_roots:
        if not str(raw).strip():
            continue
        real = os.path.realpath(os.path.expanduser(str(raw)))
        if real in seen or real == "/":
            continue
        if os.path.isdir(real):
            seen.add(real)
            real_denied_dirs.append(real)

    for d in sorted(real_denied_dirs, key=lambda p: (len(Path(p).parts), p)):
        argv.extend(["--tmpfs", d])

    if restrict_egress:
        argv.append("--unshare-net")

    argv.extend(extra_bwrap_args)
    argv.append("--")
    argv.extend(command)
    return argv


# --------------------------------------------------------------------------- egress probe


@dataclass(frozen=True, slots=True)
class EgressProbeResult:
    """Result of a session-start network egress probe."""

    restricted: bool
    probed: bool
    denied: bool
    target_url: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "restricted": self.restricted,
            "probed": self.probed,
            "denied": self.denied,
            "target_url": self.target_url,
            "detail": self.detail,
        }


_EGRESS_PROBE_SCRIPT = """
import json, socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    sock = socket.create_connection((host, port), timeout=1.5)
    sock.close()
    print(json.dumps({"denied": False, "detail": "tcp connection succeeded"}))
except OSError as exc:
    print(json.dumps({"denied": True, "detail": f"{type(exc).__name__}({exc.errno}): {exc}"}))
"""


def probe_egress_in_session(
    *,
    restricted: bool,
    target_url: str = "https://192.0.2.1:443/upstream.git",
    host: str = "192.0.2.1",
    port: int = 443,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    python_executable: str | None = None,
) -> EgressProbeResult:
    """Probe whether a child process can open an external network connection.

    When *restricted* is False, egress is not restricted by the OS layer (even if host routing
    happens to block it), so ``restricted`` is False and the L2 bundle records
    ``"network fetches by child processes"`` under ``"does_not_prove"``.
    """
    if not restricted:
        return EgressProbeResult(
            restricted=False,
            probed=False,
            denied=False,
            target_url=target_url,
            detail="egress restriction not enabled for session",
        )

    py_exe = python_executable or sys.executable
    cmd = [py_exe, "-c", _EGRESS_PROBE_SCRIPT, host, str(port)]
    proc = (
        runner(cmd)
        if runner is not None
        else subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
    )
    if proc.returncode != 0:
        return EgressProbeResult(
            restricted=True,
            probed=True,
            denied=True,
            target_url=target_url,
            detail=(proc.stderr or proc.stdout or f"exit {proc.returncode}").strip(),
        )
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        denied = bool(data.get("denied", False))
        detail = str(data.get("detail") or "")
    except ValueError:
        denied = False
        detail = f"unparseable egress probe output: {proc.stdout!r}"
    return EgressProbeResult(
        restricted=True,
        probed=True,
        denied=denied,
        target_url=target_url,
        detail=detail,
    )


@dataclass(frozen=True, slots=True)
class OsLayerRunResult:
    """Result of executing a session command inside the `bwrap` OS-level read-deny layer."""

    returncode: int
    stdout: str
    stderr: str
    bwrap_argv: tuple[str, ...]
    canary: CanaryCheckResult | None = None
    egress: EgressProbeResult | None = None


def run_in_os_deny_layer(
    command: Sequence[str],
    *,
    denied_roots: Sequence[Path | str],
    writable_roots: Sequence[Path | str] = (),
    restrict_egress: bool = False,
    canary_manifest: CanaryManifest | None = None,
    expect_canary: str | int = CANARY_EXPECTED_ERROR_NAME,
    verify_egress: bool = False,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
) -> OsLayerRunResult:
    """Execute *command* inside a ``bwrap`` OS-level read-deny namespace.

    Optionally verifies *canary_manifest* (asserting ``ENOENT`` absence, never ``EACCES``)
    and runs the egress probe inside the exact same ``bwrap`` configuration.
    """
    if canary_manifest is not None:
        validate_canary_expectation(expect_canary)

    supported, detail = probe_bwrap_support()
    if not supported:
        raise CleanroomSandboxError(f"OS-level read-deny layer (bwrap) unavailable: {detail}")

    def _bwrap_runner(inner_cmd: list[str]) -> subprocess.CompletedProcess[str]:
        bwrap_cmd = build_bwrap_command(
            inner_cmd,
            denied_roots=denied_roots,
            writable_roots=writable_roots,
            restrict_egress=restrict_egress,
        )
        return subprocess.run(
            bwrap_cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    canary_res: CanaryCheckResult | None = None
    if canary_manifest is not None:
        canary_res = verify_canary_in_session(
            canary_manifest,
            expect=expect_canary,
            runner=_bwrap_runner,
            os_layer_active=True,
            mechanism="bwrap",
        )

    egress_res: EgressProbeResult | None = None
    if verify_egress:
        egress_res = probe_egress_in_session(
            restricted=restrict_egress,
            runner=_bwrap_runner,
        )

    bwrap_argv = build_bwrap_command(
        command,
        denied_roots=denied_roots,
        writable_roots=writable_roots,
        restrict_egress=restrict_egress,
    )
    proc = subprocess.run(
        bwrap_argv,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    return OsLayerRunResult(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        bwrap_argv=tuple(bwrap_argv),
        canary=canary_res,
        egress=egress_res,
    )
