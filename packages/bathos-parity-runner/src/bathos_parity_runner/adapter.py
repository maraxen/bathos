"""Adapter manifest validation and target adapters (cli, python_callable, http, wasm)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cisternal_core.compare.protocol import decode_npy_raw, decode_string_npz_payload

from bathos_parity_runner.extractors import WasmBinaryError, parse_wasm_module
from bathos_parity_runner.npy_writer import StdlibArray

VALID_ADAPTER_KINDS = frozenset({"cli", "python_callable", "http", "wasm"})
VALID_WASM_ENGINES = frozenset({"wasmtime", "node", "browser", "auto"})
VALID_OUTPUT_FORMATS = frozenset({"json", "npy", "npz", "csv", "tsv", "regex"})
_WASM_INPUT_METADATA_KEYS = frozenset(
    {"cell_id", "axis_value", "input_id", "input_slice", "precision"}
)


class AdapterManifestError(ValueError):
    """Raised when an adapter manifest is malformed or unsupported."""


class AdapterExecutionError(RuntimeError):
    """Raised when invoking a target adapter fails or times out."""


@dataclass(frozen=True)
class ParsedAdapter:
    """Validated adapter manifest configuration."""

    kind: str
    instrumentation: str
    timeout_s: float
    target: dict[str, Any]
    io_spec: dict[str, Any]
    env_spec: dict[str, Any]
    knobs: dict[str, Any] | None
    manifest_sha256: str
    raw: dict[str, Any]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _wasm_section(adapter: ParsedAdapter | Mapping[str, Any]) -> Mapping[str, Any]:
    raw = adapter.raw if isinstance(adapter, ParsedAdapter) else adapter
    sec = raw.get("wasm")
    return sec if isinstance(sec, Mapping) else {}


def _wasm_normalize_flags(raw_flags: Any) -> list[str]:
    if raw_flags is None:
        return []
    if isinstance(raw_flags, str):
        return shlex.split(raw_flags)
    if isinstance(raw_flags, (list, tuple)):
        out: list[str] = []
        for item in raw_flags:
            if isinstance(item, (dict, list, bool)):
                raise AdapterManifestError(
                    f"wasm flags entries must be scalar strings, got {item!r}"
                )
            out.append(str(item))
        return out
    raise AdapterManifestError(
        f"wasm flags must be a list or string, got {type(raw_flags).__name__}"
    )


def _resolve_wasm_module_path(
    target: Mapping[str, Any],
    wasm_sec: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
) -> Path | None:
    raw = (
        target.get("wasm_path")
        or target.get("module")
        or target.get("module_path")
        or wasm_sec.get("wasm_path")
        or wasm_sec.get("module")
        or wasm_sec.get("module_path")
    )
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return p.resolve()


def _resolve_executable_token(token: str, *, base_dir: Path | None = None) -> str | None:
    tok = token.strip()
    if not tok:
        return None
    if os.path.isabs(tok) or "/" in tok or tok.endswith((".py", ".js", ".mjs", ".sh")):
        cand = Path(tok).expanduser()
        if not cand.is_absolute() and base_dir is not None:
            cand = base_dir / cand
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand.resolve())
        return None
    found = shutil.which(tok)
    if found and Path(found).is_file() and os.access(found, os.X_OK):
        return str(Path(found).resolve())
    return None


def _candidate_home_dirs() -> list[Path]:
    homes = [Path.home()]
    try:
        pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        if pw_home not in homes:
            homes.append(pw_home)
    except KeyError:
        pass
    return homes


def _find_node_binary() -> str | None:
    found = shutil.which("node")
    if found and Path(found).is_file():
        return str(Path(found).resolve())
    path_env = os.environ.get("PATH", "").strip()
    if not path_env:
        return None
    nvm_bin = os.environ.get("NVM_BIN", "").strip()
    if nvm_bin:
        cand = Path(nvm_bin) / "node"
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand.resolve())
    for home_dir in _candidate_home_dirs():
        nvm_root = home_dir / ".nvm" / "versions" / "node"
        if nvm_root.is_dir():
            for cand in sorted(nvm_root.glob("*/bin/node"), reverse=True):
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand.resolve())
    for sys_cand in (Path("/usr/local/bin/node"), Path("/usr/bin/node")):
        if sys_cand.is_file() and os.access(sys_cand, os.X_OK):
            return str(sys_cand.resolve())
    return None


def _find_wasmtime_binary() -> str | None:
    found = shutil.which("wasmtime")
    if found and Path(found).is_file():
        return str(Path(found).resolve())
    path_env = os.environ.get("PATH", "").strip()
    if not path_env:
        return None
    for home_dir in _candidate_home_dirs():
        home_cand = home_dir / ".wasmtime" / "bin" / "wasmtime"
        if home_cand.is_file() and os.access(home_cand, os.X_OK):
            return str(home_cand.resolve())
    return None


def _infer_engine_from_binary(binary_path: str) -> str:
    name = Path(binary_path).name.lower()
    if "node" in name:
        return "node"
    if any(tok in name for tok in ("browser", "chromium", "chrome", "firefox", "playwright")):
        return "browser"
    return "wasmtime"


def resolve_wasm_engine(
    adapter: ParsedAdapter,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve the configured WASM engine binary (wasmtime, node, browser, or auto)."""
    target = adapter.target
    wasm_sec = _wasm_section(adapter)
    requested = str(target.get("engine") or wasm_sec.get("engine") or "wasmtime").strip().lower()
    flags = _wasm_normalize_flags(target.get("flags") or wasm_sec.get("flags"))

    explicit_bin = (
        target.get("engine_binary")
        or target.get("engine_path")
        or wasm_sec.get("engine_binary")
        or wasm_sec.get("engine_path")
        or adapter.env_spec.get("engine_binary")
    )
    if isinstance(explicit_bin, str) and explicit_bin.strip():
        resolved = _resolve_executable_token(explicit_bin, base_dir=base_dir)
        if resolved is None:
            return {
                "engine": requested,
                "requested_engine": requested,
                "binary": None,
                "argv_prefix": [],
                "flags": flags,
                "found": False,
                "error": "failed:missing_engine",
                "error_detail": f"Configured WASM engine_binary {explicit_bin!r} not found",
            }
        concrete = _infer_engine_from_binary(resolved) if requested == "auto" else requested
        return {
            "engine": concrete,
            "requested_engine": requested,
            "binary": resolved,
            "argv_prefix": [resolved],
            "flags": flags,
            "found": True,
            "error": None,
            "error_detail": "",
        }

    if requested == "browser":
        raw_browser = (
            target.get("browser_cmd")
            or target.get("browser_driver")
            or target.get("driver")
            or wasm_sec.get("browser_cmd")
            or wasm_sec.get("browser_driver")
            or wasm_sec.get("driver")
            or adapter.env_spec.get("browser_cmd")
            or os.environ.get("BTH_WASM_BROWSER_CMD")
        )
        cmd_tokens: list[str] = []
        if isinstance(raw_browser, list) and raw_browser:
            cmd_tokens = [str(x) for x in raw_browser]
        elif isinstance(raw_browser, str) and raw_browser.strip():
            cmd_tokens = shlex.split(raw_browser)
        if not cmd_tokens:
            return {
                "engine": "browser",
                "requested_engine": "browser",
                "binary": None,
                "argv_prefix": [],
                "flags": flags,
                "found": False,
                "error": "failed:missing_engine",
                "error_detail": "Headless browser runner is not configured (set target.browser_cmd)",
            }
        resolved_head = _resolve_executable_token(cmd_tokens[0], base_dir=base_dir)
        if resolved_head is None:
            return {
                "engine": "browser",
                "requested_engine": "browser",
                "binary": None,
                "argv_prefix": [],
                "flags": flags,
                "found": False,
                "error": "failed:missing_engine",
                "error_detail": f"Configured browser runner {cmd_tokens[0]!r} not found",
            }
        fixed_tail: list[str] = []
        for tok in cmd_tokens[1:]:
            if not os.path.isabs(tok) and base_dir is not None and (base_dir / tok).exists():
                fixed_tail.append(str((base_dir / tok).resolve()))
            else:
                fixed_tail.append(tok)
        return {
            "engine": "browser",
            "requested_engine": "browser",
            "binary": resolved_head,
            "argv_prefix": [resolved_head, *fixed_tail],
            "flags": flags,
            "found": True,
            "error": None,
            "error_detail": "",
        }

    if requested == "node":
        node_bin = _find_node_binary()
        if node_bin is None:
            return {
                "engine": "node",
                "requested_engine": "node",
                "binary": None,
                "argv_prefix": [],
                "flags": flags,
                "found": False,
                "error": "failed:missing_engine",
                "error_detail": "Node.js binary not found on PATH or ~/.nvm",
            }
        return {
            "engine": "node",
            "requested_engine": "node",
            "binary": node_bin,
            "argv_prefix": [node_bin],
            "flags": flags,
            "found": True,
            "error": None,
            "error_detail": "",
        }

    if requested == "wasmtime":
        wt_bin = _find_wasmtime_binary()
        if wt_bin is None:
            return {
                "engine": "wasmtime",
                "requested_engine": "wasmtime",
                "binary": None,
                "argv_prefix": [],
                "flags": flags,
                "found": False,
                "error": "failed:missing_engine",
                "error_detail": "wasmtime CLI binary not found on PATH or ~/.wasmtime/bin",
            }
        return {
            "engine": "wasmtime",
            "requested_engine": "wasmtime",
            "binary": wt_bin,
            "argv_prefix": [wt_bin],
            "flags": flags,
            "found": True,
            "error": None,
            "error_detail": "",
        }

    if requested == "auto":
        wt_bin = _find_wasmtime_binary()
        if wt_bin is not None:
            return {
                "engine": "wasmtime",
                "requested_engine": "auto",
                "binary": wt_bin,
                "argv_prefix": [wt_bin],
                "flags": flags,
                "found": True,
                "error": None,
                "error_detail": "",
            }
        node_bin = _find_node_binary()
        if node_bin is not None:
            return {
                "engine": "node",
                "requested_engine": "auto",
                "binary": node_bin,
                "argv_prefix": [node_bin],
                "flags": flags,
                "found": True,
                "error": None,
                "error_detail": "",
            }
        return {
            "engine": "auto",
            "requested_engine": "auto",
            "binary": None,
            "argv_prefix": [],
            "flags": flags,
            "found": False,
            "error": "failed:missing_engine",
            "error_detail": "Neither wasmtime nor node binary found for WASM auto engine",
        }

    raise AdapterManifestError(f"Unsupported WASM engine: {requested!r}")


def resolve_target_executable_sha256(adapter: ParsedAdapter, base_dir: Path | None = None) -> str:
    """Compute a deterministic 64-hex executable/target digest for G06/G25 provenance."""
    target = adapter.target
    explicit = target.get("executable_sha256")
    if isinstance(explicit, str) and re.fullmatch(r"[0-9a-f]{64}", explicit):
        return explicit

    if adapter.kind == "wasm":
        wasm_file = _resolve_wasm_module_path(target, _wasm_section(adapter), base_dir=base_dir)
        if wasm_file is not None and wasm_file.is_file():
            return _sha256_file(wasm_file)
    elif adapter.kind == "cli":
        cmd = _cli_base_argv(target, base_dir=base_dir)
        for token in cmd:
            cand = Path(token)
            if not cand.is_absolute() and base_dir is not None:
                rel = base_dir / cand
                if rel.is_file():
                    cand = rel
            if cand.is_file() and cand != Path(sys.executable):
                return _sha256_file(cand)
        if cmd:
            resolved = shutil.which(cmd[0])
            if resolved and Path(resolved).is_file():
                return _sha256_file(Path(resolved))
    elif adapter.kind == "python_callable":
        ep = str(target.get("callable") or target.get("entrypoint") or "")
        mod_name = ep.split(":", 1)[0] if ":" in ep else ep.rsplit(".", 1)[0]
        if base_dir is not None:
            for rel_cand in (
                base_dir / f"{mod_name.replace('.', '/')}.py",
                base_dir / "src" / f"{mod_name.replace('.', '/')}.py",
            ):
                if rel_cand.is_file():
                    return _sha256_file(rel_cand)
        return hashlib.sha256(f"python_callable:{ep}".encode()).hexdigest()

    return hashlib.sha256(
        json.dumps({"kind": adapter.kind, "target": target}, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _cli_base_argv(target: Mapping[str, Any], *, base_dir: Path | None = None) -> list[str]:
    argv_raw = target.get("argv")
    if isinstance(argv_raw, list) and argv_raw:
        cmd = [str(x) for x in argv_raw]
    else:
        exe = target.get("executable")
        if isinstance(exe, list) and exe:
            cmd = [str(x) for x in exe]
        elif isinstance(exe, str) and exe.strip():
            cmd = [exe.strip()]
        else:
            raise AdapterManifestError("cli adapter requires target.executable or target.argv")
    if base_dir is not None:
        fixed: list[str] = []
        for idx, tok in enumerate(cmd):
            if idx <= 1 and not os.path.isabs(tok) and ("/" in tok or tok.endswith(".py")):
                cand = base_dir / tok
                if cand.exists():
                    fixed.append(str(cand.resolve()))
                    continue
            fixed.append(tok)
        return fixed
    return cmd


def load_adapter_manifest(path: Path | str) -> ParsedAdapter:
    """Load and validate an adapter manifest TOML (or JSON) file."""
    p = Path(path)
    raw_bytes = p.read_bytes()
    manifest_sha = hashlib.sha256(raw_bytes).hexdigest()
    if p.suffix == ".json":
        raw = json.loads(raw_bytes.decode("utf-8"))
    else:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    if not isinstance(raw, dict):
        raise AdapterManifestError("Adapter manifest root must be a table/object")
    return parse_adapter_manifest(raw, manifest_sha256=manifest_sha)


#: Written by the python_callable child: the file of the function it calls.
ENTRY_FILE_NAME = ".parity_run_entry.json"
#: Written by the same child after the call: the state of the declared frameworks.
RUNTIME_FILE_NAME = ".parity_run_runtime.json"


def target_in_folder(adapter: ParsedAdapter, folder: Path) -> bool:
    """Whether the relative program, module or file that *adapter* names is in *folder*."""
    if adapter.kind == "python_callable":
        ep = str(adapter.target.get("callable") or adapter.target.get("entrypoint") or "")
        top = re.split(r"[.:]", ep, maxsplit=1)[0]
        return (folder / f"{top}.py").is_file() or (folder / top).is_dir()
    if adapter.kind == "cli":
        named = _cli_base_argv(adapter.target)[:2]
        files = [t for t in named if not os.path.isabs(t) and ("/" in t or t.endswith(".py"))]
        return any((folder / t).exists() for t in files)
    if adapter.kind == "wasm":
        file = _resolve_wasm_module_path(adapter.target, _wasm_section(adapter), base_dir=folder)
        return file is not None and file.is_file()
    return False


def parse_adapter_manifest(
    raw: Mapping[str, Any],
    *,
    manifest_sha256: str = "",
) -> ParsedAdapter:
    """Validate an in-memory adapter manifest mapping."""
    raw_adapter_sec = raw.get("adapter")
    adapter_sec: Mapping[str, Any] = (
        raw_adapter_sec if isinstance(raw_adapter_sec, Mapping) else raw
    )
    kind = str(adapter_sec.get("kind") or "").strip()
    if kind not in VALID_ADAPTER_KINDS:
        raise AdapterManifestError(
            f"adapter.kind must be one of {sorted(VALID_ADAPTER_KINDS)}, got {kind!r}"
        )

    instrumentation = str(adapter_sec.get("instrumentation") or "black_box").strip()
    timeout_raw = adapter_sec.get("timeout_s", 60.0)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, (int, float))
        or timeout_raw <= 0
    ):
        raise AdapterManifestError(f"adapter.timeout_s must be > 0, got {timeout_raw!r}")

    target_raw = raw.get("target")
    if isinstance(target_raw, Mapping):
        target = dict(target_raw)
    elif kind == "wasm" and isinstance(raw.get("wasm"), Mapping):
        target = {}
    else:
        raise AdapterManifestError("Adapter manifest requires a [target] table")

    if kind == "cli":
        _cli_base_argv(target)
    elif kind == "python_callable":
        ep = target.get("callable") or target.get("entrypoint")
        if not isinstance(ep, str) or not ep.strip():
            raise AdapterManifestError(
                "python_callable adapter requires target.callable / entrypoint"
            )
    elif kind == "http":
        url = target.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise AdapterManifestError("http adapter requires http(s):// target.url")
    elif kind == "wasm":
        wasm_sec = _wasm_section(raw)
        if _resolve_wasm_module_path(target, wasm_sec) is None:
            raise AdapterManifestError("wasm adapter requires target.wasm_path (or wasm.wasm_path)")
        engine = str(target.get("engine") or wasm_sec.get("engine") or "wasmtime").strip().lower()
        if engine not in VALID_WASM_ENGINES:
            raise AdapterManifestError(
                f"wasm engine must be one of {sorted(VALID_WASM_ENGINES)}, got {engine!r}"
            )
        _wasm_normalize_flags(target.get("flags") or wasm_sec.get("flags"))

    io_raw = raw.get("io")
    io_spec = dict(io_raw) if isinstance(io_raw, Mapping) else {}
    out_fmt = str(io_spec.get("output_format") or "json").strip().lower()
    if out_fmt not in VALID_OUTPUT_FORMATS:
        raise AdapterManifestError(
            f"io.output_format must be one of {sorted(VALID_OUTPUT_FORMATS)}, got {out_fmt!r}"
        )
    io_spec["output_format"] = out_fmt
    if out_fmt == "regex" and not isinstance(io_spec.get("pattern"), str):
        raise AdapterManifestError("io.output_format='regex' requires io.pattern")
    dims = io_spec.get("input_dims")
    if dims is not None and not (
        isinstance(dims, Mapping)
        and all(isinstance(v, str) and re.fullmatch(r".+\.\d+", v) for v in dims.values())
    ):
        raise AdapterManifestError(
            "io.input_dims names measured input axes, <registry dimension> = \"<input>.<axis>\", "
            f"for example items = \"x.0\"; got {dims!r}"
        )

    env_raw = raw.get("env")
    env_spec = dict(env_raw) if isinstance(env_raw, Mapping) else {}

    knobs_raw = raw.get("knobs")
    if knobs_raw is None:
        knobs_raw = adapter_sec.get("knobs")
    knobs: dict[str, Any] | None = None
    if isinstance(knobs_raw, list):
        knobs = {str(k): {"flag": f"--{str(k).replace('_', '-')}"} for k in knobs_raw}
    elif isinstance(knobs_raw, Mapping):
        knobs = {str(k): v for k, v in knobs_raw.items()}

    if not manifest_sha256:
        manifest_sha256 = hashlib.sha256(
            json.dumps(dict(raw), sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    return ParsedAdapter(
        kind=kind,
        instrumentation=instrumentation,
        timeout_s=float(timeout_raw),
        target=target,
        io_spec=io_spec,
        env_spec=env_spec,
        knobs=knobs,
        manifest_sha256=manifest_sha256,
        raw=dict(raw),
    )


def capture_foreign_env(adapter: ParsedAdapter, *, base_dir: Path | None = None) -> dict[str, Any]:
    """Capture host platform and foreign [env] version_cmd output without external deps."""
    uname = os.uname()
    versions: list[dict[str, Any]] = []
    raw_cmds: list[Any] = []
    if "version_cmd" in adapter.env_spec:
        raw_cmds.append(adapter.env_spec["version_cmd"])
    extra_cmds = adapter.env_spec.get("version_cmds")
    if isinstance(extra_cmds, list):
        raw_cmds.extend(extra_cmds)

    for item in raw_cmds:
        if isinstance(item, list):
            argv = [str(x) for x in item]
        elif isinstance(item, str):
            argv = shlex.split(item)
        else:
            argv = [str(item)]
        if not argv:
            continue
        try:
            proc = subprocess.run(
                argv,
                cwd=str(base_dir) if base_dir is not None else None,
                capture_output=True,
                text=True,
                timeout=min(10.0, adapter.timeout_s),
                check=False,
            )
            versions.append(
                {
                    "cmd": argv,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            versions.append({"cmd": argv, "error": str(exc)})

    exe_sha = resolve_target_executable_sha256(adapter, base_dir=base_dir)
    base_env: dict[str, Any] = {
        "schema_version": 1,
        "kind": "standalone_foreign_env",
        "adapter_kind": adapter.kind,
        "instrumentation": adapter.instrumentation,
        "target_name": str(adapter.target.get("name") or ""),
        "executable_sha256": exe_sha,
        "platform": {
            "sysname": uname.sysname,
            "machine": uname.machine,
            "release": uname.release,
            "python_version": sys.version.split()[0],
        },
        "version_outputs": versions,
        "env_completeness": "complete",
    }

    if adapter.kind == "wasm":
        wasm_sec = _wasm_section(adapter)
        wasm_file = _resolve_wasm_module_path(adapter.target, wasm_sec, base_dir=base_dir)
        wasm_sha = (
            _sha256_file(wasm_file)
            if wasm_file is not None and wasm_file.is_file()
            else "failed:missing_wasm"
        )
        engine_info = resolve_wasm_engine(adapter, base_dir=base_dir)
        flags = list(engine_info["flags"])

        if not engine_info["found"]:
            err_token = str(engine_info.get("error") or "failed:missing_engine")
            engine_binary = err_token
            engine_version = err_token
            engine_sha = err_token
        else:
            engine_binary = str(engine_info["binary"])
            engine_sha = _sha256_file(Path(engine_binary))
            engine_version = ""
            if versions:
                for v_rec in versions:
                    if v_rec.get("returncode") == 0 and (
                        v_rec.get("stdout") or v_rec.get("stderr")
                    ):
                        engine_version = str(v_rec.get("stdout") or v_rec.get("stderr")).strip()
                        break
            if not engine_version:
                probe_cmd = [*engine_info["argv_prefix"], "--version"]
                try:
                    proc = subprocess.run(
                        probe_cmd,
                        cwd=str(base_dir) if base_dir is not None else None,
                        capture_output=True,
                        text=True,
                        timeout=min(10.0, adapter.timeout_s),
                        check=False,
                    )
                    versions.append(
                        {
                            "cmd": probe_cmd,
                            "returncode": proc.returncode,
                            "stdout": proc.stdout.strip(),
                            "stderr": proc.stderr.strip(),
                        }
                    )
                    if proc.returncode == 0:
                        out_txt = (proc.stdout.strip() or proc.stderr.strip()).splitlines()
                        engine_version = out_txt[0].strip() if out_txt else "failed:empty_version"
                    else:
                        engine_version = f"failed:version_exit_{proc.returncode}"
                except (OSError, subprocess.TimeoutExpired) as exc:
                    versions.append({"cmd": probe_cmd, "error": str(exc)})
                    engine_version = f"failed:{type(exc).__name__}"

        if engine_binary.startswith("failed:"):
            completeness = engine_binary
        elif wasm_sha.startswith("failed:"):
            completeness = wasm_sha
        elif engine_version.startswith("failed:"):
            completeness = engine_version
        else:
            completeness = "complete"

        wasm_group = {
            "status": "captured" if completeness == "complete" else completeness,
            "engine": str(engine_info["engine"]),
            "engine_version": engine_version,
            "engine_binary": engine_binary,
            "engine_sha256": engine_sha,
            "wasm_sha256": wasm_sha,
            "flags": flags,
        }
        base_env.update(
            {
                "engine": wasm_group["engine"],
                "engine_version": engine_version,
                "engine_binary": engine_binary,
                "engine_sha256": engine_sha,
                "wasm_sha256": wasm_sha,
                "flags": flags,
                "wasm": wasm_group,
                "groups": {"wasm": wasm_group},
                "env_completeness": completeness,
            }
        )

    return base_env


def _coerce_parsed_scalar(raw: str | None) -> Any:
    if raw is None:
        return None
    val = raw.strip()
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        if "." not in val and "e" not in low:
            return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _extract_dotted(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            raise AdapterExecutionError(f"Output path {dotted!r} not found in JSON output")
    return cur


def _decode_npz_bytes_stdlib(npz_bytes: bytes) -> dict[str, Any]:
    import zipfile

    out: dict[str, Any] = {}
    with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
        names = sorted(zf.namelist())
        offsets_bases = {m[: -len(".offsets.npy")] for m in names if m.endswith(".offsets.npy")}
        for base in sorted(offsets_bases):
            off_k = f"{base}.offsets.npy"
            utf_k = f"{base}.utf8.npy"
            if utf_k in names:
                mini = io.BytesIO()
                with zipfile.ZipFile(mini, "w", compression=zipfile.ZIP_STORED) as mz:
                    mz.writestr(off_k, zf.read(off_k))
                    mz.writestr(utf_k, zf.read(utf_k))
                out[base] = decode_string_npz_payload(mini.getvalue(), name=base)
        for member in names:
            if member.endswith((".offsets.npy", ".utf8.npy")):
                continue
            if member.endswith(".npy"):
                name = member[:-4]
                dtype, shape, raw_arr = decode_npy_raw(zf.read(member))
                out[name] = StdlibArray(shape=shape, dtype=dtype, raw_bytes=raw_arr)
    return out


def parse_adapter_output(
    raw_bytes: bytes,
    io_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Parse raw stdout/file/HTTP output bytes into named array/scalar values."""
    fmt = str(io_spec.get("output_format") or "json").lower()
    field_map = io_spec.get("fields") or io_spec.get("array_paths")

    if fmt == "npy":
        dtype, shape, raw_arr = decode_npy_raw(raw_bytes)
        name = str(io_spec.get("output_name") or "output")
        return {name: StdlibArray(shape=shape, dtype=dtype, raw_bytes=raw_arr)}

    if fmt == "npz":
        decoded = _decode_npz_bytes_stdlib(raw_bytes)
        if isinstance(field_map, Mapping):
            return {str(k): decoded[str(v)] for k, v in field_map.items()}
        return decoded

    text = raw_bytes.decode("utf-8")
    if fmt == "json":
        loaded = json.loads(text)
        if isinstance(field_map, Mapping):
            return {str(k): _extract_dotted(loaded, str(v)) for k, v in field_map.items()}
        if isinstance(loaded, Mapping):
            return {str(k): v for k, v in loaded.items()}
        return {"output": loaded}

    if fmt in {"csv", "tsv"}:
        delim = "\t" if fmt == "tsv" else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delim)
        rows = list(reader)
        if not rows:
            raise AdapterExecutionError(f"Empty {fmt} output from adapter")
        cols: dict[str, list[Any]] = {}
        for col in reader.fieldnames or ():
            cols[col] = [_coerce_parsed_scalar(row[col]) for row in rows]
        if len(rows) == 1:
            single = {k: vals[0] for k, vals in cols.items()}
            if isinstance(field_map, Mapping):
                return {str(k): single[str(v)] for k, v in field_map.items()}
            return single
        if isinstance(field_map, Mapping):
            return {str(k): cols[str(v)] for k, v in field_map.items()}
        return cols

    if fmt == "regex":
        pattern = str(io_spec["pattern"])
        m = re.search(pattern, text, re.MULTILINE)
        if m is None:
            raise AdapterExecutionError(f"Regex pattern {pattern!r} did not match output")
        groups = m.groupdict()
        if not groups:
            return {"output": _coerce_parsed_scalar(m.group(0))}
        parsed = {k: _coerce_parsed_scalar(v) for k, v in groups.items()}
        if isinstance(field_map, Mapping):
            return {str(k): parsed[str(v)] for k, v in field_map.items()}
        return parsed

    raise AdapterManifestError(f"Unsupported io.output_format: {fmt!r}")


def _build_cli_knob_args(knobs: Mapping[str, Any], adapter: ParsedAdapter) -> list[str]:
    args: list[str] = []
    declared = adapter.knobs or {}
    for name in sorted(knobs):
        val = knobs[name]
        spec = declared.get(name)
        flag = (
            str(spec["flag"])
            if isinstance(spec, Mapping) and spec.get("flag")
            else (str(spec) if isinstance(spec, str) else f"--{name.replace('_', '-')}")
        )
        if isinstance(val, bool):
            if val:
                args.append(flag)
        else:
            args.extend([flag, str(val)])
    return args


def invoke_adapter(
    adapter: ParsedAdapter,
    *,
    inputs: Mapping[str, Any],
    knobs: Mapping[str, Any],
    workdir: Path,
    base_dir: Path | None = None,
    timeout_s: float | None = None,
    frameworks: Sequence[str] = (),
) -> dict[str, Any]:
    """Invoke *adapter* in *workdir* under *timeout_s* and return parsed output arrays.

    A ``python_callable`` child also writes the state of the declared *frameworks* to *workdir*.
    """
    eff_timeout = float(timeout_s if timeout_s is not None else adapter.timeout_s)
    io_spec = adapter.io_spec
    input_mode = str(io_spec.get("input_mode") or "json_stdin").lower()
    env = dict(os.environ)
    env_vars = adapter.env_spec.get("env")
    if isinstance(env_vars, Mapping):
        for k, v in env_vars.items():
            env[str(k)] = str(v)

    if adapter.kind == "cli":
        argv = list(_cli_base_argv(adapter.target, base_dir=base_dir))
        if io_spec.get("pass_knobs_as_flags", True):
            argv.extend(_build_cli_knob_args(knobs, adapter))
        stdin_text: str | None = None
        if input_mode == "json_file":
            in_path = workdir / "input.json"
            in_path.write_text(
                json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)}), encoding="utf-8"
            )
            in_flag = str(io_spec.get("input_flag") or "--input")
            argv.extend([in_flag, str(in_path)])
        else:
            stdin_text = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)})

        out_path_tpl = io_spec.get("output_path")
        out_file: Path | None = None
        if isinstance(out_path_tpl, str) and out_path_tpl and out_path_tpl != "stdout":
            out_file = workdir / out_path_tpl.format(workdir=str(workdir))
            out_flag = io_spec.get("output_flag")
            if isinstance(out_flag, str) and out_flag:
                argv.extend([out_flag, str(out_file)])

        stdin_bytes = None if stdin_text is None else stdin_text.encode("utf-8")
        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                input=stdin_bytes,
                capture_output=True,
                text=False,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(
                f"cli adapter timed out after {eff_timeout}s: {' '.join(argv)}"
            ) from exc
        stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
        stdout_txt = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"cli adapter exited {proc.returncode}: {stderr_txt.strip() or stdout_txt.strip()}"
            )
        raw_out = out_file.read_bytes() if out_file is not None else (proc.stdout or b"")
        return parse_adapter_output(raw_out, io_spec)

    if adapter.kind == "python_callable":
        ep = str(adapter.target.get("callable") or adapter.target.get("entrypoint"))
        payload_json = json.dumps(
            {
                "entrypoint": ep,
                "inputs": dict(inputs),
                "knobs": dict(knobs),
                "pythonpath": [str(base_dir)] if base_dir is not None else [],
                "entry_file": str(workdir / ENTRY_FILE_NAME),
                "runtime_file": str(workdir / RUNTIME_FILE_NAME),
                "frameworks": list(frameworks),
            }
        )
        # Execute in a fresh child Python process so timeouts/preemption/isolation are enforced
        # and numpy/torch loaded by the user callable never leak into parity-run's parent process.
        shim = (
            "import importlib, inspect, json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "for p in req.get('pythonpath', []):\n"
            "    if p not in sys.path:\n"
            "        sys.path.insert(0, p)\n"
            "ep = req['entrypoint']\n"
            "mod_name, attr = ep.split(':', 1) if ':' in ep else ep.rsplit('.', 1)\n"
            "fn = getattr(importlib.import_module(mod_name), attr)\n"
            "try:\n"
            "    code = getattr(inspect.unwrap(fn), '__code__', None)\n"
            "    with open(req['entry_file'], 'w', encoding='utf-8') as fh:\n"
            "        json.dump(getattr(code, 'co_filename', None), fh)\n"
            "except Exception:\n"
            "    pass\n"
            "res = fn(inputs=req['inputs'], knobs=req['knobs'])\n"
            "try:\n"
            "    from bathos_parity_runner.runtime_state import snapshot\n"
            "    state = json.dumps(snapshot(req['frameworks']))\n"
            "    with open(req['runtime_file'], 'w', encoding='utf-8') as fh:\n"
            "        fh.write(state)\n"
            "except Exception:\n"
            "    pass\n"
            "sys.stdout.write(json.dumps(res))\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", shim],
                cwd=str(workdir),
                input=payload_json,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(
                f"python_callable {ep!r} timed out after {eff_timeout}s"
            ) from exc
        if proc.returncode != 0:
            looked = f" (modules are looked for in {base_dir})" if base_dir is not None else ""
            raise AdapterExecutionError(
                f"python_callable {ep!r} failed (rc={proc.returncode}){looked}: "
                f"{proc.stderr.strip()}"
            )
        py_io = {k: v for k, v in io_spec.items() if k != "output_format"}
        return parse_adapter_output(proc.stdout.encode("utf-8"), {"output_format": "json", **py_io})

    if adapter.kind == "wasm":
        return _invoke_wasm_adapter(
            adapter,
            inputs=inputs,
            knobs=knobs,
            workdir=workdir,
            base_dir=base_dir,
            eff_timeout=eff_timeout,
            env=env,
        )

    if adapter.kind == "http":
        from urllib.parse import urlparse

        url = str(adapter.target["url"])
        method = str(adapter.target.get("method") or "POST").upper()
        headers = {"Content-Type": "application/json"}
        raw_hdrs = adapter.target.get("headers")
        if isinstance(raw_hdrs, Mapping):
            headers.update({str(k): str(v) for k, v in raw_hdrs.items()})
        body = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)}).encode("utf-8")
        req = urllib.request.Request(
            url, data=body if method != "GET" else None, headers=headers, method=method
        )
        host = (urlparse(url).hostname or "").lower()
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                resp_bytes = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AdapterExecutionError(f"http adapter failed for {url!r}: {exc}") from exc
        return parse_adapter_output(resp_bytes, io_spec)

    raise AdapterManifestError(f"Unsupported adapter.kind: {adapter.kind!r}")


_NODE_WASM_RUNNER_JS = r"""
const fs = require('node:fs');
const req = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const wasmBytes = fs.readFileSync(req.wasm_path);

function decodeWireValue(v) {
  if (v && typeof v === 'object' && !Array.isArray(v) && '__bth_f64__' in v) {
    const tag = v.__bth_f64__;
    if (tag === 'NaN') return Number.NaN;
    if (tag === 'Infinity') return Infinity;
    if (tag === '-Infinity') return -Infinity;
    if (tag === '-0.0') return -0;
  }
  if (Array.isArray(v)) {
    return v.map(decodeWireValue);
  }
  return v;
}

function encodeScalarResult(val, expectedType) {
  if (val === undefined) {
    return { __bth_num__: 'void' };
  }
  if (typeof val === 'bigint') {
    return { __bth_num__: 'i64', value: val.toString() };
  }
  if (expectedType === 'f64' || expectedType === 'f32') {
    const num = Number(val);
    if (Number.isNaN(num)) return { __bth_num__: expectedType, special: 'NaN' };
    if (num === Infinity) return { __bth_num__: expectedType, special: 'Infinity' };
    if (num === -Infinity) return { __bth_num__: expectedType, special: '-Infinity' };
    if (Object.is(num, -0)) return { __bth_num__: expectedType, special: '-0.0' };
    return { __bth_num__: expectedType, value: num };
  }
  if (expectedType === 'i32') {
    return { __bth_num__: 'i32', value: Math.trunc(Number(val)) };
  }
  if (typeof val === 'number') {
    if (Number.isNaN(val)) return { __bth_num__: 'f64', special: 'NaN' };
    if (val === Infinity) return { __bth_num__: 'f64', special: 'Infinity' };
    if (val === -Infinity) return { __bth_num__: 'f64', special: '-Infinity' };
    if (Object.is(val, -0)) return { __bth_num__: 'f64', special: '-0.0' };
    return { __bth_num__: 'number', value: val };
  }
  return { __bth_num__: 'raw', value: val };
}

function encodeResult(val, expectedTypes) {
  if (Array.isArray(val)) {
    return val.map((item, idx) =>
      encodeScalarResult(item, expectedTypes && expectedTypes[idx] ? expectedTypes[idx] : null)
    );
  }
  return encodeScalarResult(val, expectedTypes && expectedTypes[0] ? expectedTypes[0] : null);
}

async function main() {
  if (req.invocation_mode === 'wasi_stdio') {
    const { WASI } = require('node:wasi');
    const wasi = new WASI({
      version: 'preview1',
      args: [req.wasm_path, ...(req.cli_args || [])],
      env: req.wasi_env || {},
      stdin: 0,
      stdout: 1,
      stderr: 2,
      returnOnExit: true,
    });
    const mod = await WebAssembly.compile(wasmBytes);
    const instance = await WebAssembly.instantiate(mod, {
      wasi_snapshot_preview1: wasi.wasiImport,
    });
    const exitCode = wasi.start(instance);
    if (typeof exitCode === 'number' && exitCode !== 0) {
      process.exit(exitCode);
    }
    return;
  }

  const mod = await WebAssembly.compile(wasmBytes);
  const impRetTypes = req.import_return_types || {};
  const imports = {};
  for (const imp of WebAssembly.Module.imports(mod)) {
    if (!imports[imp.module]) imports[imp.module] = {};
    if (imp.kind === 'function') {
      const retTypes = (impRetTypes[imp.module] && impRetTypes[imp.module][imp.name]) || [];
      imports[imp.module][imp.name] = () => {
        if (retTypes.length === 0) return undefined;
        if (retTypes[0] === 'i64') return 0n;
        return 0;
      };
    }
  }
  const instance = await WebAssembly.instantiate(mod, imports);
  let fnName = req.function_name;
  if (!fnName) {
    fnName = Object.keys(instance.exports).find(
      (k) => typeof instance.exports[k] === 'function'
    );
  }
  if (!fnName || typeof instance.exports[fnName] !== 'function') {
    throw new Error(`Exported WASM function not found: ${fnName || '<none>'}`);
  }
  const fn = instance.exports[fnName];
  const expectedTypes = (req.export_result_types && req.export_result_types[fnName]) || null;
  const results = [];
  for (const rawCallArgs of req.calls) {
    const callArgs = decodeWireValue(rawCallArgs);
    const val = fn(...callArgs);
    results.push(encodeResult(val, expectedTypes));
  }
  process.stdout.write(
    JSON.stringify({
      __bth_wasm_result__: results,
      mapped: Boolean(req.mapped),
      output_name: req.output_name,
    })
  );
}

main().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + '\n');
  process.exit(1);
});
""".lstrip()


def _encode_wasm_wire_value(val: Any) -> Any:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, float):
        if math.isnan(val):
            return {"__bth_f64__": "NaN"}
        if math.isinf(val):
            return {"__bth_f64__": "Infinity" if val > 0 else "-Infinity"}
        if val == 0.0 and math.copysign(1.0, val) < 0.0:
            return {"__bth_f64__": "-0.0"}
        return val
    if isinstance(val, (list, tuple)):
        return [_encode_wasm_wire_value(item) for item in val]
    return val


def _decode_wasm_js_item(item: Any) -> Any:
    if isinstance(item, list):
        return [_decode_wasm_js_item(sub) for sub in item]
    if isinstance(item, Mapping) and "__bth_num__" in item:
        kind = str(item["__bth_num__"])
        if kind == "void":
            return None
        special = item.get("special")
        if special == "NaN":
            return float("nan")
        if special == "Infinity":
            return float("inf")
        if special == "-Infinity":
            return float("-inf")
        if special == "-0.0":
            return -0.0
        val = item.get("value")
        if kind in {"f64", "f32"}:
            return float(val)  # type: ignore[arg-type]
        if kind in {"i32", "i64"}:
            return int(val)  # type: ignore[arg-type]
        return val
    return item


def _inspect_wasm_interface(
    wasm_path: Path,
) -> tuple[dict[str, list[str]], dict[str, dict[str, list[str]]]]:
    try:
        mod = parse_wasm_module(wasm_path.read_bytes())
    except (WasmBinaryError, OSError):
        return {}, {}
    export_results: dict[str, list[str]] = {}
    for exp in mod.get("exports", ()):
        if exp.get("kind") == "func":
            desc = exp.get("descriptor") or {}
            export_results[str(exp["name"])] = [str(t) for t in (desc.get("results") or ())]
    types = mod.get("types", ())
    import_ret_types: dict[str, dict[str, list[str]]] = {}
    for imp in mod.get("imports", ()):
        if imp.get("kind") == "func":
            t_idx = imp.get("type_index")
            if isinstance(t_idx, int) and 0 <= t_idx < len(types):
                res_types = [str(t) for t in (types[t_idx].get("results") or ())]
                import_ret_types.setdefault(str(imp["module"]), {})[str(imp["name"])] = res_types
    return export_results, import_ret_types


def _coerce_wasm_scalar(raw: str, expected_type: str | None) -> Any:
    txt = raw.strip()
    if expected_type in {"f64", "f32"}:
        low = txt.lower()
        if low in {"nan", "+nan", "-nan"}:
            return float("nan")
        if low in {"inf", "+inf", "infinity", "+infinity"}:
            return float("inf")
        if low in {"-inf", "-infinity"}:
            return float("-inf")
        return float(txt)
    if expected_type in {"i32", "i64"}:
        return int(txt, 0)
    return _coerce_parsed_scalar(txt)


def _format_wasmtime_arg(val: Any) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return str(val)


def _finalize_wasm_export_output(
    result_map: dict[str, Any],
    io_spec: Mapping[str, Any],
) -> dict[str, Any]:
    field_map = io_spec.get("fields") or io_spec.get("array_paths")
    if isinstance(field_map, Mapping):
        return {str(k): _extract_dotted(result_map, str(v)) for k, v in field_map.items()}
    return result_map


def _prepare_wasm_export_calls(
    inputs: Mapping[str, Any],
    knobs: Mapping[str, Any],
    io_spec: Mapping[str, Any],
    target: Mapping[str, Any],
    wasm_sec: Mapping[str, Any],
) -> tuple[bool, list[list[Any]]]:
    lookup: dict[str, Any] = {**knobs, **inputs}
    map_field = (
        io_spec.get("map_field")
        or io_spec.get("vector_field")
        or wasm_sec.get("map_field")
        or target.get("map_field")
    )
    arg_names = io_spec.get("arg_names") or target.get("arg_names") or wasm_sec.get("arg_names")

    if isinstance(map_field, str) and map_field.strip():
        mf = map_field.strip()
        if mf not in inputs or not isinstance(inputs[mf], list):
            raise AdapterExecutionError(
                f"wasm map_field {mf!r} must refer to a list in cell inputs"
            )
        if isinstance(arg_names, list) and arg_names:
            named = [str(name) for name in arg_names]
            if mf not in named:
                raise AdapterExecutionError(
                    f"wasm map_field {mf!r} is absent from arg_names {named!r}"
                )
            calls: list[list[Any]] = []
            for elem in inputs[mf]:
                row: list[Any] = []
                for name in arg_names:
                    key = str(name)
                    if key == mf:
                        row.append(elem)
                        continue
                    if key not in lookup:
                        raise AdapterExecutionError(
                            f"Missing WASM argument {key!r} in inputs/knobs"
                        )
                    row.append(lookup[key])
                calls.append(row)
            return True, calls
        extra: list[Any] = []
        if isinstance(arg_names, list):
            for name in arg_names:
                key = str(name)
                if key == mf:
                    continue
                if key not in lookup:
                    raise AdapterExecutionError(f"Missing WASM argument {key!r} in inputs/knobs")
                extra.append(lookup[key])
        return True, [[elem, *extra] for elem in inputs[mf]]

    if isinstance(arg_names, list) and arg_names:
        names = [str(x) for x in arg_names]
        for key in names:
            if key not in lookup:
                raise AdapterExecutionError(f"Missing WASM argument {key!r} in inputs/knobs")
        if (
            len(names) == 1
            and isinstance(lookup[names[0]], list)
            and bool(io_spec.get("map_elementwise", True))
        ):
            return True, [[elem] for elem in lookup[names[0]]]
        return False, [[lookup[k] for k in names]]

    if isinstance(inputs.get("args"), list):
        return False, [list(inputs["args"])]

    if isinstance(inputs.get("vec"), list):
        return True, [[elem] for elem in inputs["vec"]]

    filtered_keys = sorted(k for k in inputs if k not in _WASM_INPUT_METADATA_KEYS)
    if len(filtered_keys) == 1 and isinstance(inputs[filtered_keys[0]], list):
        return True, [[elem] for elem in inputs[filtered_keys[0]]]
    return False, [[inputs[k] for k in filtered_keys]]


def _invoke_wasm_adapter(
    adapter: ParsedAdapter,
    *,
    inputs: Mapping[str, Any],
    knobs: Mapping[str, Any],
    workdir: Path,
    base_dir: Path | None,
    eff_timeout: float,
    env: dict[str, str],
) -> dict[str, Any]:
    wasm_sec = _wasm_section(adapter)
    wasm_path = _resolve_wasm_module_path(adapter.target, wasm_sec, base_dir=base_dir)
    if wasm_path is None or not wasm_path.is_file():
        raise AdapterExecutionError(f"failed:missing_wasm: WASM module not found at {wasm_path}")

    engine_info = resolve_wasm_engine(adapter, base_dir=base_dir)
    if not engine_info["found"]:
        raise AdapterExecutionError(
            f"{engine_info.get('error') or 'failed:missing_engine'}: "
            f"{engine_info.get('error_detail') or engine_info['requested_engine']}"
        )

    engine = str(engine_info["engine"])
    flags = list(engine_info["flags"])
    io_spec = adapter.io_spec
    fn_name = (
        adapter.target.get("function")
        or adapter.target.get("export")
        or wasm_sec.get("function")
        or wasm_sec.get("export")
    )
    invocation_mode = (
        str(
            adapter.target.get("invocation_mode")
            or wasm_sec.get("invocation_mode")
            or ("export" if fn_name else "wasi_stdio")
        )
        .strip()
        .lower()
    )
    output_name = str(io_spec.get("output_name") or "scores")

    runner_script_raw = adapter.target.get("runner_script") or wasm_sec.get("runner_script")
    if isinstance(runner_script_raw, str) and runner_script_raw.strip():
        rs_path = Path(runner_script_raw.strip()).expanduser()
        if not rs_path.is_absolute() and base_dir is not None:
            rs_path = base_dir / rs_path
        rs_path = rs_path.resolve()
        if not rs_path.is_file():
            raise AdapterExecutionError(f"WASM runner_script not found: {rs_path}")
        argv = [*engine_info["argv_prefix"], *flags, str(rs_path), str(wasm_path)]
        stdin_payload = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)}).encode("utf-8")
        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                input=stdin_payload,
                capture_output=True,
                text=False,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(
                f"wasm runner_script timed out after {eff_timeout}s"
            ) from exc
        stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
        stdout_txt = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"wasm runner_script failed (rc={proc.returncode}): "
                f"{stderr_txt.strip() or stdout_txt.strip()}"
            )
        return parse_adapter_output(proc.stdout or b"", io_spec)

    if engine == "node":
        workdir.mkdir(parents=True, exist_ok=True)
        runner_js = workdir / ".bth_wasm_node_runner.cjs"
        req_json = workdir / ".bth_wasm_req.json"
        runner_js.write_text(_NODE_WASM_RUNNER_JS, encoding="utf-8")
        mapped = False
        calls: list[list[Any]] = []
        export_result_types, import_return_types = _inspect_wasm_interface(wasm_path)
        if invocation_mode != "wasi_stdio":
            mapped, calls = _prepare_wasm_export_calls(
                inputs, knobs, io_spec, adapter.target, wasm_sec
            )
        wire_calls = _encode_wasm_wire_value(calls)
        cli_args = (
            _build_cli_knob_args(knobs, adapter) if io_spec.get("pass_knobs_as_flags") else []
        )
        raw_env_map = adapter.env_spec.get("env")
        wasi_env = (
            {str(k): str(v) for k, v in raw_env_map.items()}
            if isinstance(raw_env_map, Mapping)
            else {}
        )
        req_payload = {
            "wasm_path": str(wasm_path),
            "invocation_mode": invocation_mode,
            "function_name": str(fn_name) if fn_name else None,
            "calls": wire_calls,
            "mapped": mapped,
            "output_name": output_name,
            "cli_args": cli_args,
            "wasi_env": wasi_env,
            "export_result_types": export_result_types,
            "import_return_types": import_return_types,
        }
        req_json.write_text(json.dumps(req_payload, allow_nan=False), encoding="utf-8")
        argv = [*engine_info["argv_prefix"], "--no-warnings", *flags, str(runner_js), str(req_json)]
        stdin_text = (
            json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)})
            if invocation_mode == "wasi_stdio"
            else None
        )
        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(f"wasm(node) timed out after {eff_timeout}s") from exc
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"wasm(node) failed (rc={proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        if invocation_mode == "wasi_stdio":
            return parse_adapter_output(proc.stdout.encode("utf-8"), io_spec)
        try:
            envelope = json.loads(proc.stdout)
        except ValueError as exc:
            raise AdapterExecutionError(f"wasm(node) returned invalid JSON: {exc}") from exc
        if not isinstance(envelope, Mapping) or "__bth_wasm_result__" not in envelope:
            return parse_adapter_output(proc.stdout.encode("utf-8"), io_spec)
        decoded_list = [_decode_wasm_js_item(item) for item in envelope["__bth_wasm_result__"]]
        payload = decoded_list if mapped else decoded_list[0]
        return _finalize_wasm_export_output({output_name: payload}, io_spec)

    if engine == "wasmtime":
        workdir.mkdir(parents=True, exist_ok=True)
        subcmd_raw = adapter.target.get(
            "wasmtime_subcommand", wasm_sec.get("wasmtime_subcommand", "run")
        )
        subcmd = [str(subcmd_raw)] if isinstance(subcmd_raw, str) and subcmd_raw.strip() else []
        if invocation_mode == "wasi_stdio" or not fn_name:
            cli_args = (
                _build_cli_knob_args(knobs, adapter) if io_spec.get("pass_knobs_as_flags") else []
            )
            argv = [*engine_info["argv_prefix"], *subcmd, *flags, "--", str(wasm_path), *cli_args]
            stdin_text = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)})
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(workdir),
                    input=stdin_text,
                    capture_output=True,
                    text=True,
                    timeout=eff_timeout,
                    env=env,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise AdapterExecutionError(
                    f"wasm(wasmtime) timed out after {eff_timeout}s"
                ) from exc
            if proc.returncode != 0:
                raise AdapterExecutionError(
                    f"wasm(wasmtime) failed (rc={proc.returncode}): "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
            return parse_adapter_output(proc.stdout.encode("utf-8"), io_spec)

        export_result_types, _ = _inspect_wasm_interface(wasm_path)
        expected_types = export_result_types.get(str(fn_name))
        mapped, calls = _prepare_wasm_export_calls(inputs, knobs, io_spec, adapter.target, wasm_sec)
        results: list[Any] = []
        for call_args in calls:
            argv = [
                *engine_info["argv_prefix"],
                *subcmd,
                *flags,
                "--invoke",
                str(fn_name),
                "--",
                str(wasm_path),
                *(_format_wasmtime_arg(a) for a in call_args),
            ]
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(workdir),
                    capture_output=True,
                    text=True,
                    timeout=eff_timeout,
                    env=env,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise AdapterExecutionError(
                    f"wasm(wasmtime) timed out after {eff_timeout}s"
                ) from exc
            if proc.returncode != 0:
                raise AdapterExecutionError(
                    f"wasm(wasmtime) --invoke {fn_name!r} failed (rc={proc.returncode}): "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            if not lines:
                if expected_types is not None and len(expected_types) == 0:
                    results.append(None)
                    continue
                raise AdapterExecutionError(
                    f"wasm(wasmtime) --invoke {fn_name!r} produced empty stdout"
                )
            parsed_vals = [
                _coerce_wasm_scalar(
                    ln,
                    expected_types[idx] if expected_types and idx < len(expected_types) else None,
                )
                for idx, ln in enumerate(lines)
            ]
            results.append(parsed_vals[0] if len(parsed_vals) == 1 else parsed_vals)
        payload = results if mapped else results[0]
        return _finalize_wasm_export_output({output_name: payload}, io_spec)

    if engine == "browser":
        workdir.mkdir(parents=True, exist_ok=True)
        mapped = False
        calls = []
        if invocation_mode != "wasi_stdio":
            mapped, calls = _prepare_wasm_export_calls(
                inputs, knobs, io_spec, adapter.target, wasm_sec
            )
        payload_obj = {
            "wasm_path": str(wasm_path),
            "invocation_mode": invocation_mode,
            "function": str(fn_name) if fn_name else None,
            "calls": calls,
            "mapped": mapped,
            "output_name": output_name,
            "inputs": dict(inputs),
            "knobs": dict(knobs),
        }
        argv = [*engine_info["argv_prefix"], *flags]
        if str(io_spec.get("input_mode") or "").lower() == "json_file":
            in_file = workdir / "browser_input.json"
            in_file.write_text(json.dumps(payload_obj), encoding="utf-8")
            argv.extend([str(io_spec.get("input_flag") or "--input"), str(in_file)])
            stdin_text = None
        else:
            stdin_text = json.dumps(payload_obj)
        stdin_bytes = None if stdin_text is None else stdin_text.encode("utf-8")
        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                input=stdin_bytes,
                capture_output=True,
                text=False,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(f"wasm(browser) timed out after {eff_timeout}s") from exc
        stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
        stdout_txt = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"wasm(browser) failed (rc={proc.returncode}): "
                f"{stderr_txt.strip() or stdout_txt.strip()}"
            )
        return parse_adapter_output(proc.stdout or b"", io_spec)

    raise AdapterManifestError(f"Unsupported WASM engine: {engine!r}")
